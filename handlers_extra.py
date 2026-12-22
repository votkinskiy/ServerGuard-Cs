import html
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from bot_shared import (
    BotStates,
    cancel_kb,
    check_cryptobot_invoice,
    create_cryptobot_invoice,
    db,
    home_kb,
    is_bot_admin,
    remove_legacy_reply_kb,
    render_main_menu,
    render_pro_screen,
    render_servers_list,
    try_delete,
    update_screen,
)
from config import config
from cs_engine import deliver_vip_to_server, query_server_a2s, send_hl1_rcon
from scheduler import safe_send_message

logger = logging.getLogger("cs_pilot.extra")
router = Router()


# ==============================================================================
# 1. ТРЕКЕР РАСКРУТОК (БУСТЫ / VIP / TOP)
# ==============================================================================

async def _open_server_boosts(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    boosts = await db.get_server_boosts(sid, limit=8)
    lines = [f"🚀 <b>Раскрутки — {html.escape(srv['name'])}</b>\n"]
    if not boosts:
        lines.append("Записей пока нет. Добавь буст или VIP, чтобы бот замерил прирост онлайна и цену за игрока.")
    else:
        for b in boosts:
            st = "🟢 Активен" if b["is_active"] else "🏁 Завершён"
            gain = max(0, int(b["peak_players"]) - int(b["players_before"]))
            lines.append(
                f"• <b>{html.escape(b['service_name'])}</b> ({b['cost_rub']:.0f} ₽) — {st}\n"
                f"  До: {b['players_before']} → Пик: <b>{b['peak_players']}</b> (+{gain})"
            )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Записать буст / VIP", callback_data=f"boost_add:{sid}")],
        [
            InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
        ],
    ])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb, call=call)
    await call.answer()


@router.callback_query(F.data == "menu_boosts")
async def cb_menu_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    servers = await db.get_user_servers(call.from_user.id)
    if not servers:
        await update_screen(
            bot,
            call.from_user.id,
            "🚀 <b>Раскрутки</b>\n\nСначала добавь хотя бы один сервер.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Добавить сервер", callback_data="srv_add")],
                [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
            ]),
            call=call,
        )
        await call.answer()
        return

    if len(servers) == 1:
        await _open_server_boosts(call, bot, servers[0]["id"])
        return

    rows = [[InlineKeyboardButton(text=f"🚀 {s['name']}", callback_data=f"srv_boosts:{s['id']}")] for s in servers]
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
    await update_screen(
        bot,
        call.from_user.id,
        "🚀 Выбери сервер для трекера раскруток:",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("srv_boosts:"))
