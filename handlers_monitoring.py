import html
import logging
import time
from typing import Any, Dict, Tuple

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
)

from bot_shared import (
    BotStates,
    cancel_kb,
    check_cryptobot_invoice,
    create_cryptobot_invoice,
    db,
    home_kb,
    is_bot_admin,
    mon_db,
    try_delete,
    update_screen,
)
from config import config
from cs_engine import query_server_a2s
from monitoring_service import format_utc_dt, fulfill_monitoring_order

logger = logging.getLogger("cs_pilot.monitoring")
router = Router()

_catalog_filters: Dict[int, Dict[str, Any]] = {}
_refresh_cooldowns: Dict[int, float] = {}


def _get_filter(user_id: int) -> Dict[str, Any]:
    return _catalog_filters.setdefault(
        user_id, {"tab": "all", "mod": "", "search": "", "page": 1}
    )


def _badge(srv: Dict[str, Any]) -> str:
    if srv.get("is_top"):
        return f"🥇 ТОП #{srv['top_slot']}"
    if srv.get("is_boost"):
        return f"🚀 #{srv['boost_pos']} ({srv['boost_rounds']}кр)"
    if srv.get("is_vip"):
        return "💎 VIP"
    return "🔹"


def _can_promote(srv: Dict[str, Any], user_id: int) -> bool:
    if int(srv.get("is_banned") or 0):
        return False
    return bool(srv.get("is_public")) or int(srv["owner_id"]) == user_id


# ==============================================================================
# КАТАЛОГ, ВКЛАДКИ, ФИЛЬТРЫ ПО МОДУ И ПОИСК
# ==============================================================================

async def _render_catalog(user_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    flt = _get_filter(user_id)
    res = await mon_db.get_catalog_page(
        tab=flt["tab"],
        mod_filter=flt["mod"],
        search_query=flt["search"],
        page=flt["page"],
        page_size=config.MON_PAGE_SIZE,
    )
    flt["page"] = res["page"]
    stats = await mon_db.get_monitoring_stats()

    tab_titles = {"all": "Все", "top": "ТОП", "boost": "Буст", "vip": "VIP"}
    lines = [
        "🌐 <b>Мониторинг серверов CS 1.6</b>\n",
        f"В каталоге: <b>{stats['public_cnt']}</b>  |  "
        f"ТОП: <b>{stats['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b>  |  "
        f"Буст: <b>{stats['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b>  |  "
        f"VIP: <b>{stats['vip_cnt']}</b>\n",
    ]
    filter_parts = [f"Раздел: <b>{tab_titles.get(flt['tab'], 'Все')}</b>"]
    if flt["mod"]:
        filter_parts.append(f"Мод: <b>{html.escape(flt['mod'])}</b>")
    if flt["search"]:
        filter_parts.append(f"Поиск: <code>{html.escape(flt['search'])}</code>")
    lines.append(" · ".join(filter_parts) + "\n")

    rows = [
        [
            InlineKeyboardButton(
                text=f"• {label}" if flt["tab"] == key else label,
                callback_data=f"mon_tab:{key}",
            )
            for key, label in [("all", "Все"), ("top", "ТОП"), ("boost", "Буст"), ("vip", "VIP")]
        ]
    ]

    items = res["items"]
    if not items:
        lines.append("Серверов по выбранным условиям пока нет.")
    else:
        for s in items:
            dot = "🟢" if s["is_online"] else "🔴"
            map_name = s["last_map"] or "—"
            lines.append(
                f"{_badge(s)} {dot} <b>{html.escape(s['name'])}</b>\n"
                f"   <code>{s['ip']}:{s['port']}</code> · {s['last_players']}/{s['last_max_players']} · "
                f"{html.escape(map_name)} · 👍 {s['votes_total']}"
            )
            short_name = s["name"][:22]
            rows.append([
                InlineKeyboardButton(
                    text=f"{dot} {short_name} ({s['last_players']}/{s['last_max_players']})",
                    callback_data=f"mon_srv:{s['id']}",
                )
            ])

    if res["total_pages"] > 1:
        nav = []
        if res["page"] > 1:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"mon_page:{res['page'] - 1}"))
        nav.append(InlineKeyboardButton(text=f"{res['page']}/{res['total_pages']}", callback_data="mon_noop"))
        if res["page"] < res["total_pages"]:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"mon_page:{res['page'] + 1}"))
        rows.append(nav)

    ctrl_row = [
        InlineKeyboardButton(text="🎮 Мод", callback_data="mon_modmenu"),
        InlineKeyboardButton(text="🔎 Поиск", callback_data="mon_search"),
    ]
    if flt["mod"] or flt["search"]:
        ctrl_row.append(InlineKeyboardButton(text="✖ Сброс", callback_data="mon_clr"))
    rows.append(ctrl_row)

    rows.append([
        InlineKeyboardButton(text="📢 Мои в мониторинге", callback_data="mon_mine"),
        InlineKeyboardButton(text="ℹ️ ТОП / Буст", callback_data="mon_topinfo"),
    ])
    if is_bot_admin(user_id):
        rows.append([InlineKeyboardButton(text="🛠 Модерация каталога", callback_data="mon_adm")])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "mon_noop")