async def cb_srv_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_server_boosts(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("boost_add:"))
async def cb_boost_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    if not await db.is_pro(call.from_user.id):
        active = [b for b in await db.get_server_boosts(sid, limit=20) if b["is_active"]]
        if len(active) >= 1:
            await call.answer("На Free доступен 1 активный буст. Подключи PRO для безлимита!", show_alert=True)
            return

    await state.set_state(BotStates.boost_service)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        "🚀 <b>Новый буст (Шаг 1/3)</b>\nВведи сервис и услугу (например: <code>Top-MS VIP</code>):",
        cancel_kb(f"srv_boosts:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.boost_service)
async def fsm_boost_service(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    service_name = (message.text or "").strip()[:50]
    await try_delete(message)
    if not service_name:
        await update_screen(
            bot,
            message.from_user.id,
            "Название не может быть пустым. Введи сервис и услугу:",
            cancel_kb(f"srv_boosts:{sid}"),
        )
        return
    await state.update_data(service_name=service_name)
    await state.set_state(BotStates.boost_cost)
    await update_screen(
        bot,
        message.from_user.id,
        "💵 <b>Шаг 2/3:</b> Введи стоимость в рублях (например: <code>500</code>):",
        cancel_kb(f"srv_boosts:{sid}"),
    )


@router.message(BotStates.boost_cost)
async def fsm_boost_cost(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    await try_delete(message)
    try:
        cost = float((message.text or "").replace(",", ".").strip())
        if cost < 0:
            raise ValueError
    except ValueError:
        await update_screen(
            bot,
            message.from_user.id,
            "Нужно неотрицательное число (например: <code>500</code>). Попробуй снова:",
            cancel_kb(f"srv_boosts:{sid}"),
        )
        return
    await state.update_data(cost_rub=cost)
    await state.set_state(BotStates.boost_hours)
    await update_screen(
        bot,
        message.from_user.id,
        "⏳ <b>Шаг 3/3:</b> Срок в <b>часах</b> (например: <code>24</code> или <code>720</code> для 30 дней):",
        cancel_kb(f"srv_boosts:{sid}"),
    )


@router.message(BotStates.boost_hours)
async def fsm_boost_hours(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    await try_delete(message)
    try:
        hours = int((message.text or "").strip())
        if hours <= 0:
            raise ValueError
    except ValueError:
        await update_screen(
            bot,
            message.from_user.id,
            "Введи целое число часов (например: <code>24</code>):",
            cancel_kb(f"srv_boosts:{sid}"),
        )
        return

    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        await update_screen(bot, message.from_user.id, "Сервер не найден.", home_kb())
        return

    a2s_res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    players_before = a2s_res["human_players"] if a2s_res["online"] else int(srv["last_players"] or 0)

    await db.add_boost(
        server_id=sid,
        owner_id=message.from_user.id,
        service_name=data["service_name"],
        cost_rub=data["cost_rub"],
        duration_hours=hours,
        players_before=players_before,
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 К раскруткам", callback_data=f"srv_boosts:{sid}")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
    ])
    await update_screen(
        bot,
        message.from_user.id,
        f"✅ <b>Раскрутка записана!</b>\n"
        f"Сервис: <b>{html.escape(data['service_name'])}</b> ({data['cost_rub']:.0f} ₽, {hours} ч.)\n"
        f"Стартовый онлайн: <b>{players_before}</b>\n\n"
        "Напомню за 6 часов до конца и пришлю отчёт по приросту.",
        kb,
    )


# ==============================================================================
# 2. КАРМАННЫЙ ПАТРУЛЬ (СКАЧИВАНИЕ .SMA, ГОТОВЫЙ AMXX.CFG, БАН/КИК)
# ==============================================================================

def _build_amxx_cfg_block(srv: Dict[str, Any]) -> str:
    chat_val = str(srv["admin_chat_id"]) if srv.get("admin_chat_id") else "-100СЮДА_ID_АДМИН_ЧАТА"
    return (
        f'tg_api_url "{config.PATROL_PROXY_URL}"\n'
        f'tg_admin_chat_id "{chat_val}"\n'
        f'tg_server_id "{srv["id"]}"\n'
        f'tg_bridge_token "{srv["bridge_token"]}"\n'
        f'tg_report_cooldown "60"\n'
        f'tg_abuse_limit "3"\n'
        f'tg_notify_admin_connect "1"'
    )


async def _open_server_patrol(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    chat_info = (
        f"<code>{srv['admin_chat_id']}</code> ✅"
        if srv.get("admin_chat_id")
        else f"не привязан (добавь бота в группу админов и напиши там <code>/bind_chat {sid}</code>)"
    )
    cfg_block = _build_amxx_cfg_block(srv)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Скачать tg_patrol_bridge.sma", callback_data=f"dl_sma:{sid}")],
        [
            InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
        ],
    ])
    await update_screen(
        bot,
        call.from_user.id,
        f"🛡 <b>Патруль — {html.escape(srv['name'])}</b>\n\n"
        f"💬 <b>Чат админов:</b> {chat_info}\n\n"
        "1. Скачай открытый исходник <code>tg_patrol_bridge.sma</code>.\n"
        "2. Скомпилируй (нужен модуль <b>gRIP</b>) и добавь <code>tg_patrol_bridge.amxx</code> в <code>plugins.ini</code>.\n"
        "3. Вставь строки в конец <code>amxx.cfg</code>:\n\n"
        f"<pre>{html.escape(cfg_block)}</pre>",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data == "menu_patrol")
async def cb_menu_patrol(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    servers = await db.get_user_servers(call.from_user.id)
    if not servers:
        await update_screen(
            bot,
            call.from_user.id,
            "🛡 <b>Патруль (.sma)</b>\n\nСначала добавь сервер, чтобы получить личный токен и конфиг.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Добавить сервер", callback_data="srv_add")],
                [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
            ]),
            call=call,
        )
        await call.answer()
        return

    if len(servers) == 1:
        await _open_server_patrol(call, bot, servers[0]["id"])
        return

    rows = [[InlineKeyboardButton(text=f"🛡 {s['name']}", callback_data=f"srv_patrol:{s['id']}")] for s in servers]
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
    await update_screen(
        bot,
        call.from_user.id,
        "🛡 Выбери сервер для настройки патруля:",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("srv_patrol:"))
async def cb_srv_patrol(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_server_patrol(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("dl_sma:"))
async def cb_download_sma(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    candidates = [config.PATROL_SMA_PATH, "tg_patrol_bridge.sma"]
    found_path = next((p for p in candidates if os.path.exists(p)), None)
    if not found_path:
        await call.answer("Файл tg_patrol_bridge.sma ещё не загружен на хостинг.", show_alert=True)
        return

    cfg_block = _build_amxx_cfg_block(srv)
    await call.answer("Отправляю плагин...")
    await bot.send_document(
        chat_id=call.from_user.id,
        document=FSInputFile(found_path, filename="tg_patrol_bridge.sma"),
        caption=(
            f"📥 <b>Плагин для {html.escape(srv['name'])}</b>\n\n"
            "Скомпилируй с модулем <b>gRIP</b> и добавь в <code>amxx.cfg</code>:\n"
            f"<pre>{html.escape(cfg_block)}</pre>"
        ),
    )


@router.message(Command("bind_chat"))
async def cmd_bind_chat(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: <code>/bind_chat ID_СЕРВЕРА</code>")
        return
    sid = int(command.args.strip())
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != message.from_user.id:
        await message.answer("❌ Сервер не найден или ты не его владелец.")
        return

    await db.update_server_field(sid, admin_chat_id=message.chat.id)
    srv["admin_chat_id"] = message.chat.id
    cfg_block = _build_amxx_cfg_block(srv)
    await message.answer(
        f"✅ Чат (<code>{message.chat.id}</code>) привязан для <b>{html.escape(srv['name'])}</b>!\n\n"
        "Обновлённые строки для <code>amxx.cfg</code>:\n"
        f"<pre>{html.escape(cfg_block)}</pre>"
    )


@router.callback_query(F.data.startswith("patrol:"))
async def cb_patrol_action(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    if len(parts) < 4:
        await call.answer("Некорректные данные.", show_alert=True)
        return
    action, sid_str, target = parts[1], parts[2], parts[3]
    srv = await db.get_server(int(sid_str))
    if not srv:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if call.from_user.id != srv["owner_id"] and call.message.chat.id != srv.get("admin_chat_id"):
        await call.answer("Нет прав.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Для удалённого бана/кика задай RCON в настройках сервера.", show_alert=True)
        return

    cmd_map = {
        "kick": f'amx_kick "{target}" "Telegram Patrol"',
        "ban1d": f'amx_ban 1440 "{target}" "Telegram Patrol"',
        "banperm": f'amx_ban 0 "{target}" "Telegram Patrol"',
    }
    cmd = cmd_map.get(action)
    if not cmd:
        await call.answer("Неизвестное действие.", show_alert=True)
        return

    ok, resp = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    if ok:
        await call.answer("Команда выполнена!", show_alert=True)
        await call.message.reply(
            f"🛡 <b>{html.escape(call.from_user.full_name)}</b> выполнил <code>{action}</code> для <code>{html.escape(target)}</code>."
        )
    else:
        await call.answer(f"Ошибка RCON: {resp[:150]}", show_alert=True)


# ==============================================================================
# 3. АВТОДОНАТ VIP (МАГАЗИН ВЛАДЕЛЬЦА + ПОКУПКА ИГРОКАМИ ЧЕРЕЗ STARS)
# ==============================================================================

async def _open_server_vip(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    me = await bot.get_me()
    shop_link = f"https://t.me/{me.username}?start=shop_{sid}"
    products = await db.get_server_products(sid)

    lines = [
        f"💎 <b>Автодонат VIP — {html.escape(srv['name'])}</b>\n",
        f"🔗 <b>Ссылка на магазин для игроков:</b>\n<code>{shop_link}</code>\n",
        "<i>Размести её в чате сервера, MOTD или группе. За 48 часов до конца VIP бот сам напомнит игроку о продлении.</i>\n",
    ]
    rows = []
    if not products:
        lines.append("Товаров пока нет.")
    else:
        lines.append("<b>Активные привилегии:</b>")
        for p in products:
            lines.append(
                f"• <b>{html.escape(p['title'])}</b> — флаги <code>{p['flags']}</code>, "
                f"{p['days']} дн., <b>{p['price_stars']} ⭐</b>"
            )
            rows.append([
                InlineKeyboardButton(
                    text=f"🗑 Удалить «{p['title']}»",
                    callback_data=f"vip_del:{sid}:{p['id']}",
                )
            ])

    rows.append([InlineKeyboardButton(text="➕ Добавить привилегию", callback_data=f"vip_add:{sid}")])
    rows.append([
        InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
    ])

    await update_screen(
        bot,
        call.from_user.id,
        "\n".join(lines),
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data == "menu_vip")
async def cb_menu_vip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    servers = await db.get_user_servers(call.from_user.id)
    if not servers:
        await update_screen(
            bot,
            call.from_user.id,
            "💎 <b>Автодонат VIP</b>\n\nСначала добавь хотя бы один сервер.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Добавить сервер", callback_data="srv_add")],
                [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
            ]),
            call=call,
        )
        await call.answer()
        return

    if len(servers) == 1:
        await _open_server_vip(call, bot, servers[0]["id"])
        return

    rows = [[InlineKeyboardButton(text=f"💎 {s['name']}", callback_data=f"srv_vip:{s['id']}")] for s in servers]
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
    await update_screen(
        bot,
        call.from_user.id,
        "💎 Выбери сервер для настройки магазина VIP:",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("srv_vip:"))
async def cb_srv_vip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_server_vip(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("vip_del:"))
async def cb_vip_del(call: CallbackQuery, bot: Bot) -> None:
    parts = call.data.split(":")
    if len(parts) < 3:
        await call.answer("Некорректные данные.", show_alert=True)
        return
    sid, pid = int(parts[1]), int(parts[2])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.delete_vip_product(pid, sid)
    await _open_server_vip(call, bot, sid)


@router.callback_query(F.data.startswith("vip_add:"))
async def cb_vip_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if not await db.is_pro(call.from_user.id):
        await call.answer("Модуль автодоната VIP доступен в тарифе ⚡ PRO!", show_alert=True)
        return
    await state.set_state(BotStates.vip_title)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        "💎 <b>Новая привилегия (Шаг 1/4)</b>\nВведи название (например: <code>VIP Gold</code>):",
        cancel_kb(f"srv_vip:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.vip_title)
async def fsm_vip_title(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    title = (message.text or "").strip()[:40]
    await try_delete(message)
    if not title:
        await update_screen(
            bot,
            message.from_user.id,
            "Название не может быть пустым. Попробуй снова:",
            cancel_kb(f"srv_vip:{sid}"),
        )
        return
    await state.update_data(title=title)
    await state.set_state(BotStates.vip_flags)
    await update_screen(
        bot,
        message.from_user.id,
        "🏳️ <b>Шаг 2/4:</b> Введи AMXX-флаги доступа (например: <code>t</code> или <code>bit</code>):",
        cancel_kb(f"srv_vip:{sid}"),
    )


@router.message(BotStates.vip_flags)
async def fsm_vip_flags(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    flags = re.sub(r"[^a-zA-Z]", "", (message.text or "").strip())
    await try_delete(message)
    if not flags:
        await update_screen(
            bot,
            message.from_user.id,
            "Введи латинские буквы флагов (например: <code>t</code>):",
            cancel_kb(f"srv_vip:{sid}"),
        )
        return
    await state.update_data(flags=flags)
    await state.set_state(BotStates.vip_days)
    await update_screen(
        bot,
        message.from_user.id,
        "📅 <b>Шаг 3/4:</b> На сколько дней выдаётся привилегия? (например: <code>30</code>):",
        cancel_kb(f"srv_vip:{sid}"),
    )


@router.message(BotStates.vip_days)
async def fsm_vip_days(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    await try_delete(message)
    try:
        days = int((message.text or "").strip())
        if days <= 0:
            raise ValueError
    except ValueError:
        await update_screen(
            bot,
            message.from_user.id,
            "Введи целое число дней (например: <code>30</code>):",
            cancel_kb(f"srv_vip:{sid}"),
        )
        return
    await state.update_data(days=days)
    await state.set_state(BotStates.vip_price_stars)
    await update_screen(
        bot,
        message.from_user.id,
        "⭐ <b>Шаг 4/4:</b> Цена в Telegram Stars (например: <code>100</code>):",
        cancel_kb(f"srv_vip:{sid}"),
    )


@router.message(BotStates.vip_price_stars)
async def fsm_vip_price_stars(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    await try_delete(message)
    try:
        stars = int((message.text or "").strip())
        if stars <= 0:
            raise ValueError
    except ValueError:
        await update_screen(
            bot,
            message.from_user.id,
            "Введи целое число Stars (например: <code>100</code>):",
            cancel_kb(f"srv_vip:{sid}"),
        )
        return

    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        await update_screen(bot, message.from_user.id, "Сервер не найден.", home_kb())
        return
    method = "mysql" if srv.get("mysql_host") else "ftp"
    await db.add_vip_product(
        server_id=sid,
        title=data["title"],
        flags=data["flags"],
        days=data["days"],
        price_rub=stars * 2,
        price_stars=stars,
        delivery_method=method,
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💎 К магазину VIP", callback_data=f"srv_vip:{sid}")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
    ])
    await update_screen(
        bot,
        message.from_user.id,
        f"✅ Привилегия <b>{html.escape(data['title'])}</b> добавлена!\n"
        f"Метод автовыдачи: <code>{method.upper()}</code>.",
        kb,
    )


# --- Покупка VIP игроком ---

@router.callback_query(F.data.startswith("buyvip:"))
async def cb_buyvip(call: CallbackQuery, state: FSMContext) -> None:
    pid = int(call.data.split(":")[1])
    product = await db.get_vip_product(pid)
    if not product or not product["is_active"]:
        await call.answer("Этот тариф больше недоступен.", show_alert=True)
        return

    await state.set_state(BotStates.buy_vip_auth)
    await state.update_data(product_id=pid)
    await call.message.answer(
        f"💎 Покупка <b>{html.escape(product['title'])}</b> ({product['days']} дн. — {product['price_stars']} ⭐)\n\n"
        "Введи свой <b>SteamID</b> (например <code>STEAM_0:1:123456</code>) или <b>Ник</b> на сервере:",
        reply_markup=cancel_kb("menu_home"),
    )
    await call.answer()


@router.message(BotStates.buy_vip_auth)
async def fsm_buy_vip_auth(message: Message, state: FSMContext) -> None:
    auth = (message.text or "").strip().replace('"', "").replace("|", "")[:32]
    if not auth:
        await message.answer("Введи корректный SteamID или ник:")
        return

    data = await state.get_data()
    pid = data["product_id"]
    await state.update_data(player_auth=auth)

    if auth.upper().startswith("STEAM_"):
        await state.clear()
        await send_vip_stars_invoice(message, pid, auth, "")
    else:
        await state.set_state(BotStates.buy_vip_pass)
        await message.answer(
            "🔑 Придумай пароль для входа по нику (в консоли CS нужно будет ввести <code>setinfo _pw ПАРОЛЬ</code>):",
            reply_markup=cancel_kb("menu_home"),
        )


@router.message(BotStates.buy_vip_pass)
async def fsm_buy_vip_pass(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip().replace('"', "").replace("|", "")[:16]
    await try_delete(message)
    if not pw:
        await message.answer("Пароль не может быть пустым. Попробуй снова:")
        return
    data = await state.get_data()
    await state.clear()
    await send_vip_stars_invoice(message, data["product_id"], data["player_auth"], pw)


async def send_vip_stars_invoice(message: Message, product_id: int, player_auth: str, player_pass: str) -> None:
    product = await db.get_vip_product(product_id)
    if not product:
        await message.answer("Этот тариф больше недоступен.")
        return
    payload = f"vip|{product_id}|{player_auth[:32]}|{player_pass[:16]}"
    await message.answer_invoice(
        title=f"{product['title']} ({product['days']} дн.)",
        description=f"Автовыдача на аккаунт: {player_auth}",
        payload=payload,
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label=product["title"], amount=int(product["price_stars"]))],
    )


# ==============================================================================
# 4. ТАРИФ PRO И ОПЛАТЫ (СБП + TELEGRAM STARS + CRYPTOBOT)
# ==============================================================================

@router.callback_query(F.data == "menu_pro")
async def cb_menu_pro(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await render_pro_screen(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "buy_pro_sbp")
async def cb_buy_pro_sbp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_sbp_receipt)
    await update_screen(
        bot,
        call.from_user.id,
        f"💳 <b>Оплата PRO по СБП ({config.PRO_DAYS} дн.)</b>\n\n"
        f"• Сумма: <b>{config.PRO_PRICE_RUB} ₽</b>\n"
        f"• Телефон (СБП): <code>{html.escape(config.SBP_PHONE)}</code>\n"
        f"• Банк: <b>{html.escape(config.SBP_BANK)}</b>\n"
        f"• Получатель: <b>{html.escape(config.SBP_RECIPIENT)}</b>\n\n"
        "📸 <b>После перевода отправь сюда скриншот чека (или PDF-квитанцию).</b>",
        cancel_kb("menu_pro"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.wait_sbp_receipt)
async def fsm_sbp_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.photo and not message.document:
        await update_screen(
            bot,
            message.from_user.id,
            "Пришли скриншот чека (фотографией) или PDF-квитанцию.",
            cancel_kb("menu_pro"),
        )
        return

    user = message.from_user
    await state.clear()

    admin_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"✅ Подтвердить (+{config.PRO_DAYS} дн. PRO)",
            callback_data=f"sbp_ok:{user.id}",
        ),
        InlineKeyboardButton(
            text="❌ Отклонить",
            callback_data=f"sbp_no:{user.id}",
        ),
    ]])
    uname = f"@{user.username}" if user.username else "без username"
    caption = (
        f"💳 <b>Новая оплата PRO по СБП ({config.PRO_PRICE_RUB} ₽)</b>\n"
        f"👤 <b>{html.escape(user.full_name)}</b> ({uname})\n"
        f"🆔 ID: <code>{user.id}</code>\n\n"
        "Проверь поступление в банке и нажми кнопку ниже:"
    )

    for admin_id in config.ADMIN_IDS:
        try:
            if message.photo:
                await bot.send_photo(
                    chat_id=admin_id,
                    photo=message.photo[-1].file_id,
                    caption=caption,
                    reply_markup=admin_kb,
                )
            elif message.document:
                await bot.send_document(
                    chat_id=admin_id,
                    document=message.document.file_id,
                    caption=caption,
                    reply_markup=admin_kb,
                )
        except Exception as e:
            logger.warning("Не удалось отправить чек СБП админу %s: %s", admin_id, e)

    await update_screen(
        bot,
        user.id,
        "✅ <b>Чек отправлен на проверку!</b>\n"
        "Как только перевод подтвердят, бот пришлёт уведомление об активации ⚡ <b>PRO</b>.",
        home_kb(),
    )


@router.callback_query(F.data.startswith("sbp_ok:"))
async def cb_sbp_approve(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return

    uid = int(call.data.split(":")[1])
    until = await db.grant_pro(uid, config.PRO_DAYS)
    dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")

    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"✅ Оплата подтверждена! Пользователю <code>{uid}</code> выдан PRO до <b>{dt}</b>.")
    await call.answer("PRO активирован!")

    await safe_send_message(
        bot,
        uid,
        f"🎉 <b>Оплата по СБП подтверждена!</b>\nТариф ⚡ <b>PRO</b> активирован до <b>{dt}</b>. Спасибо!",
    )


@router.callback_query(F.data.startswith("sbp_no:"))
async def cb_sbp_reject(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return

    uid = int(call.data.split(":")[1])
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"❌ Оплата пользователя <code>{uid}</code> отклонена.")
    await call.answer("Отклонено.")

    await safe_send_message(
        bot,
        uid,
        "❌ <b>Платёж по СБП не подтверждён.</b>\n"
        "Если перевод точно ушёл — проверь реквизиты и отправь чек ещё раз через «⚡ PRO и оплата».",
    )


@router.callback_query(F.data == "buy_pro_stars")
async def cb_buy_pro_stars(call: CallbackQuery) -> None:
    await call.message.answer_invoice(
        title=f"PRO-подписка на {config.PRO_DAYS} дней",
        description="До 10 серверов, ИИ-разбор логов и .sma, обвал онлайна, пакетный FastDL и автодонат VIP.",
        payload=f"pro|{call.from_user.id}|{config.PRO_DAYS}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label=f"PRO-тариф ({config.PRO_DAYS} дн.)", amount=config.PRO_PRICE_STARS)],
    )
    await call.answer()


@router.callback_query(F.data == "buy_pro_crypto")
async def cb_buy_pro_crypto(call: CallbackQuery, bot: Bot) -> None:
    inv = await create_cryptobot_invoice(
        config.PRO_PRICE_USD,
        f"PRO-подписка CS Helper ({config.PRO_DAYS} дн.)",
        f"pro|{call.from_user.id}",
    )
    if not inv:
        await call.answer("Не удалось создать счёт CryptoBot. Попробуй СБП или Stars.", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Перейти к оплате", url=inv["bot_invoice_url"])],
        [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"chk_crypto:{inv['invoice_id']}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_pro")],
    ])
    await update_screen(
        bot,
        call.from_user.id,
        f"🪙 Счёт на <b>{config.PRO_PRICE_USD} USDT</b> создан. После оплаты нажми «Проверить оплату»:",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("chk_crypto:"))