async def cb_mon_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.callback_query(F.data == "menu_mon")
async def cb_menu_mon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_tab:"))
async def cb_mon_tab(call: CallbackQuery, bot: Bot) -> None:
    tab = call.data.split(":", 1)[1]
    if tab not in {"all", "top", "boost", "vip"}:
        tab = "all"
    flt = _get_filter(call.from_user.id)
    flt["tab"] = tab
    flt["page"] = 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_page:"))
async def cb_mon_page(call: CallbackQuery, bot: Bot) -> None:
    try:
        page = int(call.data.split(":", 1)[1])
    except ValueError:
        page = 1
    flt = _get_filter(call.from_user.id)
    flt["page"] = page
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_modmenu")
async def cb_mon_modmenu(call: CallbackQuery, bot: Bot) -> None:
    rows = [[InlineKeyboardButton(text="Все моды", callback_data="mon_mod:all")]]
    pair = []
    for idx, mod_name in enumerate(config.MON_MODS):
        pair.append(InlineKeyboardButton(text=mod_name, callback_data=f"mon_mod:{idx}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon")])
    await update_screen(
        bot,
        call.from_user.id,
        "🎮 <b>Фильтр по моду сервера:</b>",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("mon_mod:"))
async def cb_mon_mod(call: CallbackQuery, bot: Bot) -> None:
    raw = call.data.split(":", 1)[1]
    flt = _get_filter(call.from_user.id)
    if raw == "all":
        flt["mod"] = ""
    elif raw.isdigit() and 0 <= int(raw) < len(config.MON_MODS):
        flt["mod"] = config.MON_MODS[int(raw)]
    flt["page"] = 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_search")
async def cb_mon_search(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.mon_search)
    await update_screen(
        bot,
        call.from_user.id,
        "🔎 <b>Поиск сервера в мониторинге</b>\n\n"
        "Введи название, часть IP или слово из описания:",
        cancel_kb("menu_mon"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.mon_search)
async def fsm_mon_search(message: Message, state: FSMContext, bot: Bot) -> None:
    query = (message.text or "").strip()[:40]
    await try_delete(message)
    await state.clear()
    flt = _get_filter(message.from_user.id)
    flt["search"] = query
    flt["page"] = 1
    text, kb = await _render_catalog(message.from_user.id)
    await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "mon_clr")
async def cb_mon_clr(call: CallbackQuery, bot: Bot) -> None:
    flt = _get_filter(call.from_user.id)
    flt["mod"] = ""
    flt["search"] = ""
    flt["page"] = 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Фильтры сброшены.")


# ==============================================================================
# ПУБЛИЧНАЯ КАРТОЧКА СЕРВЕРА, ОБНОВЛЕНИЕ A2S, ИГРОКИ И ГОЛОСОВАНИЕ
# ==============================================================================