async def cb_chk_crypto(call: CallbackQuery, bot: Bot) -> None:
    invoice_id = int(call.data.split(":")[1])
    status = await check_cryptobot_invoice(invoice_id)
    if status == "paid":
        until = await db.grant_pro(call.from_user.id, config.PRO_DAYS)
        dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")
        await update_screen(
            bot,
            call.from_user.id,
            f"🎉 Оплата подтверждена! Тариф ⚡ <b>PRO</b> активирован до <b>{dt}</b>.",
            home_kb(),
            call=call,
        )
        await call.answer("PRO активирован!", show_alert=True)
    elif status == "active":
        await call.answer("Оплата ещё не поступила. Попробуй через несколько секунд.", show_alert=True)
    else:
        await call.answer(f"Статус счёта: {status}", show_alert=True)


@router.pre_checkout_query()
async def on_pre_checkout(pre_checkout: PreCheckoutQuery) -> None:
    await pre_checkout.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message, bot: Bot) -> None:
    payload = message.successful_payment.invoice_payload

    if payload.startswith("pro|"):
        _, uid_str, days_str = payload.split("|")
        until = await db.grant_pro(int(uid_str), int(days_str))
        dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")
        await message.answer(
            f"🎉 Спасибо за оплату! Тариф ⚡ <b>PRO</b> активирован до <b>{dt}</b>.",
            reply_markup=home_kb(),
        )
        return

    if payload.startswith("vip|"):
        parts = payload.split("|")
        pid = int(parts[1])
        player_auth = parts[2]
        player_pass = parts[3] if len(parts) > 3 else ""

        product = await db.get_vip_product(pid)
        if not product:
            await message.answer("Оплата прошла, но товар не найден. Обратись к владельцу сервера.")
            return
        srv = await db.get_server(product["server_id"])
        if not srv:
            await message.answer("Оплата прошла, но сервер не найден. Обратись к администратору бота.")
            return

        await db.add_vip_sale(
            product_id=pid,
            server_id=srv["id"],
            buyer_tg_id=message.from_user.id,
            player_auth=player_auth,
            player_pass=player_pass,
            flags=product["flags"],
            days=product["days"],
        )

        ok, deliver_msg = await deliver_vip_to_server(
            srv, player_auth, player_pass, product["flags"], product["days"], product["delivery_method"]
        )
        if ok:
            pass_hint = f"\n🔑 Пароль: <code>setinfo _pw {html.escape(player_pass)}</code>" if player_pass else ""
            await message.answer(
                f"🎉 <b>Привилегия «{html.escape(product['title'])}» выдана!</b>\n"
                f"🖥 Сервер: <b>{html.escape(srv['name'])}</b> (<code>{srv['ip']}:{srv['port']}</code>)\n"
                f"👤 Аккаунт: <code>{html.escape(player_auth)}</code>{pass_hint}\n\n"
                f"<i>{html.escape(deliver_msg)}</i>"
            )
        else:
            await message.answer(
                "✅ Оплата прошла! Автовыдача временно недоступна — владелец получил уведомление и выдаст права вручную."
            )

        await safe_send_message(
            bot,
            srv["owner_id"],
            (
                f"💰 <b>Новая продажа VIP на {html.escape(srv['name'])}!</b>\n"
                f"Тариф: <b>{html.escape(product['title'])}</b> ({product['price_stars']} ⭐)\n"
                f"Игрок: <code>{html.escape(player_auth)}</code> (TG: <code>{message.from_user.id}</code>)\n"
                f"Статус выдачи: {html.escape(deliver_msg)}"
            ),
        )