async def _render_public_card(srv: Dict[str, Any], viewer_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(srv["id"])
    dot = "🟢 Онлайн" if srv["is_online"] else "🔴 Оффлайн"
    status_tags = []
    if srv.get("is_top"):
        status_tags.append(f"🥇 ТОП #{srv['top_slot']} (до {format_utc_dt(srv.get('top_until'))})")
    if srv.get("is_boost"):
        status_tags.append(f"🚀 Буст #{srv['boost_pos']} (кругов: {srv['boost_rounds']})")
    elif srv.get("reserve_pos"):
        status_tags.append(f"🔄 В резерве круга #{srv['reserve_pos']} (кругов: {srv['boost_rounds']})")
    if srv.get("is_vip"):
        status_tags.append(f"💎 VIP (до {format_utc_dt(srv.get('vip_until'))})")
    if srv.get("is_banned"):
        status_tags.append("🚫 Скрыт модератором")

    stats_line = ""
    try:
        st24 = await db.get_online_stats_24h(sid)
        stats_line = f"📊 24 ч: средний <b>{st24['avg_players']:.1f}</b> | пик <b>{st24['peak_players']}</b>\n"
    except Exception:
        pass

    desc_block = f"\n📝 {html.escape(srv['description'])}\n" if srv.get("description") else "\n"
    tags_block = ("\n" + "\n".join(status_tags) + "\n") if status_tags else "\n"

    text = (
        f"🖥 <b>{html.escape(srv['name'])}</b>\n"
        f"🎮 Мод: <b>{html.escape(srv['mod_type'])}</b>  |  {dot}\n"
        f"🔗 Подключение: <code>connect {srv['ip']}:{srv['port']}</code>\n"
        f"🗺 Карта: <code>{html.escape(srv['last_map'] or '—')}</code>\n"
        f"👥 Живых игроков: <b>{srv['last_players']}/{srv['last_max_players']}</b>\n"
        f"{stats_line}"
        f"👍 Голосов: <b>{srv['votes_total']}</b>"
        f"{tags_block}"
        f"{desc_block}"
    )

    rows = [
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data=f"mon_ref:{sid}"),
            InlineKeyboardButton(text="👥 Игроки", callback_data=f"mon_pl:{sid}"),
        ],
        [
            InlineKeyboardButton(text="👍 Голосовать", callback_data=f"mon_vote:{sid}"),
            InlineKeyboardButton(text="🚀 Продвинуть", callback_data=f"mon_promo:{sid}"),
        ],
    ]
    if int(srv["owner_id"]) == viewer_id:
        rows.append([InlineKeyboardButton(text="⚙️ Настройки карточки", callback_data=f"mon_manage:{sid}")])
    if is_bot_admin(viewer_id):
        ban_label = "✅ Снять блокировку" if srv.get("is_banned") else "🚫 Скрыть / Забанить"
        rows.append([InlineKeyboardButton(text=ban_label, callback_data=f"mon_ban:{sid}")])
    rows.append([
        InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _check_card_access(srv: Dict[str, Any], user_id: int) -> bool:
    if not srv:
        return False
    if is_bot_admin(user_id) or int(srv["owner_id"]) == user_id:
        return True
    return bool(srv.get("is_public")) and not bool(srv.get("is_banned"))


@router.callback_query(F.data.startswith("mon_srv:"))
async def cb_mon_srv(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not _check_card_access(srv, call.from_user.id):
        await call.answer("Сервер скрыт или не найден.", show_alert=True)
        return
    text, kb = await _render_public_card(srv, call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_ref:"))
async def cb_mon_ref(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not _check_card_access(srv, call.from_user.id):
        await call.answer("Сервер скрыт или не найден.", show_alert=True)
        return

    now_ts = time.monotonic()
    last_ts = _refresh_cooldowns.get(sid, 0.0)
    if now_ts - last_ts < 10.0:
        left = int(10.0 - (now_ts - last_ts)) + 1
        await call.answer(f"Подожди {left} сек. перед следующим обновлением.", show_alert=True)
        return
    _refresh_cooldowns[sid] = now_ts

    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    if res["online"]:
        await db.update_server_field(
            sid,
            is_online=1,
            last_players=res["human_players"],
            last_max_players=res["max_players"],
            last_map=res["map"],
        )
    else:
        await db.update_server_field(sid, is_online=0)

    srv = await mon_db.get_public_server(sid)
    text, kb = await _render_public_card(srv, call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Данные обновлены!")


@router.callback_query(F.data.startswith("mon_pl:"))
async def cb_mon_pl(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not _check_card_access(srv, call.from_user.id):
        await call.answer("Сервер скрыт или не найден.", show_alert=True)
        return

    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=True)
    if not res["online"]:
        await call.answer("Сервер не отвечает по A2S.", show_alert=True)
        return

    plist = res["player_list"]
    if not plist:
        body = "На сервере сейчас нет игроков (или список скрыт настройками сервера)."
    else:
        body = "\n".join(
            f"{idx}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({p['duration'] // 60} мин)"
            for idx, p in enumerate(plist[:32], 1)
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ К карточке", callback_data=f"mon_srv:{sid}"),
    ]])
    await update_screen(
        bot,
        call.from_user.id,
        f"👥 <b>Игроки на {html.escape(srv['name'])}</b> ({len(plist)}):\n\n{body}",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("mon_vote:"))
async def cb_mon_vote(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    ok, msg, _ = await mon_db.cast_vote(sid, call.from_user.id)
    await call.answer(msg, show_alert=True)
    if ok:
        srv = await mon_db.get_public_server(sid)
        if srv:
            text, kb = await _render_public_card(srv, call.from_user.id)
            await update_screen(bot, call.from_user.id, text, kb, call=call)


# ==============================================================================
# УПРАВЛЕНИЕ СВОИМИ СЕРВЕРАМИ В МОНИТОРИНГЕ
# ==============================================================================

@router.callback_query(F.data == "mon_mine")
async def cb_mon_mine(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    servers = await db.get_user_servers(call.from_user.id)
    if not servers:
        await update_screen(
            bot,
            call.from_user.id,
            "📢 <b>Мои серверы в мониторинге</b>\n\nСначала добавь хотя бы один сервер.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Добавить сервер", callback_data="srv_add")],
                [InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon")],
            ]),
            call=call,
        )
        await call.answer()
        return

    rows = []
    lines = [
        "📢 <b>Мои серверы в мониторинге</b>\n",
        "Выбери сервер, чтобы опубликовать его в каталоге, задать мод/описание или купить ТОП/Буст/VIP:\n",
    ]
    for s in servers:
        pub = await mon_db.get_public_server(s["id"])
        if pub and pub["is_banned"]:
            st = "🚫 Заблокирован"
        elif pub and pub["is_public"]:
            st = f"🌐 В каталоге ({_badge(pub)})"
        else:
            st = "🔒 Скрыт"
        lines.append(f"• <b>{html.escape(s['name'])}</b> — {st}")
        rows.append([
            InlineKeyboardButton(text=f"⚙️ {s['name']}", callback_data=f"mon_manage:{s['id']}"),
        ])
    rows.append([
        InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
    ])
    await update_screen(bot, call.from_user.id, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows), call=call)
    await call.answer()


async def _render_manage_screen(srv: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(srv["id"])
    vis_text = "🚫 Заблокирован модератором" if srv["is_banned"] else ("🌐 Опубликован" if srv["is_public"] else "🔒 Скрыт")
    toggle_btn = (
        InlineKeyboardButton(text="🙈 Скрыть из каталога", callback_data=f"mon_pub:{sid}:0")
        if srv["is_public"]
        else InlineKeyboardButton(text="🌐 Опубликовать в каталоге", callback_data=f"mon_pub:{sid}:1")
    )
    desc_val = html.escape(srv["description"]) if srv["description"] else "не задано"
    text = (
        f"⚙️ <b>Мониторинг — {html.escape(srv['name'])}</b>\n"
        f"<code>{srv['ip']}:{srv['port']}</code>\n\n"
        f"• Статус: <b>{vis_text}</b>\n"
        f"• Мод: <b>{html.escape(srv['mod_type'])}</b>\n"
        f"• Описание: {desc_val}\n"
        f"• Голосов: <b>{srv['votes_total']}</b>"
    )
    rows = []
    if not srv["is_banned"]:
        rows.append([toggle_btn])
        rows.append([
            InlineKeyboardButton(text="🎮 Выбрать мод", callback_data=f"mon_smod:{sid}"),
            InlineKeyboardButton(text="📝 Описание", callback_data=f"mon_desc:{sid}"),
        ])
        rows.append([
            InlineKeyboardButton(text="🚀 ТОП / Буст / VIP", callback_data=f"mon_promo:{sid}"),
            InlineKeyboardButton(text="👁 Карточка", callback_data=f"mon_srv:{sid}"),
        ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Мои в каталоге", callback_data="mon_mine"),
        InlineKeyboardButton(text="🌐 Каталог", callback_data="menu_mon"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("mon_manage:"))
async def cb_mon_manage(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not srv or int(srv["owner_id"]) != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    text, kb = await _render_manage_screen(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_pub:"))
async def cb_mon_pub(call: CallbackQuery, bot: Bot) -> None:
    _, sid_str, val_str = call.data.split(":")
    sid = int(sid_str)
    srv = await mon_db.get_public_server(sid)
    if not srv or int(srv["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ok, msg = await mon_db.set_listing_public(sid, val_str == "1")
    await call.answer(msg, show_alert=not ok)
    srv = await mon_db.get_public_server(sid)
    if srv:
        text, kb = await _render_manage_screen(srv)
        await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("mon_smod:"))
async def cb_mon_smod(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not srv or int(srv["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = []
    pair = []
    for idx, mod_name in enumerate(config.MON_MODS):
        pair.append(InlineKeyboardButton(text=mod_name, callback_data=f"mon_setm:{sid}:{idx}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"mon_manage:{sid}")])
    await update_screen(
        bot,
        call.from_user.id,
        f"🎮 Выбери мод для <b>{html.escape(srv['name'])}</b>:",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("mon_setm:"))
async def cb_mon_setm(call: CallbackQuery, bot: Bot) -> None:
    _, sid_str, idx_str = call.data.split(":")
    sid, idx = int(sid_str), int(idx_str)
    srv = await mon_db.get_public_server(sid)
    if not srv or int(srv["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if 0 <= idx < len(config.MON_MODS):
        await mon_db.set_listing_mod(sid, config.MON_MODS[idx])
    srv = await mon_db.get_public_server(sid)
    text, kb = await _render_manage_screen(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Мод обновлён!")


@router.callback_query(F.data.startswith("mon_desc:"))
async def cb_mon_desc(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not srv or int(srv["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.mon_edit_desc)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        f"📝 Введи короткое описание для <b>{html.escape(srv['name'])}</b> (до 250 символов).\n"
        "Чтобы очистить описание, отправь <code>-</code>.",
        cancel_kb(f"mon_manage:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.mon_edit_desc)
async def fsm_mon_edit_desc(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = int(data["sid"])
    raw = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    await mon_db.set_listing_description(sid, "" if raw == "-" else raw)
    srv = await mon_db.get_public_server(sid)
    if srv:
        text, kb = await _render_manage_screen(srv)
        await update_screen(bot, message.from_user.id, text, kb)


# ==============================================================================
# ПРАВИЛА ТОП / БУСТ / VIP И СЛОТЫ ТОПА
# ==============================================================================

@router.callback_query(F.data == "mon_topinfo")
async def cb_mon_topinfo(call: CallbackQuery, bot: Bot) -> None:
    info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
    lines = [f"🥇 <b>Слоты ТОП ({len(info['occupied'])}/{config.MON_TOP_MAX_SLOTS} занято)</b>\n"]
    for slot_num in range(1, config.MON_TOP_MAX_SLOTS + 1):
        occ = info["occupied"].get(slot_num)
        if occ:
            lines.append(
                f"• <b>ТОП #{slot_num}:</b> {html.escape(occ['name'])} (до {format_utc_dt(occ['top_until'])})"
            )
        else:
            lines.append(f"• <b>ТОП #{slot_num}:</b> 🟢 свободно")

    lines.append(
        "\n🚀 <b>Как работает Буст по кругу:</b>\n"
        f"В ленте {config.MON_BOOST_MAX_SLOTS} видимых мест. Покупка ставит сервер на #1 и сдвигает остальных вниз. "
        "Когда сервер вытесняется с последнего места, списывается 1 круг: если круги ещё есть, он встаёт в резерв и возвращается на #1 при ротации.\n"
        f"Если сервер не двигается {config.MON_BOOST_ROUND_MAX_DAYS} дн., 1 круг списывается автоматически.\n\n"
        "💎 <b>VIP-выделение:</b> значок VIP и позиция выше обычных серверов."
    )
    rows = []
    if not info["free_slots"]:
        rows.append([InlineKeyboardButton(text="🔔 Уведомить о свободном ТОПе", callback_data="mon_wl_top")])
    rows.append([
        InlineKeyboardButton(text="📢 Мои серверы", callback_data="mon_mine"),
        InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon"),
    ])
    await update_screen(bot, call.from_user.id, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows), call=call)
    await call.answer()


@router.callback_query(F.data == "mon_wl_top")
async def cb_mon_wl_top(call: CallbackQuery) -> None:
    await mon_db.subscribe_top_waitlist(call.from_user.id)
    await call.answer("Готово! Пришлю уведомление, как только освободится место в ТОПе.", show_alert=True)


# ==============================================================================
# ПОКУПКА ПРОДВИЖЕНИЯ (СБП / TELEGRAM STARS / CRYPTOBOT)
# ==============================================================================

@router.callback_query(F.data.startswith("mon_promo:"))
async def cb_mon_promo(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    srv = await mon_db.get_public_server(sid)
    if not srv or not _can_promote(srv, call.from_user.id):
        await call.answer("Сервер недоступен для продвижения.", show_alert=True)
        return

    cur_top = f"#{srv['top_slot']} до {format_utc_dt(srv['top_until'])}" if srv.get("is_top") else "нет"
    if srv.get("is_boost"):
        cur_boost = f"#{srv['boost_pos']} (кругов: {srv['boost_rounds']})"
    elif srv.get("reserve_pos"):
        cur_boost = f"резерв #{srv['reserve_pos']} (кругов: {srv['boost_rounds']})"
    else:
        cur_boost = "нет"
    cur_vip = f"до {format_utc_dt(srv['vip_until'])}" if srv.get("is_vip") else "нет"

    text = (
        f"🚀 <b>Продвижение — {html.escape(srv['name'])}</b>\n"
        f"<code>{srv['ip']}:{srv['port']}</code>\n\n"
        f"• 🥇 ТОП: <b>{cur_top}</b>\n"
        f"• 🚀 Буст: <b>{cur_boost}</b>\n"
        f"• 💎 VIP: <b>{cur_vip}</b>\n\n"
        "<i>Цены указаны в рублях (СБП) и Telegram Stars:</i>"
    )
    rows = []
    for code, pack in config.MON_PACKAGES.items():
        icon = {"boost": "🚀", "top": "🥇", "vip": "💎"}[pack["type"]]
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} {pack['title']} — {pack['rub']} ₽ / {pack['stars']} ⭐",
                callback_data=f"mon_buy:{sid}:{code}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="⬅️ К карточке", callback_data=f"mon_srv:{sid}"),
        InlineKeyboardButton(text="🌐 Каталог", callback_data="menu_mon"),
    ])
    await update_screen(bot, call.from_user.id, text, InlineKeyboardMarkup(inline_keyboard=rows), call=call)
    await call.answer()


async def _check_top_slot_available(srv: Dict[str, Any], pack: Dict[str, Any]) -> Tuple[bool, str]:
    if pack["type"] != "top" or srv.get("is_top"):
        return True, ""
    info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
    if info["free_slots"]:
        return True, ""
    earliest = format_utc_dt(info.get("earliest_until"))
    return False, f"Все места в ТОПе заняты. Ближайшее освобождение: <b>{earliest}</b>."


@router.callback_query(F.data.startswith("mon_buy:"))
async def cb_mon_buy(call: CallbackQuery, bot: Bot) -> None:
    _, sid_str, code = call.data.split(":")
    sid = int(sid_str)
    pack = config.MON_PACKAGES.get(code)
    srv = await mon_db.get_public_server(sid)
    if not srv or not pack or not _can_promote(srv, call.from_user.id):
        await call.answer("Пакет или сервер недоступен.", show_alert=True)
        return

    ok_top, top_msg = await _check_top_slot_available(srv, pack)
    if not ok_top:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔔 Уведомить о свободном слоте", callback_data="mon_wl_top")],
            [InlineKeyboardButton(text="⬅️ Назад к тарифам", callback_data=f"mon_promo:{sid}")],
        ])
        await update_screen(bot, call.from_user.id, f"🥇 <b>{html.escape(pack['title'])}</b>\n\n{top_msg}", kb, call=call)
        await call.answer()
        return

    rows = []
    if config.SBP_ENABLED:
        rows.append([
            InlineKeyboardButton(text=f"💳 СБП — {pack['rub']} ₽", callback_data=f"mon_pay:sbp:{sid}:{code}")
        ])
    rows.append([
        InlineKeyboardButton(text=f"⭐ Telegram Stars — {pack['stars']} ⭐", callback_data=f"mon_pay:str:{sid}:{code}")
    ])
    if config.CRYPTOBOT_TOKEN:
        rows.append([
            InlineKeyboardButton(text=f"🪙 CryptoBot — {pack['usd']} USDT", callback_data=f"mon_pay:cry:{sid}:{code}")
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"mon_promo:{sid}")])

    text = (
        f"🛒 <b>{html.escape(pack['title'])}</b>\n"
        f"🖥 Сервер: <b>{html.escape(srv['name'])}</b>\n\n"
        "<i>Услуга применяется внутри каталога Telegram-бота (после оплаты сервер автоматически публикуется).</i>\n\n"
        "Выбери способ оплаты:"
    )
    await update_screen(bot, call.from_user.id, text, InlineKeyboardMarkup(inline_keyboard=rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_pay:"))
async def cb_mon_pay(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, method, sid_str, code = call.data.split(":")
    sid = int(sid_str)
    pack = config.MON_PACKAGES.get(code)
    srv = await mon_db.get_public_server(sid)
    if not srv or not pack or not _can_promote(srv, call.from_user.id):
        await call.answer("Пакет или сервер недоступен.", show_alert=True)
        return

    ok_top, top_msg = await _check_top_slot_available(srv, pack)
    if not ok_top:
        await call.answer("Все слоты ТОП уже заняты.", show_alert=True)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔔 Уведомить о свободном слоте", callback_data="mon_wl_top")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"mon_promo:{sid}")],
        ])
        await update_screen(bot, call.from_user.id, f"🥇 {top_msg}", kb, call=call)
        return

    user_id = call.from_user.id
    if method == "sbp":
        order_id = await mon_db.create_order(
            sid, user_id, pack["type"], code, pack["rub"], pack["stars"], "sbp"
        )
        await state.set_state(BotStates.mon_sbp_receipt)
        await state.update_data(order_id=order_id, sid=sid)
        await update_screen(
            bot,
            user_id,
            f"💳 <b>Оплата заказа #{order_id} по СБП</b>\n"
            f"• Услуга: <b>{html.escape(pack['title'])}</b> ({html.escape(srv['name'])})\n"
            f"• Сумма: <b>{pack['rub']} ₽</b>\n"
            f"• Телефон: <code>{html.escape(config.SBP_PHONE)}</code>\n"
            f"• Банк: <b>{html.escape(config.SBP_BANK)}</b>\n"
            f"• Получатель: <b>{html.escape(config.SBP_RECIPIENT)}</b>\n\n"
            "📸 <b>Отправь сюда скриншот чека или PDF-квитанцию.</b>",
            cancel_kb(f"mon_cancel:{order_id}:{sid}"),
            call=call,
        )
        await call.answer()
        return

    if method == "str":
        order_id = await mon_db.create_order(
            sid, user_id, pack["type"], code, pack["rub"], pack["stars"], "stars"
        )
        await call.message.answer_invoice(
            title=f"{pack['title']} — {srv['name'][:25]}",
            description=f"Продвижение сервера {srv['ip']}:{srv['port']} (заказ #{order_id})",
            payload=f"mon|{order_id}",
            currency="XTR",
            provider_token="",
            prices=[LabeledPrice(label=pack["title"], amount=int(pack["stars"]))],
        )
        await call.answer()
        return

    if method == "cry":
        order_id = await mon_db.create_order(
            sid, user_id, pack["type"], code, pack["rub"], pack["stars"], "cryptobot"
        )
        inv = await create_cryptobot_invoice(
            float(pack["usd"]),
            f"{pack['title']} — {srv['name']} (#{order_id})",
            f"mon|{order_id}",
        )
        if not inv:
            await mon_db.update_order_status(order_id, "cancelled", "Ошибка создания счёта CryptoBot")
            await call.answer("Не удалось создать счёт CryptoBot. Попробуй СБП или Stars.", show_alert=True)
            return
        inv_id = int(inv["invoice_id"])
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=inv["bot_invoice_url"])],
            [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"mon_chk:{order_id}:{inv_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"mon_cancel:{order_id}:{sid}")],
        ])
        await update_screen(
            bot,
            user_id,
            f"🪙 Заказ <b>#{order_id}</b> на <b>{pack['usd']} USDT</b> создан.\n"
            "После оплаты нажми «Проверить оплату»:",
            kb,
            call=call,
        )
        await call.answer()


@router.callback_query(F.data.startswith("mon_cancel:"))
async def cb_mon_cancel(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    _, order_id_str, sid_str = call.data.split(":")
    order_id = int(order_id_str)
    order = await mon_db.get_order(order_id)
    if order and int(order["buyer_id"]) == call.from_user.id and order["status"] == "pending":
        await mon_db.update_order_status(order_id, "cancelled", "Отменён покупателем")
    srv = await mon_db.get_public_server(int(sid_str))
    if srv and _can_promote(srv, call.from_user.id):
        await call.answer("Заказ отменён.")
        call_data = f"mon_promo:{sid_str}"
        fake_text = "Заказ отменён."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Вернуться к тарифам", callback_data=call_data)],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
        ])
        await update_screen(bot, call.from_user.id, fake_text, kb, call=call)
        return
    await call.answer("Отменено.")
    await update_screen(bot, call.from_user.id, "Действие отменено.", home_kb(), call=call)


@router.message(BotStates.mon_sbp_receipt)
async def fsm_mon_sbp_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.photo and not message.document:
        data = await state.get_data()
        await update_screen(
            bot,
            message.from_user.id,
            "Пришли скриншот чека (фотографией) или PDF-квитанцию.",
            cancel_kb(f"mon_cancel:{data.get('order_id', 0)}:{data.get('sid', 0)}"),
        )
        return

    data = await state.get_data()
    order_id = int(data["order_id"])
    await state.clear()

    order = await mon_db.get_order(order_id)
    if not order or order["status"] != "pending":
        await update_screen(bot, message.from_user.id, "Этот заказ уже неактивен.", home_kb())
        return

    srv = await mon_db.get_public_server(int(order["server_id"]))
    pack = config.MON_PACKAGES.get(order["pack_code"])
    srv_name = html.escape(srv["name"]) if srv else f"ID {order['server_id']}"
    pack_title = html.escape(pack["title"]) if pack else order["pack_code"]
    user = message.from_user
    uname = f"@{user.username}" if user.username else "без username"

    admin_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"mon_sbp_ok:{order_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mon_sbp_no:{order_id}"),
    ]])
    caption = (
        f"💳 <b>Оплата мониторинга по СБП (заказ #{order_id})</b>\n"
        f"• Услуга: <b>{pack_title}</b> ({order['amount_rub']} ₽)\n"
        f"• Сервер: <b>{srv_name}</b>\n"
        f"• Покупатель: <b>{html.escape(user.full_name)}</b> ({uname}, <code>{user.id}</code>)\n\n"
        "Проверь поступление в банке:"
    )
    for admin_id in config.ADMIN_IDS:
        try:
            if message.photo:
                await bot.send_photo(admin_id, message.photo[-1].file_id, caption=caption, reply_markup=admin_kb)
            else:
                await bot.send_document(admin_id, message.document.file_id, caption=caption, reply_markup=admin_kb)
        except Exception as e:
            logger.warning("Не удалось отправить чек мониторинга админу %s: %s", admin_id, e)

    await update_screen(
        bot,
        user.id,
        f"✅ <b>Чек по заказу #{order_id} отправлен на проверку!</b>\n"
        "Как только перевод подтвердят, услуга активируется автоматически.",
        home_kb(),
    )


@router.callback_query(F.data.startswith("mon_sbp_ok:"))
async def cb_mon_sbp_ok(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    order_id = int(call.data.split(":", 1)[1])
    res = await fulfill_monitoring_order(bot, mon_db, order_id)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if res.get("ok"):
        await call.message.reply(f"✅ Заказ #{order_id} подтверждён: {html.escape(res['summary'])}")
        await call.answer("Услуга активирована!")
    else:
        await call.message.reply(f"⚠️ {html.escape(res.get('error', 'Ошибка'))}")
        await call.answer("Нужна проверка.", show_alert=True)


@router.callback_query(F.data.startswith("mon_sbp_no:"))
async def cb_mon_sbp_no(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    order_id = int(call.data.split(":", 1)[1])
    order = await mon_db.get_order(order_id)
    if not order:
        await call.answer("Заказ не найден.", show_alert=True)
        return
    if not await mon_db.claim_order_for_apply(order_id):
        await call.answer("Заказ уже обработан.", show_alert=True)
        return
    await mon_db.update_order_status(order_id, "rejected", f"Отклонён {call.from_user.id}")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"❌ Заказ #{order_id} отклонён.")
    await call.answer("Отклонено.")
    try:
        await bot.send_message(
            int(order["buyer_id"]),
            f"❌ <b>Платёж по заказу #{order_id} (СБП) не подтверждён.</b>\n"
            "Если перевод точно ушёл — оформи заявку повторно с корректным чеком.",
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("mon_chk:"))
async def cb_mon_chk(call: CallbackQuery, bot: Bot) -> None:
    _, order_id_str, inv_id_str = call.data.split(":")
    order_id, inv_id = int(order_id_str), int(inv_id_str)
    order = await mon_db.get_order(order_id)
    if not order:
        await call.answer("Заказ не найден.", show_alert=True)
        return
    if int(order["buyer_id"]) != call.from_user.id and not is_bot_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    status = await check_cryptobot_invoice(inv_id)
    if status == "paid":
        res = await fulfill_monitoring_order(bot, mon_db, order_id)
        if res.get("ok"):
            await update_screen(
                bot,
                call.from_user.id,
                f"🎉 <b>Оплата подтверждена!</b>\n{html.escape(res['summary'])}",
                home_kb(),
                call=call,
            )
            await call.answer("Активировано!", show_alert=True)
        else:
            await call.answer(res.get("error", "Заказ уже обработан."), show_alert=True)
    elif status == "active":
        await call.answer("Оплата ещё не поступила. Попробуй через несколько секунд.", show_alert=True)
    else:
        await call.answer(f"Статус счёта: {status}", show_alert=True)


@router.message(F.successful_payment, F.successful_payment.invoice_payload.startswith("mon|"))
async def on_mon_successful_payment(message: Message, bot: Bot) -> None:
    payload = message.successful_payment.invoice_payload
    try:
        order_id = int(payload.split("|", 1)[1])
    except ValueError:
        return
    await fulfill_monitoring_order(bot, mon_db, order_id)


# ==============================================================================
# МОДЕРАЦИЯ КАТАЛОГА (ТОЛЬКО ДЛЯ ADMIN_IDS)
# ==============================================================================

@router.callback_query(F.data == "mon_adm")
async def cb_mon_adm(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    st = await mon_db.get_monitoring_stats()
    text = (
        "🛠 <b>Модерация мониторинга</b>\n\n"
        f"• В каталоге: <b>{st['public_cnt']}</b>\n"
        f"• ТОП: <b>{st['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b>\n"
        f"• Буст (в ленте): <b>{st['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b>\n"
        f"• Буст (резерв круга): <b>{st['reserve_cnt']}</b>\n"
        f"• VIP: <b>{st['vip_cnt']}</b>\n"
        f"• Скрыто/забанено: <b>{st['banned_cnt']}</b>\n\n"
        "<i>Заблокировать или снять блок можно прямо из карточки любого сервера в каталоге.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📜 Журнал ТОП / Буст", callback_data="mon_hist")],
        [InlineKeyboardButton(text="⬅️ К каталогу", callback_data="menu_mon")],
    ])
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_hist")
async def cb_mon_hist(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    rows_h = await mon_db.get_recent_history(12)
    if not rows_h:
        body = "Журнал пока пуст."
    else:
        lines = []
        for h in rows_h:
            ts = str(h["created_at"])[5:16].replace("T", " ")
            lines.append(
                f"• <code>{ts}</code> <b>{html.escape(h['name'])}</b> — {html.escape(h['note'])}"
            )
        body = "\n".join(lines)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ К модерации", callback_data="mon_adm"),
    ]])
    await update_screen(bot, call.from_user.id, f"📜 <b>Последние события мониторинга</b>\n\n{body}", kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_ban:"))
async def cb_mon_ban(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    sid = int(call.data.split(":", 1)[1])
    ok, msg = await mon_db.admin_toggle_ban(sid)
    await call.answer(msg, show_alert=True)
    if ok:
        srv = await mon_db.get_public_server(sid)
        if srv:
            text, kb = await _render_public_card(srv, call.from_user.id)
            await update_screen(bot, call.from_user.id, text, kb, call=call)