# ==============================================================================
# 5. АДМИН-ПАНЕЛЬ ВЛАДЕЛЬЦА БОТА (/admin + РУЧНОЙ БЭКАП SQLITE)
# ==============================================================================

async def render_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    st = await db.get_bot_stats()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💾 Скачать бэкап SQLite (.db)", callback_data="adm_backup")],
        [InlineKeyboardButton(text="⚡ Выдать PRO пользователю", callback_data="adm_grant_pro")],
        [InlineKeyboardButton(text="📢 Рассылка всем", callback_data="adm_broadcast")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
    ])
    text = (
        "🛠 <b>Админ-панель бота</b>\n\n"
        f"👤 Пользователей: <b>{st['users']}</b> (PRO: <b>{st['pro_users']}</b>)\n"
        f"🖥 Серверов: <b>{st['servers']}</b>\n"
        f"🚀 Активных бустов: <b>{st['active_boosts']}</b>\n"
        f"💎 Продаж VIP: <b>{st['vip_sales']}</b>\n"
        f"🩺 Разобрано крашей: <b>{st['crashes']}</b>"
    )
    return text, kb


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)
    text, kb = await render_admin_panel()
    await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "menu_admin")
async def cb_menu_admin(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        await call.answer("Нет прав.", show_alert=True)
        return
    await state.clear()
    text, kb = await render_admin_panel()
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "adm_backup")
async def cb_adm_backup(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    if not os.path.exists(config.DB_PATH):
        await call.answer("Файл базы данных не найден.", show_alert=True)
        return
    await call.answer("Отправляю бэкап...")
    await bot.send_document(
        chat_id=call.from_user.id,
        document=FSInputFile(config.DB_PATH),
        caption=f"💾 Ручной бэкап базы <code>{config.DB_PATH}</code> ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
    )


@router.callback_query(F.data == "adm_grant_pro")
async def cb_adm_grant_pro(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_grant_pro)
    await update_screen(
        bot,
        call.from_user.id,
        "⚡ Введи <code>USER_ID ДНИ</code> через пробел (например: <code>123456789 30</code>):",
        cancel_kb("menu_admin"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.admin_grant_pro)
async def fsm_adm_grant_pro(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    parts = (message.text or "").strip().split()
    await try_delete(message)
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await update_screen(
            bot,
            message.from_user.id,
            "Неверный формат. Введи: <code>USER_ID ДНИ</code>",
            cancel_kb("menu_admin"),
        )
        return
    uid, days = int(parts[0]), int(parts[1])
    await state.clear()
    until = await db.grant_pro(uid, days)
    dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")
    text, kb = await render_admin_panel()
    await update_screen(
        bot,
        message.from_user.id,
        f"✅ Пользователю <code>{uid}</code> выдан PRO на {days} дн. (до {dt}).\n\n{text}",
        kb,
    )
    await safe_send_message(bot, uid, f"🎁 Тебе активирована подписка ⚡ <b>PRO</b> до <b>{dt}</b>!")


@router.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_broadcast)
    await update_screen(
        bot,
        call.from_user.id,
        "📢 Введи текст рассылки (поддерживается HTML-разметка):",
        cancel_kb("menu_admin"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.admin_broadcast)
async def fsm_adm_broadcast(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    text_msg = message.text or ""
    await try_delete(message)
    await state.clear()
    users = await db.get_all_user_ids()
    sent = 0
    for uid in users:
        if await safe_send_message(bot, uid, text_msg):
            sent += 1
    panel_text, kb = await render_admin_panel()
    await update_screen(
        bot,
        message.from_user.id,
        f"📢 Рассылка завершена: доставлено <b>{sent}</b> из <b>{len(users)}</b>.\n\n{panel_text}",
        kb,
    )


# ==============================================================================
# 6. ПЕРЕХВАТ СТАРЫХ НИЖНИХ КНОПОК (ЕСЛИ ОСТАЛИСЬ В КЭШЕ TELEGRAM)
# ==============================================================================

LEGACY_BUTTONS = {
    "🖥 Мои серверы",
    "🩺 Доктор крашей",
    "📦 FastDL Оптимизатор",
    "🚀 Раскрутки",
    "💎 Автодонат VIP",
    "⚡ PRO / Безопасность",
}


@router.message(F.text.in_(LEGACY_BUTTONS))
async def handle_legacy_reply_buttons(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    user_id = message.from_user.id
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)

    btn = message.text
    if btn == "🖥 Мои серверы":
        text, kb = await render_servers_list(user_id)
        await update_screen(bot, user_id, text, kb)
    elif btn == "🩺 Доктор крашей":
        await state.set_state(BotStates.wait_crash_log)
        await update_screen(
            bot,
            user_id,
            "🩺 <b>Доктор крашей и плагинов CS 1.6</b>\n\n"
            "Отправь файл <code>error_*.log</code>, исходник <code>.sma</code> или вставь текст ошибки.",
            cancel_kb("menu_home"),
        )
    elif btn == "📦 FastDL Оптимизатор":
        await state.set_state(BotStates.wait_fastdl_file)
        await update_screen(
            bot,
            user_id,
            "📦 <b>Оптимизатор FastDL</b>\n\nПришли файл для сжатия в <code>.bz2</code> (или <code>.zip</code> на PRO).",
            cancel_kb("menu_home"),
        )
    elif btn == "🚀 Раскрутки":
        servers = await db.get_user_servers(user_id)
        if not servers:
            await update_screen(bot, user_id, "🚀 Сначала добавь хотя бы один сервер.", home_kb())
        else:
            rows = [[InlineKeyboardButton(text=f"🚀 {s['name']}", callback_data=f"srv_boosts:{s['id']}")] for s in servers]
            rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
            await update_screen(bot, user_id, "🚀 Выбери сервер для трекера раскруток:", InlineKeyboardMarkup(inline_keyboard=rows))
    elif btn == "💎 Автодонат VIP":
        servers = await db.get_user_servers(user_id)
        if not servers:
            await update_screen(bot, user_id, "💎 Сначала добавь хотя бы один сервер.", home_kb())
        else:
            rows = [[InlineKeyboardButton(text=f"💎 {s['name']}", callback_data=f"srv_vip:{s['id']}")] for s in servers]
            rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
            await update_screen(bot, user_id, "💎 Выбери сервер для настройки магазина VIP:", InlineKeyboardMarkup(inline_keyboard=rows))
    elif btn == "⚡ PRO / Безопасность":
        text, kb = await render_pro_screen(user_id)
        await update_screen(bot, user_id, text, kb)
    else:
        text, kb = await render_main_menu(user_id)
        await update_screen(bot, user_id, text, kb)