import asyncio
import html
import logging
import os
import re
import secrets
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LabeledPrice,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from config import config
from database import (
    Database,
    MonitoringDB,
    MonitoringHousekeeper,
    MonitorScheduler,
    analyze_crash_log,
    build_widget_view,
    cleanup_notifications,
    deliver_vip_to_server,
    disable_plugin_ftp,
    dispatch_monitoring_events,
    fetch_latest_error_log_ftp,
    format_utc_dt,
    fulfill_monitoring_order,
    is_in_maintenance,
    optimize_fastdl_file,
    query_server_a2s,
    safe_send_message,
    send_hl1_rcon,
    vault,
)
from webapp_api import create_webapp

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("cs_pilot")

db = Database(config.DB_PATH)
mon_db = MonitoringDB(config.DB_PATH)
router = Router()

BOT_USERNAME: str = ""
last_menu_msg: Dict[int, int] = {}
_mon_filters: Dict[int, Dict[str, Any]] = {}
_mon_ref_cd: Dict[int, float] = {}


class BotStates(StatesGroup):
    add_srv_name = State()
    add_srv_addr = State()
    add_helper = State()
    autopilot_custom_map = State()
    set_rcon = State()
    set_ftp = State()
    set_mysql = State()
    send_rcon_cmd = State()
    rcon_say = State()
    wait_crash_log = State()
    wait_fastdl_file = State()
    tool_check_ip = State()
    tool_uini_auth = State()
    boost_service = State()
    boost_cost = State()
    boost_hours = State()
    gw_prize = State()
    vip_title = State()
    vip_flags = State()
    vip_days = State()
    vip_price_stars = State()
    buy_vip_auth = State()
    buy_vip_pass = State()
    wait_sbp_receipt = State()
    admin_broadcast = State()
    admin_grant_pro = State()
    admin_restore_db = State()
    mon_search = State()
    mon_edit_desc = State()
    mon_sbp_receipt = State()
    radar_map = State()
    tkt_text = State()
    tkt_reply = State()


# ==============================================================================
# УТИЛИТЫ, ПРАВА ДОСТУПА И ЕДИНОЕ ОКНО ИНТЕРФЕЙСА
# ==============================================================================

def is_bot_admin(uid: int) -> bool:
    return uid in config.ADMIN_IDS


async def get_srv_role(sid: int, uid: int) -> Tuple[Optional[Dict[str, Any]], str]:
    srv = await db.get_server(sid)
    if not srv:
        return None, ""
    if int(srv["owner_id"]) == uid:
        return srv, "owner"
    if await db.is_server_helper(sid, uid):
        return srv, "helper"
    return srv, ""


def btn(text: str, cb: str = "", url: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url) if url else InlineKeyboardButton(text=text, callback_data=cb)


def kb_rows(rows: List[List[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_kb() -> InlineKeyboardMarkup:
    return kb_rows([[btn("🏠 Главное меню", "menu_home")]])


def cancel_kb(back_cb: str = "menu_home") -> InlineKeyboardMarkup:
    return kb_rows([[btn("❌ Отмена", back_cb)]])


def format_ai_html(text: str) -> str:
    blocks: List[str] = []

    def _save(m: re.Match) -> str:
        blocks.append(f"<pre>{html.escape(m.group(1).strip(chr(10)))}</pre>")
        return f"@@CB{len(blocks) - 1}@@"

    tmp = re.sub(r"`{3}(?:\w+)?\n?(.*?)`{3}", _save, text, flags=re.DOTALL)
    safe = html.escape(tmp)
    safe = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", safe)
    safe = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", safe)
    for idx, bhtml in enumerate(blocks):
        safe = safe.replace(f"@@CB{idx}@@", bhtml)
    return safe


async def try_delete(msg: Optional[Message]) -> None:
    if msg:
        try:
            await msg.delete()
        except Exception:
            pass


async def remove_legacy_reply_kb(bot: Bot, chat_id: int) -> None:
    try:
        tmp = await bot.send_message(chat_id, "⏳", reply_markup=ReplyKeyboardRemove())
        await tmp.delete()
    except Exception:
        pass


async def update_screen(
    bot: Bot, uid: int, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, call: Optional[CallbackQuery] = None
) -> Optional[Message]:
    await cleanup_notifications(bot, uid)

    if call and call.message:
        try:
            m = await call.message.edit_text(text, reply_markup=reply_markup)
            last_menu_msg[uid] = m.message_id
            return m
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                last_menu_msg[uid] = call.message.message_id
                return call.message
        except Exception:
            pass

    prev = last_menu_msg.get(uid)
    if prev:
        try:
            return await bot.edit_message_text(chat_id=uid, message_id=prev, text=text, reply_markup=reply_markup)
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return None
        except Exception:
            pass
        try:
            await bot.delete_message(chat_id=uid, message_id=prev)
        except Exception:
            pass

    m = await bot.send_message(chat_id=uid, text=text, reply_markup=reply_markup)
    last_menu_msg[uid] = m.message_id
    return m


async def create_cryptobot_invoice(amount_usd: float, desc: str, payload: str) -> Optional[Dict[str, Any]]:
    if not config.CRYPTOBOT_TOKEN:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.post(
                "https://pay.crypt.bot/api/createInvoice",
                headers={"Crypto-Pay-API-Token": config.CRYPTOBOT_TOKEN},
                json={"currency_type": "fiat", "fiat": "USD", "amount": str(amount_usd), "description": desc, "payload": payload},
            ) as r:
                data = await r.json()
                return data["result"] if data.get("ok") else None
    except Exception as e:
        logger.warning("CryptoBot createInvoice: %s", e)
        return None


async def check_cryptobot_invoice(inv_id: int) -> str:
    if not config.CRYPTOBOT_TOKEN:
        return "error"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(
                "https://pay.crypt.bot/api/getInvoices",
                headers={"Crypto-Pay-API-Token": config.CRYPTOBOT_TOKEN},
                params={"invoice_ids": str(inv_id)},
            ) as r:
                data = await r.json()
                if data.get("ok") and data["result"]["items"]:
                    return data["result"]["items"][0]["status"]
    except Exception as e:
        logger.warning("CryptoBot getInvoices: %s", e)
    return "error"


# ==============================================================================
# 1. ГЛАВНОЕ МЕНЮ (ХАБ MINI APP), ОНБОРДИНГ, СПРАВКА И НАСТРОЙКИ
# ==============================================================================

def _webapp_url(query: str = "") -> str:
    base = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        return ""
    return f"{base}?{query}" if query else base


def main_menu_kb(uid: int) -> InlineKeyboardMarkup:
    url = _webapp_url()
    rows = []
    if url:
        rows.append([InlineKeyboardButton(text="🚀 Открыть ServerGuard CS", web_app=WebAppInfo(url=url))])
    else:
        rows.append([btn("🎮 Игрокам (Каталог)", "menu_mon")])
        rows.append([btn("🖥 Мои серверы", "menu_servers"), btn("🛠 Утилиты", "menu_tools")])
    if is_bot_admin(uid):
        rows.append([btn("🛠 Админ-панель бота", "menu_admin")])
    return kb_rows(rows)


async def render_main_menu(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    srvs = await db.get_user_servers(uid)
    hsrvs = await db.get_helper_servers(uid)
    favs = await db.get_user_favorites(uid)
    rads = await db.get_user_radars(uid)
    tot_srv = len(srvs) + len(hsrvs)
    onl = sum(1 for s in (srvs + hsrvs) if s.get("is_online"))
    summary = (
        f"🖥 Серверов: <b>{tot_srv}</b> (онлайн: {onl}) · ⭐ Избранное: <b>{len(favs)}</b> · 🔔 Радары: <b>{len(rads)}</b>"
        if tot_srv else
        f"⭐ Избранное: <b>{len(favs)}</b> · 🔔 Радары: <b>{len(rads)}</b>"
    )
    text = (
        "🎮 <b>ServerGuard CS</b>\n\n"
        "Всё управление серверами, каталог, живой онлайн, RCON-консоль, ИИ-доктор крашей и FastDL работают внутри приложения.\n\n"
        "🔔 <i>Этот чат используется для мгновенных уведомлений: падения сервера, радары онлайна/карты, заявки игроков, утренние сводки и готовые файлы FastDL.</i>\n\n"
        f"{summary}"
    )
    return text, main_menu_kb(uid)


def render_onboarding() -> Tuple[str, InlineKeyboardMarkup]:
    url = _webapp_url()
    text = (
        "👋 <b>Добро пожаловать в ServerGuard CS!</b>\n\n"
        "• <b>Игрокам:</b> живой каталог серверов CS 1.6, подбор «куда зайти», избранное, радары онлайна/карты и розыгрыши VIP.\n"
        "• <b>Админам:</b> мониторинг 24/7, аналитика карт, RCON-консоль, автопилот, ИИ-разбор крашей и сжатие FastDL.\n\n"
        "Нажми кнопку ниже, чтобы открыть приложение:"
    )
    rows = []
    if url:
        rows.append([InlineKeyboardButton(text="🚀 Открыть ServerGuard CS", web_app=WebAppInfo(url=url))])
    else:
        rows.append([btn("🎮 Игрокам (Каталог)", "menu_mon")])
        rows.append([btn("🖥 Добавить свой сервер", "srv_add")])
    return text, kb_rows(rows)


GUIDE_TABS: Dict[str, Tuple[str, str]] = {
    "map": (
        "🗺 Карта меню",
        "❓ <b>Что где находится (карта бота)</b>\n\n"
        "Всё разложено по <b>3 простым разделам</b> — без дублей:\n\n"
        "1️⃣ <b>🎮 Игрокам (Каталог)</b>\n"
        "Поиск серверов, «🎲 Куда зайти?», «⭐ Избранное» и «🔔 Мои радары». "
        "Внутри карточки сервера: список игроков, голосование, радар и «✉️ Написать админу».\n\n"
        "2️⃣ <b>🖥 Мои серверы</b>\n"
        "Всё для владельца и помощников. После добавления по <code>IP:PORT</code> сервер сразу появляется в каталоге. Внутри него:\n"
        "• <b>📉 Аналитика карт</b> — какие карты роняют или поднимают онлайн.\n"
        "• <b>📌 Живой виджет</b> — автообновляемый онлайн прямо в твоём ТГ-чате или канале.\n"
        "• <b>⚙️ Управление</b> — быстрый RCON, автопилот + утренняя сводка, доступ для помощников без паролей, техработы, логи FTP и Патруль.\n"
        "• <b>📈 Игроки и рост</b> — розыгрыш VIP, трекер раскруток, магазин VIP, ТОП/Буст.\n\n"
        "3️⃣ <b>🛠 Утилиты</b>\n"
        "Работают сразу, даже без добавления сервера: ИИ-разбор крашей/<code>.sma</code>, сжатие FastDL, чекер IP и конструктор <code>users.ini</code>.",
    ),
    "players": (
        "🎮 Для игроков",
        "🎮 <b>Справка для игроков</b>\n\n"
        "• <b>Найти живой сервер:</b> нажми «🎮 Игрокам» → фильтруй по моду или жми «🎲 Куда зайти?».\n"
        "• <b>Не заходить на пустой сервер:</b> открой сервер → «🔔 Радар онлайна/карты» → выбери порог игроков или карту. Бот позовёт тебя в Telegram с готовым <code>connect</code>.\n"
        "• <b>Выиграть VIP:</b> если владелец запустил розыгрыш, в карточке сервера будет баннер — просто голосуй раз в сутки.\n"
        "• <b>Разбан или жалоба:</b> в карточке сервера нажми «✉️ Написать админу» — заявка уйдёт владельцу и его помощникам.",
    ),
    "admin": (
        "🖥 Для админов",
        "🖥 <b>Справка для владельцев серверов</b>\n\n"
        "<b>1. Добавь сервер</b> в «🖥 Мои серверы» по <code>IP:PORT</code> — контроль 24/7 и сбор статистики карт включатся сразу.\n"
        "<b>2. Поставь живой виджет</b> в группу или канал сервера («📌 Живой виджет») — игроки увидят онлайн и смогут поставить радар.\n"
        "<b>3. Включи автопилот и утреннюю сводку</b> («⚙️ Управление → 🤖 Автопилот и сводка») — бот сам вернёт нужную карту при пустом сервере и пришлёт отчёт за сутки.\n"
        "<b>4. Добавь помощника</b> («⚙️ Управление → 🤝 Помощники») — зам сможет менять карты, отвечать на заявки и банить по <code>/report</code>, не зная паролей от хостинга.",
    ),
}


@router.callback_query(F.data.startswith("guide:"))
async def cb_guide(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    tab = call.data.split(":", 1)[1]
    if tab not in GUIDE_TABS:
        tab = "map"
    _, text = GUIDE_TABS[tab]
    nav = [
        [btn(f"• {GUIDE_TABS['map'][0]}" if tab == "map" else GUIDE_TABS["map"][0], "guide:map")],
        [btn(f"• {GUIDE_TABS['players'][0]}" if tab == "players" else GUIDE_TABS["players"][0], "guide:players"),
         btn(f"• {GUIDE_TABS['admin'][0]}" if tab == "admin" else GUIDE_TABS["admin"][0], "guide:admin")],
        [btn("⚙️ Уведомления и PRO", "menu_cabinet"), btn("🏠 Главное меню", "menu_home")],
    ]
    await update_screen(bot, call.from_user.id, text, kb_rows(nav), call=call)
    await call.answer()


async def _render_cabinet(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    u = await db.get_user(uid) or {}
    is_pro = await db.is_pro(uid)
    qh = bool(int(u.get("quiet_hours") or 0))
    da = bool(int(u.get("drop_alerts", 1)))
    plan = f"⚡ PRO до {format_utc_dt(u.get('pro_until'))}" if is_pro else f"🆓 Free (все утилиты бесплатны, до {config.FREE_SERVER_LIMIT} серверов)"
    text = (
        f"⚙️ <b>Настройки уведомлений и PRO</b>\n\n"
        f"• Твой Telegram ID: <code>{uid}</code>\n"
        f"• Тариф: <b>{plan}</b>\n"
        f"• 🌙 Тихие часы ({config.QUIET_HOURS_START:02d}:00–{config.QUIET_HOURS_END:02d}:00): <b>{'Вкл' if qh else 'Выкл'}</b>\n"
        f"• 📉 Тревоги обвала онлайна: <b>{'Вкл' if da else 'Выкл'}</b>\n\n"
        "🔒 <i>RCON/FTP/MySQL не обязательны; если указаны — шифруются (Fernet AES) и стираются в 1 клик.</i>"
    )
    kb = kb_rows([
        [btn(f"🌙 Тихие часы: {'ВКЛ' if qh else 'ВЫКЛ'}", "cab_tog:quiet_hours"),
         btn(f"📉 Обвал онлайна: {'ВКЛ' if da else 'ВЫКЛ'}", "cab_tog:drop_alerts")],
        [btn("⚡ Расширить лимит (PRO)", "menu_pro")],
        [btn("⬅️ Справка", "guide:map"), btn("🏠 Главное меню", "menu_home")],
    ])
    return text, kb


@router.callback_query(F.data == "menu_cabinet")
async def cb_menu_cabinet(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await _render_cabinet(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("cab_tog:"))
async def cb_cab_tog(call: CallbackQuery, bot: Bot) -> None:
    val = await db.toggle_user_setting(call.from_user.id, call.data.split(":", 1)[1])
    await call.answer("Включено" if val else "Выключено")
    text, kb = await _render_cabinet(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data == "cab_radars")
async def cb_cab_radars(call: CallbackQuery, bot: Bot) -> None:
    rads = await db.get_user_radars(call.from_user.id)
    lines = ["🔔 <b>Мои активные радары</b>\n\nБот напишет тебе с готовым <code>connect</code>, как только условие сработает:\n"]
    rows = []
    if not rads:
        lines.append("Радаров пока нет. Открой любой сервер в каталоге и нажми «🔔 Радар онлайна/карты».")
    else:
        for r in rads:
            cond = f"онлайн ≥ {r['target_value']}" if r["alert_type"] == "players" else f"карта «{r['target_value']}»"
            lines.append(f"• <b>{html.escape(r['server_name'])}</b> — {html.escape(cond)}")
            rows.append([btn(f"🗑 {r['server_name'][:18]} ({cond})", f"rad_del:{r['id']}:0")])
    rows.append([btn("⬅️ В каталог", "menu_mon"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


async def show_public_vip_shop(message: Message, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv:
        await message.answer("Магазин этого сервера не найден.")
        return
    prods = await db.get_server_products(sid)
    if not prods:
        await message.answer(f"На сервере <b>{html.escape(srv['name'])}</b> пока нет привилегий.")
        return
    rows = [[btn(f"💎 {p['title']} ({p['days']} дн.) — {p['price_stars']} ⭐", f"buyvip:{p['id']}")] for p in prods]
    await message.answer(
        f"💎 <b>Магазин — {html.escape(srv['name'])}</b>\n🌐 <code>{srv['ip']}:{srv['port']}</code>\n\nВыбери тариф:",
        reply_markup=kb_rows(rows),
    )


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    u = message.from_user
    await db.upsert_user(u.id, u.username, u.full_name)
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)

    arg = (command.args or "").strip()
    if arg.startswith(("srv_", "shop_")):
        sid_raw = arg.split("_", 1)[1]
        if sid_raw.isdigit():
            sid = int(sid_raw)
            s = await mon_db.get_public_server(sid)
            if _can_view(s, u.id):
                deep_url = _webapp_url(f"srv={sid}")
                if deep_url:
                    dot = "🟢" if s["is_online"] else "🔴"
                    kb = kb_rows([
                        [InlineKeyboardButton(text="🚀 Открыть сервер в приложении", web_app=WebAppInfo(url=deep_url))],
                        [btn("🏠 Главное меню", "menu_home")],
                    ])
                    await update_screen(
                        bot, u.id,
                        f"{dot} <b>{html.escape(s['name'])}</b>\n"
                        f"🗺 <code>{html.escape(s['last_map'] or '—')}</code> · 👥 <b>{s['last_players']}/{s['last_max_players']}</b>\n"
                        f"🔗 <code>connect {s['ip']}:{s['port']}</code>",
                        kb,
                    )
                    return
                if arg.startswith("shop_"):
                    await show_public_vip_shop(message, sid)
                    return
                text, kb = await _render_pub_card(s, u.id)
                await update_screen(bot, u.id, text, kb)
                return

    if not await db.get_user_servers(u.id) and not await db.get_helper_servers(u.id) and not await db.get_user_favorites(u.id):
        text, kb = render_onboarding()
    else:
        text, kb = await render_main_menu(u.id)
    await update_screen(bot, u.id, text, kb)


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await db.upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)
    text, kb = await render_main_menu(message.from_user.id)
    await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "menu_home")
async def cb_menu_home(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await render_main_menu(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "del_msg")
async def cb_del_msg(call: CallbackQuery) -> None:
    await try_delete(call.message)
    await call.answer()


# ==============================================================================
# 2. МОИ СЕРВЕРЫ (АНАЛИТИКА КАРТ, ВИДЖЕТ, АВТОПИЛОТ, ПОМОЩНИКИ, RCON)
# ==============================================================================

async def render_servers_list(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    srvs = await db.get_user_servers(uid)
    hsrvs = await db.get_helper_servers(uid)
    lim = config.PRO_SERVER_LIMIT if await db.is_pro(uid) else config.FREE_SERVER_LIMIT
    rows = []
    for s in srvs:
        ic = "🔧" if is_in_maintenance(s) else ("🟢" if s["is_online"] else "🔴")
        rows.append([btn(f"{ic} {s['name']} ({s['last_players']}/{s['last_max_players']})", f"srv_view:{s['id']}")])
    for s in hsrvs:
        ic = "🟢" if s["is_online"] else "🔴"
        rows.append([btn(f"🤝 {ic} {s['name']} ({s['last_players']}/{s['last_max_players']})", f"srv_view:{s['id']}")])
    rows.append([btn("➕ Добавить сервер (IP:PORT)", "srv_add")])
    rows.append([btn("❓ Справка админа", "guide:admin"), btn("🏠 Главное меню", "menu_home")])
    hint = "Выбери сервер (🤝 — доступ помощника):" if (srvs or hsrvs) else "Добавь свой первый сервер — нужен только <code>IP:PORT</code>. Он сразу появится в каталоге и получит контроль 24/7."
    return f"🖥 <b>Мои серверы ({len(srvs)}/{lim})</b>\n\n{hint}", kb_rows(rows)


async def render_server_card(srv: Dict[str, Any], role: str = "owner") -> Tuple[str, InlineKeyboardMarkup]:
    sid = srv["id"]
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    st24 = await db.get_online_stats_24h(sid)
    spark = await db.get_online_sparkline_24h(sid, 12)
    pub = await mon_db.get_public_server(sid)
    if res["online"]:
        await db.update_server_field(sid, is_online=1, last_players=res["human_players"], last_max_players=res["max_players"], last_map=res["map"])
        st = f"🟢 <b>Онлайн</b> · 🗺 <code>{html.escape(res['map'])}</code>\n👥 Живых: <b>{res['human_players']}/{res['max_players']}</b> (ботов: {res['bots']})"
    else:
        await db.update_server_field(sid, is_online=0)
        st = "🔴 <b>Оффлайн / не отвечает</b>"

    vis = "🌐 В каталоге" if (pub and pub["is_public"] and not pub["is_banned"]) else "🔒 Скрыт из каталога"
    role_badge = " · 🤝 Помощник" if role == "helper" else ""
    maint_ln = f"\n🔧 <b>Техработы (тревоги на паузе) до {format_utc_dt(srv['maint_until'])}</b>" if is_in_maintenance(srv) else ""
    spark_ln = f"\n📈 24 ч: <code>{spark}</code>" if spark else ""
    text = (
        f"🖥 <b>{html.escape(srv['name'])}</b> ({vis}{role_badge})\n🌐 <code>{srv['ip']}:{srv['port']}</code>\n\n{st}{maint_ln}\n\n"
        f"📊 <b>За 24 ч:</b> ср. <b>{st24['avg_players']:.1f}</b> | пик <b>{st24['peak_players']}</b>{spark_ln}"
    )
    if role == "helper":
        kb = kb_rows([
            [btn("🔄 Обновить", f"srv_view:{sid}"), btn("👥 Игроки", f"srv_players:{sid}")],
            [btn("⌨️ Безопасный RCON", f"srv_rcon:{sid}"), btn("📉 Аналитика карт", f"srv_maps:{sid}")],
            [btn("⬅️ К серверам", "menu_servers"), btn("🏠 Меню", "menu_home")],
        ])
    else:
        kb = kb_rows([
            [btn("🔄 Обновить", f"srv_view:{sid}"), btn("👥 Игроки", f"srv_players:{sid}")],
            [btn("⚙️ Управление", f"srv_ctrl:{sid}"), btn("📈 Игроки и рост", f"srv_grow:{sid}")],
            [btn("📉 Аналитика карт", f"srv_maps:{sid}"), btn("📌 Живой виджет", f"srv_widget:{sid}")],
            [btn("🔗 Ссылка и каталог", f"mon_manage:{sid}")],
            [btn("⬅️ К серверам", "menu_servers"), btn("🏠 Меню", "menu_home")],
        ])
    return text, kb


@router.callback_query(F.data.in_({"menu_servers", "srv_list"}))
async def cb_menu_servers(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await render_servers_list(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "srv_add")
async def cb_srv_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    uid = call.from_user.id
    lim = config.PRO_SERVER_LIMIT if await db.is_pro(uid) else config.FREE_SERVER_LIMIT
    if len(await db.get_user_servers(uid)) >= lim:
        await call.answer(f"Лимит ({lim}) достигнут. Можно расширить в «❓ Что где находится → Настройки и PRO».", show_alert=True)
        return
    await state.set_state(BotStates.add_srv_name)
    await update_screen(bot, uid, "➕ <b>Добавление сервера (1/2)</b>\nВведи короткое название (например: <code>Public Dust2</code>):", cancel_kb("menu_servers"), call=call)
    await call.answer()


@router.message(BotStates.add_srv_name)
async def fsm_add_srv_name(message: Message, state: FSMContext, bot: Bot) -> None:
    name = (message.text or "").strip()[:40]
    await try_delete(message)
    if not name:
        await update_screen(bot, message.from_user.id, "Название не может быть пустым:", cancel_kb("menu_servers"))
        return
    await state.update_data(srv_name=name)
    await state.set_state(BotStates.add_srv_addr)
    await update_screen(bot, message.from_user.id, "➕ <b>Шаг 2/2:</b> Отправь адрес <code>IP:PORT</code> (например <code>46.174.50.10:27015</code>):", cancel_kb("menu_servers"))


@router.message(BotStates.add_srv_addr)
async def fsm_add_srv_addr(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    await try_delete(message)
    m = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", raw)
    if not m:
        await update_screen(bot, message.from_user.id, "Нужен формат <code>IP:PORT</code>:", cancel_kb("menu_servers"))
        return
    data = await state.get_data()
    uid = message.from_user.id
    await state.clear()
    await update_screen(bot, uid, "📡 Проверяю сервер и публикую в каталоге...")
    sid = await db.add_server(uid, data["srv_name"], m.group(1), int(m.group(2)))
    await mon_db.set_listing_public(sid, True)
    text, kb = await render_server_card(await db.get_server(sid), role="owner")
    await update_screen(bot, uid, f"✅ <b>Сервер добавлен и сразу опубликован в каталоге!</b>\n\n{text}", kb)


@router.callback_query(F.data.startswith("srv_view:"))
async def cb_srv_view(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    srv, role = await get_srv_role(int(call.data.split(":")[1]), call.from_user.id)
    if not srv or not role:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    await call.answer("Обновляю...")
    text, kb = await render_server_card(srv, role=role)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("srv_ctrl:"))
async def cb_srv_ctrl(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Доступно только владельцу сервера.", show_alert=True)
        return
    r_i, f_i, m_i, c_i = ("✅" if srv.get(k) else "➖" for k in ("rcon_password", "ftp_host", "mysql_host", "admin_chat_id"))
    ap_s = "ВКЛ" if int(srv.get("autopilot_enabled") or 0) else "ВЫКЛ"
    dg_s = "ВКЛ" if int(srv.get("daily_digest") or 0) else "ВЫКЛ"
    h_cnt = len(await db.get_server_helpers(sid))
    text = (
        f"⚙️ <b>Управление — {html.escape(srv['name'])}</b>\n\n"
        f"• <b>🤖 Автопилот:</b> {ap_s} | <b>☀️ Утренняя сводка:</b> {dg_s}\n"
        f"• <b>🤝 Помощников (без паролей):</b> {h_cnt}\n"
        f"• <b>🔐 Доступы:</b> RCON {r_i} | FTP {f_i} | MySQL {m_i} | Чат {c_i}"
    )
    kb = kb_rows([
        [btn("⌨️ Быстрый RCON", f"srv_rcon:{sid}"), btn("🔧 Техработы", f"srv_maint:{sid}")],
        [btn("🤖 Автопилот и сводка", f"srv_auto:{sid}"), btn(f"🤝 Помощники ({h_cnt})", f"srv_helpers:{sid}")],
        [btn("🩺 Логи по FTP", f"srv_ftplog:{sid}"), btn("🛡 Патруль /report", f"srv_patrol:{sid}")],
        [btn("🔐 Пароли и удаление", f"srv_sec:{sid}")],
        [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_grow:"))
async def cb_srv_grow(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Доступно только владельцу сервера.", show_alert=True)
        return
    text = (
        f"📈 <b>Игроки и рост — {html.escape(srv['name'])}</b>\n\n"
        "• <b>🎁 Розыгрыш VIP</b> — игроки голосуют каждый день ради приза.\n"
        "• <b>📊 Трекер раскруток</b> — замер прироста и цены за игрока.\n"
        "• <b>💎 Магазин VIP</b> — продажа привилегий с автовыдачей.\n"
        "• <b>🚀 ТОП / Буст / VIP</b> — поднять сервер в общем каталоге."
    )
    kb = kb_rows([
        [btn("🎁 Розыгрыш VIP за голоса", f"srv_gw:{sid}")],
        [btn("📊 Трекер раскруток", f"srv_boosts:{sid}"), btn("💎 Магазин VIP", f"srv_vip:{sid}")],
        [btn("🚀 Продвинуть (ТОП / Буст / VIP)", f"mon_promo:{sid}")],
        [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_players:"))
async def cb_srv_players(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=True)
    if not res["online"]:
        await call.answer("Сервер не отвечает.", show_alert=True)
        return
    pl = res["player_list"]
    body = "\n".join(f"{i}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({p['duration'] // 60} мин)" for i, p in enumerate(pl[:32], 1)) if pl else "Игроков нет или список скрыт."
    await update_screen(bot, call.from_user.id, f"👥 <b>Игроки — {html.escape(srv['name'])}</b> ({len(pl)}):\n\n{body}", kb_rows([[btn("🔄 Обновить", f"srv_players:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]), call=call)
    await call.answer()


# --- 📉 Аналитика «карт-убийц онлайна» ---

@router.callback_query(F.data.startswith("srv_maps:"))
async def cb_srv_maps(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ma = await db.get_map_analytics(sid, days=7)
    lines = [f"📉 <b>Аналитика карт за 7 дней — {html.escape(srv['name'])}</b>\n"]
    if ma["total_samples"] < 5:
        lines.append("⏳ Данных пока мало — бот собирает историю онлайна каждые 2 минуты. Загляни через пару часов после нескольких смен карт.")
    else:
        if ma["killers"]:
            lines.append("💀 <b>Карты-убийцы (роняют онлайн после смены):</b>")
            for m in ma["killers"]:
                lines.append(f"• <code>{html.escape(m['map'])}</code>: <b>{m['avg_delta']:+.1f} чел.</b> (смен: {m['switches']}, ср. {m['avg_players']:.1f})")
            lines.append("")
        if ma["boosters"]:
            lines.append("🚀 <b>Карты-магниты (поднимают онлайн):</b>")
            for m in ma["boosters"]:
                lines.append(f"• <code>{html.escape(m['map'])}</code>: <b>{m['avg_delta']:+.1f} чел.</b> (смен: {m['switches']}, ср. {m['avg_players']:.1f})")
            lines.append("")
        if ma["all_maps"]:
            lines.append("🏆 <b>Средний и пиковый онлайн по картам:</b>")
            for m in ma["all_maps"]:
                lines.append(f"• <code>{html.escape(m['map'])}</code> — ср. <b>{m['avg_players']:.1f}</b> / пик <b>{m['peak_players']}</b>")
    kb = kb_rows([[btn("🔄 Обновить", f"srv_maps:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb, call=call)
    await call.answer()


# --- 📌 Живой виджет онлайна в ТГ-чат или канал ---

@router.callback_query(F.data.startswith("srv_widget:"))
async def cb_srv_widget(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Доступно только владельцу.", show_alert=True)
        return
    wchat, wmsg = srv.get("widget_chat_id"), srv.get("widget_msg_id")
    code = str(srv["bridge_token"])[:8]
    status = f"✅ <b>Активен</b> в чате <code>{wchat}</code> (сообщение #{wmsg})" if (wchat and wmsg) else "➖ Не установлен"
    text = (
        f"📌 <b>Живой виджет онлайна — {html.escape(srv['name'])}</b>\n\n"
        f"Статус: {status}\n\n"
        "Бот опубликует в твоём ТГ-чате или канале одно сообщение (карта, онлайн, топ игроков, кнопка радара) и будет сам обновлять его каждые 2 минуты.\n\n"
        f"<b>В группе (чате):</b> добавь @{BOT_USERNAME} в группу и напиши там:\n<code>/widget {sid}</code>\n\n"
        f"<b>В канале:</b> добавь @{BOT_USERNAME} в админы канала и опубликуй пост:\n<code>/widget {sid} {code}</code>"
    )
    rows = []
    if wchat and wmsg:
        rows.append([btn("🗑 Отвязать виджет", f"wgt_off:{sid}")])
    rows.append([btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, text, kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("wgt_off:"))
async def cb_wgt_off(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.update_server_field(sid, widget_chat_id=None, widget_msg_id=None)
    await call.answer("Виджет отвязан.", show_alert=True)
    await cb_srv_widget(call, bot)


async def _spawn_widget(bot: Bot, chat_id: int, srv: Dict[str, Any]) -> None:
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=True)
    text, rm = build_widget_view(
        srv,
        res["online"],
        int(res["human_players"]) if res["online"] else 0,
        int(res["max_players"]) if res["online"] else int(srv.get("last_max_players") or 32),
        res["map"] if res["online"] else (srv.get("last_map") or "—"),
        res.get("player_list", []),
        BOT_USERNAME,
    )
    sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=rm)
    await db.update_server_field(int(srv["id"]), widget_chat_id=chat_id, widget_msg_id=sent.message_id)


@router.message(Command("widget"))
async def cmd_widget_group(message: Message, command: CommandObject, bot: Bot) -> None:
    args = (command.args or "").strip().split()
    if not args or not args[0].isdigit():
        await message.answer("Использование: <code>/widget ID_СЕРВЕРА</code>")
        return
    sid = int(args[0])
    srv = await db.get_server(sid)
    if not srv or int(srv["owner_id"]) != message.from_user.id:
        await message.answer("❌ Сервер не найден или ты не его владелец.")
        return
    await try_delete(message)
    await _spawn_widget(bot, message.chat.id, srv)


@router.channel_post(F.text.startswith("/widget"))
async def cmd_widget_channel(message: Message, bot: Bot) -> None:
    parts = (message.text or "").strip().split()
    if len(parts) < 3 or not parts[1].isdigit():
        return
    sid, code = int(parts[1]), parts[2]
    srv = await db.get_server(sid)
    if not srv or str(srv.get("bridge_token", ""))[:8] != code:
        return
    await try_delete(message)
    await _spawn_widget(bot, message.chat.id, srv)


# --- 🤖 Автопилот карт и утренняя сводка ---

async def _render_autopilot(srv: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(srv["id"])
    ap_on = bool(int(srv.get("autopilot_enabled") or 0))
    dg_on = bool(int(srv.get("daily_digest") or 0))
    min_p = int(srv.get("autopilot_min_players") or 5)
    t_map = srv.get("autopilot_map") or "de_dust2"
    rcon_warn = "\n⚠️ <i>Для автопереключения карт нужен RCON (утренняя сводка работает без него).</i>" if not srv.get("rcon_password") else ""
    text = (
        f"🤖 <b>Автопилот и сводка — {html.escape(srv['name'])}</b>\n\n"
        f"• <b>Автопилот карт:</b> {'🟢 ВКЛ' if ap_on else '⚪ ВЫКЛ'}\n"
        f"  Если живых игроков меньше <b>{min_p}</b> → переключить на <code>{html.escape(t_map)}</code> (не чаще раза в 45 мин).\n\n"
        f"• <b>☀️ Утренняя сводка (09:00 МСК):</b> {'🟢 ВКЛ' if dg_on else '⚪ ВЫКЛ'}\n"
        "  Отчёт за 24 ч: пик, средний онлайн, новые голоса, заявки и лучшая/худшая карта."
        f"{rcon_warn}"
    )
    kb = kb_rows([
        [btn(f"🤖 Автопилот: {'ВКЛ' if ap_on else 'ВЫКЛ'}", f"auto_tog:{sid}")],
        [btn(f"{'• ' if min_p == v else ''}Меньше {v} чел.", f"auto_min:{sid}:{v}") for v in (3, 5, 8)],
        [btn(f"🗺 Целевая карта: {t_map}", f"auto_maps:{sid}")],
        [btn(f"☀️ Утренняя сводка: {'ВКЛ' if dg_on else 'ВЫКЛ'}", f"auto_dig:{sid}")],
        [btn("⬅️ Управление", f"srv_ctrl:{sid}")],
    ])
    return text, kb


@router.callback_query(F.data.startswith("srv_auto:"))
async def cb_srv_auto(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    text, kb = await _render_autopilot(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("auto_tog:"))
async def cb_auto_tog(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not srv.get("rcon_password") and not int(srv.get("autopilot_enabled") or 0):
        await call.answer("Сначала задай RCON в «🔐 Пароли и удаление».", show_alert=True)
        return
    nv = 0 if int(srv.get("autopilot_enabled") or 0) else 1
    await db.update_server_field(sid, autopilot_enabled=nv)
    await call.answer("Автопилот включён!" if nv else "Автопилот выключен.")
    text, kb = await _render_autopilot(await db.get_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("auto_min:"))
async def cb_auto_min(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, val_s = call.data.split(":")
    sid = int(sid_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.update_server_field(sid, autopilot_min_players=int(val_s))
    await call.answer(f"Порог: меньше {val_s} игроков.")
    text, kb = await _render_autopilot(await db.get_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("auto_maps:"))
async def cb_auto_maps(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = [[btn(config.RCON_QUICK_MAPS[j], f"auto_setm:{sid}:{j}") for j in range(i, min(i + 2, len(config.RCON_QUICK_MAPS)))] for i in range(0, len(config.RCON_QUICK_MAPS), 2)]
    rows.append([btn("⌨️ Ввести свою карту", f"auto_map_custom:{sid}")])
    rows.append([btn("⬅️ Назад", f"srv_auto:{sid}")])
    await update_screen(bot, call.from_user.id, "🗺 Выбери карту, на которую автопилот будет возвращать пустой сервер:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("auto_map_custom:"))
async def cb_auto_map_custom(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.autopilot_custom_map)
    await state.update_data(sid=sid)
    await update_screen(
        bot, call.from_user.id,
        "🗺 Введи точное название карты без <code>.bsp</code> (например: <code>de_dust2_2x2</code> или <code>cs_mansion</code>):",
        cancel_kb(f"srv_auto:{sid}"), call=call,
    )
    await call.answer()


@router.message(BotStates.autopilot_custom_map)
async def fsm_auto_map_custom(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = int((await state.get_data())["sid"])
    raw = (message.text or "").strip().lower()
    await try_delete(message)
    if raw.endswith(".bsp"):
        raw = raw[:-4]
    clean_map = re.sub(r"[^a-z0-9_\-]", "", raw)[:32]
    if not clean_map:
        await update_screen(bot, message.from_user.id, "Название карты должно содержать только латиницу, цифры, <code>_</code> или <code>-</code>:", cancel_kb(f"srv_auto:{sid}"))
        return
    await state.clear()
    srv, role = await get_srv_role(sid, message.from_user.id)
    if not srv or role != "owner":
        return
    await db.update_server_field(sid, autopilot_map=clean_map)
    text, kb = await _render_autopilot(await db.get_server(sid))
    await update_screen(bot, message.from_user.id, f"✅ Целевая карта автопилота: <code>{html.escape(clean_map)}</code>\n\n{text}", kb)


@router.callback_query(F.data.startswith("auto_setm:"))
async def cb_auto_setm(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, idx_s = call.data.split(":")
    sid, idx = int(sid_s), int(idx_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner" or not (0 <= idx < len(config.RCON_QUICK_MAPS)):
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.update_server_field(sid, autopilot_map=config.RCON_QUICK_MAPS[idx])
    await call.answer("Карта автопилота обновлена!")
    text, kb = await _render_autopilot(await db.get_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("auto_dig:"))
async def cb_auto_dig(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    nv = 0 if int(srv.get("daily_digest") or 0) else 1
    await db.update_server_field(sid, daily_digest=nv)
    await call.answer("Утренняя сводка включена!" if nv else "Утренняя сводка выключена.")
    text, kb = await _render_autopilot(await db.get_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)


# --- 🤝 Доступ для помощников (зам. главного без паролей) ---

async def _render_helpers(srv: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(srv["id"])
    helpers = await db.get_server_helpers(sid)
    lines = [
        f"🤝 <b>Помощники — {html.escape(srv['name'])}</b>\n\n"
        "Помощник видит сервер в «🖥 Мои серверы», может менять карты, делать рестарт, писать в чат, банить по <code>/report</code> и отвечать на заявки игроков.\n"
        "🔒 <i>Пароли RCON/FTP, произвольный RCON и удаление сервера для него скрыты.</i>\n"
    ]
    rows = []
    if not helpers:
        lines.append("Помощников пока нет.")
    else:
        for h in helpers:
            uname = f" (@{h['username']})" if h.get("username") else ""
            nm = h.get("full_name") or f"ID {h['helper_id']}"
            lines.append(f"• <b>{html.escape(nm)}</b>{html.escape(uname)} — <code>{h['helper_id']}</code>")
            rows.append([btn(f"🗑 Убрать {nm[:20]}", f"hlp_del:{sid}:{h['helper_id']}")])
    rows.append([btn("➕ Добавить помощника", f"hlp_add:{sid}")])
    rows.append([btn("⬅️ Управление", f"srv_ctrl:{sid}")])
    return "\n".join(lines), kb_rows(rows)


@router.callback_query(F.data.startswith("srv_helpers:"))
async def cb_srv_helpers(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    text, kb = await _render_helpers(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("hlp_add:"))
async def cb_hlp_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.add_helper)
    await state.update_data(sid=sid)
    await update_screen(
        bot, call.from_user.id,
        "🤝 <b>Добавление помощника</b>\n\nОтправь его числовой <b>Telegram ID</b> (он может посмотреть свой ID в «❓ Что где находится → Уведомления и PRO») или просто <b>перешли сюда его сообщение</b>:",
        cancel_kb(f"srv_helpers:{sid}"), call=call,
    )
    await call.answer()


@router.message(BotStates.add_helper)
async def fsm_add_helper(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = int((await state.get_data())["sid"])
    hid = 0
    if message.forward_from:
        hid = int(message.forward_from.id)
    elif (message.text or "").strip().isdigit():
        hid = int(message.text.strip())
    await try_delete(message)
    if not hid or hid == message.from_user.id:
        await update_screen(bot, message.from_user.id, "Нужен числовой Telegram ID другого пользователя (или пересланное от него сообщение):", cancel_kb(f"srv_helpers:{sid}"))
        return
    await state.clear()
    srv = await db.get_server(sid)
    if not srv or int(srv["owner_id"]) != message.from_user.id:
        return
    await db.add_server_helper(sid, hid, message.from_user.id)
    await safe_send_message(
        bot, hid,
        f"🤝 Тебя добавили помощником на сервер <b>«{html.escape(srv['name'])}»</b>!\n"
        "Открой «🖥 Мои серверы» в /menu — тебе доступны безопасный RCON, аналитика карт и ответы на заявки игроков.",
        kb_rows([[btn("🖥 Открыть сервер", f"srv_view:{sid}")]]),
    )
    text, kb = await _render_helpers(srv)
    await update_screen(bot, message.from_user.id, f"✅ Помощник <code>{hid}</code> добавлен!\n\n{text}", kb)


@router.callback_query(F.data.startswith("hlp_del:"))
async def cb_hlp_del(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, hid_s = call.data.split(":")
    sid, hid = int(sid_s), int(hid_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.remove_server_helper(sid, hid)
    await call.answer("Помощник удалён.", show_alert=True)
    text, kb = await _render_helpers(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


# --- Режим «Техработы» ---

@router.callback_query(F.data.startswith("srv_maint:"))
async def cb_srv_maint(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    cur = f"🔧 Активен до <b>{format_utc_dt(srv['maint_until'])}</b>." if is_in_maintenance(srv) else "Выключен — тревоги приходят штатно."
    text = f"🔧 <b>Техработы — {html.escape(srv['name'])}</b>\n\nСтавит тревоги о падении, обвале и автопилот на паузу.\nСтатус: {cur}"
    rows = [[btn("⏸ Пауза 1 ч", f"maint_set:{sid}:1"), btn("⏸ Пауза 3 ч", f"maint_set:{sid}:3")]]
    if is_in_maintenance(srv):
        rows.append([btn("✅ Снять паузу", f"maint_set:{sid}:0")])
    rows.append([btn("⬅️ Управление", f"srv_ctrl:{sid}")])
    await update_screen(bot, call.from_user.id, text, kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("maint_set:"))
async def cb_maint_set(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, hrs_s = call.data.split(":")
    sid, hrs = int(sid_s), int(hrs_s)
    await db.set_server_maintenance(sid, call.from_user.id, hrs)
    await call.answer(f"Техработы на {hrs} ч включены!" if hrs > 0 else "Режим техработ снят!", show_alert=True)
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv, role="owner")
        await update_screen(bot, call.from_user.id, text, kb, call=call)


# --- Быстрый RCON (безопасные кнопки для помощника, полные для владельца) ---

@router.callback_query(F.data.startswith("srv_rcon:"))
async def cb_srv_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        if role == "owner":
            kb = kb_rows([[btn("🔑 Задать RCON-пароль", f"set_rcon:{sid}")], [btn("⬅️ Управление", f"srv_ctrl:{sid}")]])
            msg = f"⌨️ <b>Быстрый RCON — {html.escape(srv['name'])}</b>\n\nСначала задай RCON-пароль."
        else:
            kb = kb_rows([[btn("⬅️ К серверу", f"srv_view:{sid}")]])
            msg = f"⌨️ <b>RCON — {html.escape(srv['name'])}</b>\n\nВладелец ещё не подключил RCON-пароль."
        await update_screen(bot, call.from_user.id, msg, kb, call=call)
        await call.answer()
        return

    rows = [
        [btn("🔄 Рестарт раунда", f"rcon_q:{sid}:rr"), btn("🗺 Сменить карту", f"rcon_maps:{sid}")],
        [btn("💬 В чат (amx_say)", f"rcon_say:{sid}"), btn("🧩 Плагины", f"rcon_q:{sid}:plg")],
    ]
    if role == "owner":
        rows.append([btn("📋 Статус", f"rcon_q:{sid}:st"), btn("⌨️ Своя команда", f"rcon_custom:{sid}")])
        rows.append([btn("⬅️ Управление", f"srv_ctrl:{sid}")])
    else:
        rows.append([btn("📋 Статус", f"rcon_q:{sid}:st")])
        rows.append([btn("⬅️ К серверу", f"srv_view:{sid}")])
    await update_screen(bot, call.from_user.id, f"⌨️ <b>Быстрый RCON — {html.escape(srv['name'])}</b>\nВыбери действие:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("rcon_maps:"))
async def cb_rcon_maps(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = [[btn(config.RCON_QUICK_MAPS[j], f"rcon_map:{sid}:{j}") for j in range(i, min(i + 2, len(config.RCON_QUICK_MAPS)))] for i in range(0, len(config.RCON_QUICK_MAPS), 2)]
    rows.append([btn("⬅️ Назад в RCON", f"srv_rcon:{sid}")])
    await update_screen(bot, call.from_user.id, "🗺 <b>Выбери карту для смены:</b>", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("rcon_map:"))
async def cb_rcon_map_go(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, idx_s = call.data.split(":")
    sid, idx = int(sid_s), int(idx_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role or not (0 <= idx < len(config.RCON_QUICK_MAPS)):
        await call.answer("Нет доступа.", show_alert=True)
        return
    mp = config.RCON_QUICK_MAPS[idx]
    await call.answer(f"Меняю на {mp}...")
    ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f"changelevel {mp}")
    await update_screen(bot, call.from_user.id, f"{'✅ Смена карты' if ok else '❌ Ошибка'} (<code>{mp}</code>):\n<pre>{html.escape(out[:1200])}</pre>", kb_rows([[btn("⌨️ В RCON", f"srv_rcon:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]), call=call)


@router.callback_query(F.data.startswith("rcon_q:"))
async def cb_rcon_quick(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, act = call.data.split(":")
    sid = int(sid_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    cmd = {"rr": "sv_restart 1", "plg": "amxx plugins", "st": "status"}.get(act)
    if not cmd:
        return
    await call.answer("Выполняю...")
    ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    await update_screen(bot, call.from_user.id, f"{'✅' if ok else '❌'} <code>{cmd}</code>:\n<pre>{html.escape(out[:3200])}</pre>", kb_rows([[btn("⌨️ В RCON", f"srv_rcon:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]), call=call)


@router.callback_query(F.data.startswith("rcon_say:"))
async def cb_rcon_say(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.rcon_say)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "💬 Введи сообщение для игрового чата (<code>amx_say</code>):", cancel_kb(f"srv_rcon:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.rcon_say)
async def fsm_rcon_say(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    txt = (message.text or "").strip().replace('"', "'")[:160]
    await try_delete(message)
    await state.clear()
    srv, role = await get_srv_role(sid, message.from_user.id)
    if not srv or not role or not txt:
        return
    ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f'amx_say "{txt}"')
    await update_screen(bot, message.from_user.id, f"{'✅ Отправлено в чат!' if ok else '❌ Ошибка:'}\n<pre>{html.escape(out[:800])}</pre>", kb_rows([[btn("⌨️ В RCON", f"srv_rcon:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]))


@router.callback_query(F.data.startswith("rcon_custom:"))
async def cb_rcon_custom(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Произвольный RCON доступен только владельцу.", show_alert=True)
        return
    await state.set_state(BotStates.send_rcon_cmd)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "⌨️ Введи любую консольную команду RCON:", cancel_kb(f"srv_rcon:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.send_rcon_cmd)
async def fsm_send_rcon_cmd(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    cmd = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    srv, role = await get_srv_role(sid, message.from_user.id)
    if not srv or role != "owner":
        return
    ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    await update_screen(bot, message.from_user.id, f"{'✅ Ответ:' if ok else '❌ Ошибка:'}\n<pre>{html.escape(out[:3200])}</pre>", kb_rows([[btn("⌨️ Ещё команда", f"srv_rcon:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]))


# --- Доступы и удаление (только владелец) ---

@router.callback_query(F.data.startswith("srv_sec:"))
async def cb_srv_sec(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    kb = kb_rows([
        [btn("🔑 Задать RCON-пароль", f"set_rcon:{sid}")],
        [btn("📁 Подключить FTP (можно Read-Only)", f"set_ftp:{sid}")],
        [btn("🗄 Подключить MySQL (для VIP)", f"set_mysql:{sid}")],
        [btn("🧹 Стереть пароли", f"wipe_sec_ask:{sid}"), btn("🗑 Удалить сервер", f"del_srv_ask:{sid}")],
        [btn("⬅️ Управление", f"srv_ctrl:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, f"🔐 <b>Пароли и удаление — {html.escape(srv['name'])}</b>\nПароли шифруются (Fernet AES) и удаляются в 1 клик.", kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec_ask:"))
async def cb_wipe_sec_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await update_screen(bot, call.from_user.id, "🧹 Точно стереть RCON, FTP и MySQL для этого сервера?", kb_rows([[btn("✅ Да, стереть", f"wipe_sec:{sid}"), btn("⬅️ Отмена", f"srv_sec:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec:"))
async def cb_wipe_sec(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await db.clear_server_secrets(sid, call.from_user.id)
    await call.answer("Пароли стёрты!", show_alert=True)
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv, role="owner")
        await update_screen(bot, call.from_user.id, f"🧹 Доступы очищены.\n\n{text}", kb, call=call)


@router.callback_query(F.data.startswith("del_srv_ask:"))
async def cb_del_srv_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await update_screen(bot, call.from_user.id, "🗑 Удалить сервер из бота вместе с историей?", kb_rows([[btn("🗑 Да, удалить", f"del_srv:{sid}"), btn("⬅️ Отмена", f"srv_sec:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("del_srv:"))
async def cb_del_srv(call: CallbackQuery, bot: Bot) -> None:
    await db.delete_server(int(call.data.split(":")[1]), call.from_user.id)
    await call.answer("Удалено.", show_alert=True)
    text, kb = await render_servers_list(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("set_rcon:"))
async def cb_set_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_rcon)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🔑 Отправь <b>RCON-пароль</b> (сообщение сразу удалится):", cancel_kb(f"srv_sec:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.set_rcon)
async def fsm_set_rcon(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    raw = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    await db.update_server_field(sid, rcon_password=vault.encrypt(raw))
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv, role="owner")
        await update_screen(bot, message.from_user.id, f"✅ RCON сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_ftp:"))
async def cb_set_ftp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_ftp)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "📁 Отправь FTP строкой:\n<code>HOST PORT USER PASSWORD /cstrike</code>", cancel_kb(f"srv_sec:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.set_ftp)
async def fsm_set_ftp(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    p = (message.text or "").strip().split()
    await try_delete(message)
    if len(p) < 4:
        await update_screen(bot, message.from_user.id, "Нужно: <code>HOST PORT USER PASSWORD [/cstrike]</code>", cancel_kb(f"srv_sec:{sid}"))
        return
    await state.clear()
    await db.update_server_field(sid, ftp_host=p[0], ftp_port=int(p[1]) if p[1].isdigit() else 21, ftp_user=p[2], ftp_pass=vault.encrypt(p[3]), ftp_root=p[4] if len(p) >= 5 else "/cstrike")
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv, role="owner")
        await update_screen(bot, message.from_user.id, f"✅ FTP сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_mysql:"))
async def cb_set_mysql(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_mysql)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🗄 Отправь MySQL строкой:\n<code>HOST PORT USER PASSWORD DB_NAME</code>", cancel_kb(f"srv_sec:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.set_mysql)
async def fsm_set_mysql(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    p = (message.text or "").strip().split()
    await try_delete(message)
    if len(p) < 5:
        await update_screen(bot, message.from_user.id, "Нужно 5 параметров: <code>HOST PORT USER PASSWORD DB_NAME</code>", cancel_kb(f"srv_sec:{sid}"))
        return
    await state.clear()
    await db.update_server_field(sid, mysql_host=p[0], mysql_port=int(p[1]) if p[1].isdigit() else 3306, mysql_user=p[2], mysql_pass=vault.encrypt(p[3]), mysql_db=p[4])
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv, role="owner")
        await update_screen(bot, message.from_user.id, f"✅ MySQL сохранён.\n\n{text}", kb)
# ==============================================================================
# 3. УТИЛИТЫ (БЕЗ ДОБАВЛЕНИЯ СЕРВЕРА): КРАШИ, FASTDL, ЧЕКЕР IP, USERS.INI
# ==============================================================================

@router.callback_query(F.data == "menu_tools")
async def cb_menu_tools(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text = (
        "🛠 <b>Утилиты (работают сразу и бесплатно)</b>\n\n"
        "• <b>🩺 Починить краш / .sma</b> — ИИ находит виновный плагин по логу или коду.\n"
        "• <b>⚡ Сжать для FastDL</b> — перекодировка <code>.wav</code>, проверка <code>.mdl</code> и сжатие в <code>.bz2</code>.\n"
        "• <b>🔍 Проверить любой IP</b> — карта, живой онлайн и игроки без добавления.\n"
        "• <b>🧾 Собрать users.ini</b> — готовая строка прав и инструкция игроку."
    )
    kb = kb_rows([
        [btn("🩺 Починить краш / .sma", "menu_crash")],
        [btn("⚡ Сжать для FastDL", "menu_fastdl")],
        [btn("🔍 Проверить любой IP", "tool_chk"), btn("🧾 Собрать users.ini", "tool_uini")],
        [btn("🏠 Главное меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "menu_crash")
async def cb_menu_crash(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_crash_log)
    text = (
        "🩺 <b>Починить краш или ошибку сервера</b>\n\n"
        "Пришли файл <code>error_*.log</code>, исходник плагина <code>.sma</code> или вставь текст ошибки — "
        "ИИ найдёт виновный плагин и подскажет, как исправить."
    )
    await update_screen(bot, call.from_user.id, text, cancel_kb("menu_tools"), call=call)
    await call.answer()


@router.message(BotStates.wait_crash_log)
async def fsm_crash_log(message: Message, state: FSMContext, bot: Bot) -> None:
    uid = message.from_user.id
    if message.document:
        if message.document.file_size and message.document.file_size > 5 * 1048576:
            await update_screen(bot, uid, "Файл больше 5 МБ.", cancel_kb("menu_tools"))
            return
        fobj = await bot.get_file(message.document.file_id)
        log_text = (await bot.download_file(fobj.file_path)).read().decode("utf-8", errors="replace")
    elif message.text:
        log_text = message.text
        await try_delete(message)
    else:
        await update_screen(bot, uid, "Пришли файл (.log / .txt / .sma) или текст ошибки.", cancel_kb("menu_tools"))
        return

    await update_screen(bot, uid, "🔎 ИИ анализирует ошибку...")
    res = await analyze_crash_log(log_text, use_ai=True, show_ai_error=is_bot_admin(uid))
    await db.log_usage(uid, "log_check")
    await state.clear()
    badge = "🤖 ИИ-разбор" if res["used_ai"] else "📘 База AMXX"
    await update_screen(
        bot, uid,
        f"🩺 <b>Результат ({badge})</b>\n\n🧩 Плагин: <code>{html.escape(res['plugin_name'] or 'не определён')}</code>\n"
        f"📌 Причина: {html.escape(res['summary'])}\n\n🛠 <b>Решение:</b>\n{format_ai_html(res['advice'][:3000])}",
        kb_rows([[btn("🩺 Проверить ещё", "menu_crash"), btn("⬅️ Утилиты", "menu_tools")]]),
    )


@router.callback_query(F.data.startswith("srv_ftplog:"))
async def cb_srv_ftplog(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not srv.get("ftp_host"):
        await call.answer("Настрой FTP в «🔐 Пароли и удаление» или скинь лог в «🛠 Утилиты → Починить краш».", show_alert=True)
        return
    await call.answer("Читаю лог по FTP...")
    ok, fname, content = await fetch_latest_error_log_ftp(srv)
    bkb = kb_rows([[btn("⬅️ Управление", f"srv_ctrl:{sid}")]])
    if not ok:
        await update_screen(bot, call.from_user.id, f"❌ {html.escape(content)}", bkb, call=call)
        return
    if not content.strip():
        await update_screen(bot, call.from_user.id, f"✅ На <b>{html.escape(srv['name'])}</b> ошибок <code>error_*.log</code> нет.", bkb, call=call)
        return
    res = await analyze_crash_log(content, use_ai=True, show_ai_error=is_bot_admin(call.from_user.id))
    rows = []
    if res["plugin_name"]:
        sp = res["plugin_name"][:40].replace(":", "")
        rows.append([btn(f"🛑 Отключить {sp} и restart", f"displg:{sid}:{sp}")])
    rows.append([btn("⬅️ Управление", f"srv_ctrl:{sid}")])
    await update_screen(bot, call.from_user.id, f"🩺 <b>{html.escape(fname)}</b>\n🧩 <code>{html.escape(res['plugin_name'] or '—')}</code>\n📌 {html.escape(res['summary'])}\n\n🛠 {format_ai_html(res['advice'][:3000])}", kb_rows(rows), call=call)


@router.callback_query(F.data.startswith("displg:"))
async def cb_displg(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, plg = call.data.split(":", 2)
    sid = int(sid_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await call.answer("Отключаю...")
    ok, msg = await disable_plugin_ftp(srv, plg)
    extra = ""
    if ok and srv.get("rcon_password"):
        r_ok, _ = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "restart")
        extra = "\n🔄 Отправлен restart по RCON." if r_ok else "\n⚠️ RCON не ответил."
    await update_screen(bot, call.from_user.id, f"{'✅' if ok else '❌'} {html.escape(msg)}{extra}", kb_rows([[btn("⬅️ Управление", f"srv_ctrl:{sid}")]]), call=call)


@router.callback_query(F.data == "menu_fastdl")
async def cb_menu_fastdl(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_fastdl_file)
    max_mb = config.PRO_MAX_FILE_MB if await db.is_pro(call.from_user.id) else config.FREE_MAX_FILE_MB
    text = (
        "⚡ <b>Сжать файлы для FastDL</b>\n\n"
        "Пришли <code>.mdl</code>, <code>.wav</code>, <code>.mp3</code>, <code>.bsp</code>, <code>.spr</code>, <code>.wad</code> "
        f"или <code>.zip</code> архив (до <b>{max_mb} МБ</b>).\nЯ перекодирую звук, проверю вес моделей и сожму всё в <code>.bz2</code>."
    )
    await update_screen(bot, call.from_user.id, text, cancel_kb("menu_tools"), call=call)
    await call.answer()


@router.message(BotStates.wait_fastdl_file)
async def fsm_fastdl(message: Message, state: FSMContext, bot: Bot) -> None:
    uid = message.from_user.id
    if not message.document:
        await update_screen(bot, uid, "Пришли файл как документ.", cancel_kb("menu_tools"))
        return
    doc = message.document
    max_mb = config.PRO_MAX_FILE_MB if await db.is_pro(uid) else config.FREE_MAX_FILE_MB
    if doc.file_size and doc.file_size > max_mb * 1048576:
        await update_screen(bot, uid, f"Файл больше {max_mb} МБ.", cancel_kb("menu_tools"))
        return
    await update_screen(bot, uid, "⚙️ Сжимаю для FastDL...")
    try:
        fobj = await bot.get_file(doc.file_id)
        res = await optimize_fastdl_file(doc.file_name or "file.bin", (await bot.download_file(fobj.file_path)).read())
        await db.log_usage(uid, "fastdl")
        await state.clear()
        old = last_menu_msg.pop(uid, None)
        if old:
            try:
                await bot.delete_message(uid, old)
            except Exception:
                pass
        await message.answer_document(BufferedInputFile(res["out_bytes"], filename=res["out_filename"]), caption=f"✅ <b>Готово для FastDL!</b>\n\n{html.escape(res['report'])}")
        text, kb = await render_main_menu(uid)
        await update_screen(bot, uid, text, kb)
    except Exception as e:
        await update_screen(bot, uid, f"❌ Ошибка: {html.escape(str(e))}", cancel_kb("menu_tools"))


@router.callback_query(F.data == "tool_chk")
async def cb_tool_chk(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.tool_check_ip)
    await update_screen(bot, call.from_user.id, "🔍 <b>Проверка любого сервера CS 1.6</b>\n\nОтправь <code>IP:PORT</code> — покажу карту, живой онлайн и игроков.", cancel_kb("menu_tools"), call=call)
    await call.answer()


@router.message(BotStates.tool_check_ip)
async def fsm_tool_chk(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    await try_delete(message)
    m = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", raw)
    if not m:
        await update_screen(bot, message.from_user.id, "Нужен формат <code>IP:PORT</code>:", cancel_kb("menu_tools"))
        return
    await state.clear()
    ip, port = m.group(1), int(m.group(2))
    await update_screen(bot, message.from_user.id, f"📡 Опрашиваю <code>{ip}:{port}</code>...")
    res = await query_server_a2s(ip, port, timeout=3.5, with_players=True)
    if not res["online"]:
        await update_screen(bot, message.from_user.id, f"🔴 <code>{ip}:{port}</code> не отвечает по A2S.", kb_rows([[btn("🔍 Проверить другой", "tool_chk"), btn("⬅️ Утилиты", "menu_tools")]]))
        return
    pl = res["player_list"]
    plist = "\n".join(f"• <code>{html.escape(p['name'])}</code> ({p['score']} фр.)" for p in pl[:15])
    extra = f"\n\n<b>Игроки ({len(pl)}):</b>\n{plist}" if pl else ""
    await update_screen(
        bot, message.from_user.id,
        f"🟢 <b>{html.escape(res['name'])}</b>\n🔗 <code>connect {ip}:{port}</code>\n"
        f"🗺 Карта: <code>{html.escape(res['map'])}</code>\n👥 Живых: <b>{res['human_players']}/{res['max_players']}</b> (ботов: {res['bots']}){extra}",
        kb_rows([[btn("🔍 Проверить другой", "tool_chk"), btn("⬅️ Утилиты", "menu_tools")]]),
    )


@router.callback_query(F.data == "tool_uini")
async def cb_tool_uini(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    rows = [[btn(lbl, f"uini_p:{code}")] for code, lbl, _ in config.USERS_INI_PRESETS]
    rows.append([btn("⬅️ Утилиты", "menu_tools")])
    await update_screen(bot, call.from_user.id, "🧾 <b>Конструктор строки users.ini</b>\n\nВыбери набор прав:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("uini_p:"))
async def cb_uini_p(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    code = call.data.split(":", 1)[1]
    preset = next((p for p in config.USERS_INI_PRESETS if p[0] == code), None)
    if not preset:
        return
    await state.set_state(BotStates.tool_uini_auth)
    await state.update_data(uini_flags=preset[2], uini_lbl=preset[1])
    await update_screen(bot, call.from_user.id, f"🧾 Выбрано: <b>{preset[1]}</b>\n\nОтправь <b>SteamID</b> или <b>Ник</b> игрока:", cancel_kb("tool_uini"), call=call)
    await call.answer()


@router.message(BotStates.tool_uini_auth)
async def fsm_uini_auth(message: Message, state: FSMContext, bot: Bot) -> None:
    auth = (message.text or "").strip().replace('"', "")[:36]
    await try_delete(message)
    if not auth:
        return
    d = await state.get_data()
    await state.clear()
    flags = d["uini_flags"]
    if auth.upper().startswith("STEAM_"):
        line = f'"{auth}" "" "{flags}" "ce" ; {d["uini_lbl"]}'
        player_msg = "Привязка по SteamID — пароль не нужен, просто перезайди на сервер."
    else:
        pw = secrets.token_hex(3)
        line = f'"{auth}" "{pw}" "{flags}" "a" ; {d["uini_lbl"]}'
        player_msg = f"Перед заходом введи в консоль CS 1.6:\n<code>setinfo _pw {pw}</code>"
    text = f"✅ <b>Строка для <code>users.ini</code>:</b>\n<pre>{html.escape(line)}</pre>\n📋 <b>Игроку:</b>\n{player_msg}"
    await update_screen(bot, message.from_user.id, text, kb_rows([[btn("🧾 Собрать ещё", "tool_uini"), btn("⬅️ Утилиты", "menu_tools")]]))


# ==============================================================================
# 4. ПАТРУЛЬ (.SMA), РОЗЫГРЫШИ VIP, РАСКРУТКИ И АВТОДОНАТ VIP
# ==============================================================================

def _amxx_cfg(srv: Dict[str, Any]) -> str:
    cid = str(srv["admin_chat_id"]) if srv.get("admin_chat_id") else "-100ID_АДМИН_ЧАТА"
    return (
        f'tg_api_url "{config.PATROL_PROXY_URL}"\n'
        f'tg_admin_chat_id "{cid}"\n'
        f'tg_server_id "{srv["id"]}"\n'
        f'tg_bridge_token "{srv["bridge_token"]}"\n'
        'tg_report_cooldown "60"\n'
        'tg_abuse_limit "3"\n'
        'tg_notify_admin_connect "1"'
    )


@router.callback_query(F.data.startswith("srv_patrol:"))
async def cb_srv_patrol(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    ci = f"<code>{srv['admin_chat_id']}</code> ✅" if srv.get("admin_chat_id") else f"не привязан (напиши в группе <code>/bind_chat {sid}</code>)"
    text = (
        f"🛡 <b>Патруль /report — {html.escape(srv['name'])}</b>\n\n"
        "Игрок пишет в игре <code>/report</code> — в твой админ-чат сразу прилетает жалоба с кнопками Кик/Бан.\n"
        f"💬 Чат админов: {ci}\n\nВставь в <code>amxx.cfg</code>:\n<pre>{html.escape(_amxx_cfg(srv))}</pre>"
    )
    kb = kb_rows([
        [btn("📥 Скачать tg_patrol_bridge.sma", f"dl_sma:{sid}")],
        [btn("⬅️ Управление", f"srv_ctrl:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("dl_sma:"))
async def cb_dl_sma(call: CallbackQuery, bot: Bot) -> None:
    srv, role = await get_srv_role(int(call.data.split(":")[1]), call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    path = next((p for p in (config.PATROL_SMA_PATH, "tg_patrol_bridge.sma") if os.path.exists(p)), None)
    if not path:
        await call.answer("Файл tg_patrol_bridge.sma не найден.", show_alert=True)
        return
    await call.answer("Отправляю...")
    await bot.send_document(
        call.from_user.id,
        FSInputFile(path, filename="tg_patrol_bridge.sma"),
        caption=f"📥 <b>{html.escape(srv['name'])}</b>\n<pre>{html.escape(_amxx_cfg(srv))}</pre>",
    )


@router.message(Command("bind_chat"))
async def cmd_bind_chat(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: <code>/bind_chat ID_СЕРВЕРА</code>")
        return
    sid = int(command.args.strip())
    srv, role = await get_srv_role(sid, message.from_user.id)
    if not srv or role != "owner":
        await message.answer("❌ Сервер не найден.")
        return
    await db.update_server_field(sid, admin_chat_id=message.chat.id)
    srv["admin_chat_id"] = message.chat.id
    await message.answer(f"✅ Чат <code>{message.chat.id}</code> привязан!\n<pre>{html.escape(_amxx_cfg(srv))}</pre>")


@router.callback_query(F.data.startswith("patrol:"))
async def cb_patrol_act(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    if len(parts) < 4:
        return
    act, sid, target = parts[1], int(parts[2]), parts[3]
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or (not role and call.message.chat.id != srv.get("admin_chat_id")):
        await call.answer("Нет прав.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Задай RCON в «⚙️ Управление → Пароли».", show_alert=True)
        return
    cmd = {
        "kick": f'amx_kick "{target}" "Telegram Patrol"',
        "ban1d": f'amx_ban 1440 "{target}" "Telegram Patrol"',
        "banperm": f'amx_ban 0 "{target}" "Telegram Patrol"',
    }.get(act)
    if not cmd:
        return
    ok, resp = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    if ok:
        await call.answer("Выполнено!", show_alert=True)
        await call.message.reply(f"🛡 <b>{html.escape(call.from_user.full_name)}</b> → <code>{act}</code> для <code>{html.escape(target)}</code>.")
    else:
        await call.answer(f"Ошибка RCON: {resp[:140]}", show_alert=True)


# --- Розыгрыш VIP среди голосующих ---

async def _open_gw(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    gw = await db.get_active_giveaway(sid)
    link = f"https://t.me/{BOT_USERNAME}?start=srv_{sid}" if BOT_USERNAME else ""
    if gw:
        text = (
            f"🎁 <b>Активный розыгрыш — {html.escape(srv['name'])}</b>\n\n"
            f"• Приз: <b>{html.escape(gw['prize_title'])}</b>\n"
            f"• Итоги: <b>{format_utc_dt(gw['ends_at'])}</b>\n"
            f"• Голосов: <b>{gw['votes_cnt']}</b> (участников: <b>{gw['people_cnt']}</b>)\n\n"
            + (f"🔗 Ссылка для игроков:\n<code>{link}</code>" if link else "")
        )
        rows = [[btn("❌ Завершить досрочно", f"gw_stop:{sid}:{gw['id']}")]]
    else:
        text = (
            f"🎁 <b>Розыгрыш VIP за голоса — {html.escape(srv['name'])}</b>\n\n"
            "Игроки заходят по твоей ссылке и голосуют каждый день ради приза — в конце бот случайно выберет победителя."
        )
        rows = [[btn("🎉 Запустить розыгрыш", f"gw_new:{sid}")]]
    rows.append([btn("⬅️ Игроки и рост", f"srv_grow:{sid}"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, text, kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_gw:"))
async def cb_srv_gw(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_gw(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("gw_new:"))
async def cb_gw_new(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.gw_prize)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🎁 <b>Шаг 1/2:</b> Что разыгрываем? (например: <code>VIP Gold на 30 дней</code>):", cancel_kb(f"srv_gw:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.gw_prize)
async def fsm_gw_prize(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    prize = (message.text or "").strip()[:70]
    await try_delete(message)
    if not prize:
        return
    await state.update_data(prize=prize)
    kb = kb_rows([
        [btn("3 дня", f"gw_go:{sid}:3"), btn("7 дней", f"gw_go:{sid}:7"), btn("14 дней", f"gw_go:{sid}:14")],
        [btn("❌ Отмена", f"srv_gw:{sid}")],
    ])
    await update_screen(bot, message.from_user.id, f"🎁 Приз: <b>{html.escape(prize)}</b>\n\n<b>Шаг 2/2:</b> На сколько дней запустить розыгрыш?", kb)


@router.callback_query(F.data.startswith("gw_go:"))
async def cb_gw_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, sid_s, days_s = call.data.split(":")
    sid, days = int(sid_s), int(days_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    prize = (await state.get_data()).get("prize") or "VIP на 30 дней"
    await state.clear()
    await mon_db.set_listing_public(sid, True)
    await db.create_giveaway(sid, call.from_user.id, prize, days)
    await call.answer("Розыгрыш запущен!", show_alert=True)
    await _open_gw(call, bot, sid)


@router.callback_query(F.data.startswith("gw_stop:"))
async def cb_gw_stop(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, gid_s = call.data.split(":")
    await db.cancel_giveaway(int(gid_s), call.from_user.id)
    await call.answer("Розыгрыш остановлен.")
    await _open_gw(call, bot, int(sid_s))


# --- Трекер раскруток ---

async def _open_boosts(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    boosts = await db.get_server_boosts(sid, 8)
    lines = [f"📊 <b>Трекер раскруток — {html.escape(srv['name'])}</b>\n<i>Записывай купленные бусты — бот замерит пик онлайна и цену за игрока.</i>\n"]
    if not boosts:
        lines.append("Записей пока нет.")
    else:
        for b in boosts:
            gain = max(0, int(b["peak_players"]) - int(b["players_before"]))
            lines.append(f"• <b>{html.escape(b['service_name'])}</b> ({b['cost_rub']:.0f} ₽) {'🟢' if b['is_active'] else '🏁'} До {b['players_before']} → Пик <b>{b['peak_players']}</b> (+{gain})")
    kb = kb_rows([
        [btn("➕ Записать раскрутку", f"boost_add:{sid}")],
        [btn("⬅️ Игроки и рост", f"srv_grow:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_boosts:"))
async def cb_srv_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_boosts(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("boost_add:"))
async def cb_boost_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.boost_service)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "📊 <b>Раскрутка (1/3)</b>\nГде и что купил? (например <code>Top-MS VIP</code>):", cancel_kb(f"srv_boosts:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.boost_service)
async def fsm_b_srv(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    val = (message.text or "").strip()[:50]
    await try_delete(message)
    if not val:
        return
    await state.update_data(service_name=val)
    await state.set_state(BotStates.boost_cost)
    await update_screen(bot, message.from_user.id, "💵 <b>Шаг 2/3:</b> Стоимость в рублях:", cancel_kb(f"srv_boosts:{sid}"))


@router.message(BotStates.boost_cost)
async def fsm_b_cost(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    await try_delete(message)
    try:
        cost = float((message.text or "").replace(",", ".").strip())
        if cost < 0:
            raise ValueError
    except ValueError:
        await update_screen(bot, message.from_user.id, "Введи число (например <code>500</code>):", cancel_kb(f"srv_boosts:{sid}"))
        return
    await state.update_data(cost_rub=cost)
    await state.set_state(BotStates.boost_hours)
    await update_screen(bot, message.from_user.id, "⏳ <b>Шаг 3/3:</b> Срок в часах (например <code>24</code>):", cancel_kb(f"srv_boosts:{sid}"))


@router.message(BotStates.boost_hours)
async def fsm_b_hrs(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await state.get_data()
    sid = d["sid"]
    await try_delete(message)
    try:
        hrs = int((message.text or "").strip())
        if hrs <= 0:
            raise ValueError
    except ValueError:
        return
    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        return
    a2s_r = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    pb = a2s_r["human_players"] if a2s_r["online"] else int(srv["last_players"] or 0)
    await db.add_boost(sid, message.from_user.id, d["service_name"], d["cost_rub"], hrs, pb)
    await update_screen(bot, message.from_user.id, f"✅ Записано! Старт онлайна: <b>{pb}</b>.", kb_rows([[btn("📊 К раскруткам", f"srv_boosts:{sid}")], [btn("🏠 Меню", "menu_home")]]))


# --- Магазин автодоната VIP ---

async def _open_vip(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    prods = await db.get_server_products(sid)
    lines = [
        f"💎 <b>Магазин VIP — {html.escape(srv['name'])}</b>\n"
        f"🔗 Ссылка для игроков: <code>https://t.me/{BOT_USERNAME}?start=shop_{sid}</code>\n"
        "<i>После оплаты привилегия сама прописывается в users.ini / MySQL.</i>\n"
    ]
    rows = []
    for p in prods:
        lines.append(f"• <b>{html.escape(p['title'])}</b> ({p['flags']}, {p['days']} дн.) — <b>{p['price_stars']} ⭐</b>")
        rows.append([btn(f"🗑 Удалить «{p['title']}»", f"vip_del:{sid}:{p['id']}")])
    if not prods:
        lines.append("Тарифов пока нет.")
    rows += [[btn("➕ Добавить привилегию", f"vip_add:{sid}")], [btn("⬅️ Игроки и рост", f"srv_grow:{sid}"), btn("🏠 Меню", "menu_home")]]
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_vip:"))
async def cb_srv_vip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_vip(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("vip_del:"))
async def cb_vip_del(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, pid_s = call.data.split(":")
    sid = int(sid_s)
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.delete_vip_product(int(pid_s), sid)
    await _open_vip(call, bot, sid)


@router.callback_query(F.data.startswith("vip_add:"))
async def cb_vip_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv, role = await get_srv_role(sid, call.from_user.id)
    if not srv or role != "owner":
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.vip_title)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "💎 <b>Привилегия (1/4)</b>\nВведи название (например <code>VIP Gold</code>):", cancel_kb(f"srv_vip:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.vip_title)
async def fsm_v_t(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    t = (message.text or "").strip()[:40]
    await try_delete(message)
    if not t:
        return
    await state.update_data(title=t)
    await state.set_state(BotStates.vip_flags)
    await update_screen(bot, message.from_user.id, "🏳️ <b>Шаг 2/4:</b> AMXX-флаги (например <code>t</code>):", cancel_kb(f"srv_vip:{sid}"))


@router.message(BotStates.vip_flags)
async def fsm_v_f(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    fl = re.sub(r"[^a-zA-Z]", "", (message.text or "").strip())
    await try_delete(message)
    if not fl:
        return
    await state.update_data(flags=fl)
    await state.set_state(BotStates.vip_days)
    await update_screen(bot, message.from_user.id, "📅 <b>Шаг 3/4:</b> Срок в днях (например <code>30</code>):", cancel_kb(f"srv_vip:{sid}"))


@router.message(BotStates.vip_days)
async def fsm_v_d(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    await try_delete(message)
    try:
        d = int((message.text or "").strip())
        if d <= 0:
            raise ValueError
    except ValueError:
        return
    await state.update_data(days=d)
    await state.set_state(BotStates.vip_price_stars)
    await update_screen(bot, message.from_user.id, "⭐ <b>Шаг 4/4:</b> Цена в Telegram Stars:", cancel_kb(f"srv_vip:{sid}"))


@router.message(BotStates.vip_price_stars)
async def fsm_v_s(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await state.get_data()
    sid = d["sid"]
    await try_delete(message)
    try:
        st = int((message.text or "").strip())
        if st <= 0:
            raise ValueError
    except ValueError:
        return
    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        return
    m = "mysql" if srv.get("mysql_host") else "ftp"
    await db.add_vip_product(sid, d["title"], d["flags"], d["days"], st * 2, st, m)
    await update_screen(bot, message.from_user.id, f"✅ Привилегия <b>{html.escape(d['title'])}</b> добавлена ({m.upper()}).", kb_rows([[btn("💎 К магазину", f"srv_vip:{sid}")], [btn("🏠 Меню", "menu_home")]]))


@router.callback_query(F.data.startswith("buyvip:"))
async def cb_buyvip(call: CallbackQuery, state: FSMContext) -> None:
    pid = int(call.data.split(":")[1])
    prod = await db.get_vip_product(pid)
    if not prod or not prod["is_active"]:
        await call.answer("Тариф недоступен.", show_alert=True)
        return
    await state.set_state(BotStates.buy_vip_auth)
    await state.update_data(product_id=pid)
    await call.message.answer(f"💎 <b>{html.escape(prod['title'])}</b> ({prod['price_stars']} ⭐)\nВведи SteamID или Ник:", reply_markup=cancel_kb("menu_home"))
    await call.answer()


@router.message(BotStates.buy_vip_auth)
async def fsm_bv_auth(message: Message, state: FSMContext) -> None:
    auth = (message.text or "").strip().replace('"', "").replace("|", "")[:32]
    if not auth:
        return
    pid = (await state.get_data())["product_id"]
    await state.update_data(player_auth=auth)
    if auth.upper().startswith("STEAM_"):
        await state.clear()
        await _send_vip_inv(message, pid, auth, "")
    else:
        await state.set_state(BotStates.buy_vip_pass)
        await message.answer("🔑 Придумай пароль (<code>setinfo _pw ПАРОЛЬ</code>):", reply_markup=cancel_kb("menu_home"))


@router.message(BotStates.buy_vip_pass)
async def fsm_bv_pw(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip().replace('"', "").replace("|", "")[:16]
    await try_delete(message)
    if not pw:
        return
    d = await state.get_data()
    await state.clear()
    await _send_vip_inv(message, d["product_id"], d["player_auth"], pw)


async def _send_vip_inv(message: Message, pid: int, auth: str, pw: str) -> None:
    prod = await db.get_vip_product(pid)
    if not prod:
        return
    await message.answer_invoice(
        title=f"{prod['title']} ({prod['days']} дн.)",
        description=f"Автовыдача на аккаунт: {auth}",
        payload=f"vip|{pid}|{auth[:32]}|{pw[:16]}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label=prod["title"], amount=int(prod["price_stars"]))],
    )


# ==============================================================================
# 5. ИГРОКАМ (КАТАЛОГ, ИЗБРАННОЕ, РАДАР, ЗАЯВКИ, ССЫЛКА, ПРОДВИЖЕНИЕ, INLINE)
# ==============================================================================

def _mflt(uid: int) -> Dict[str, Any]:
    return _mon_filters.setdefault(uid, {"tab": "all", "mod": "", "search": "", "page": 1})


def _mbadge(s: Dict[str, Any]) -> str:
    if s.get("is_top"):
        return f"🥇 ТОП #{s['top_slot']}"
    if s.get("is_boost"):
        return f"🚀 #{s['boost_pos']} ({s['boost_rounds']}кр)"
    if s.get("is_vip"):
        return "💎 VIP"
    return "🔹"


def _can_promo(s: Dict[str, Any], uid: int) -> bool:
    return not int(s.get("is_banned") or 0) and (bool(s.get("is_public")) or int(s["owner_id"]) == uid)


def _can_view(s: Optional[Dict[str, Any]], uid: int) -> bool:
    return bool(s) and (is_bot_admin(uid) or int(s["owner_id"]) == uid or (bool(s.get("is_public")) and not bool(s.get("is_banned"))))


async def _render_catalog(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    f = _mflt(uid)
    res = await mon_db.get_catalog_page(f["tab"], f["mod"], f["search"], f["page"], config.MON_PAGE_SIZE)
    f["page"] = res["page"]
    st = await mon_db.get_monitoring_stats()
    lines = [
        "🎮 <b>Каталог серверов CS 1.6</b>\n",
        f"Серверов: <b>{st['public_cnt']}</b> | ТОП: <b>{st['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b> | Буст: <b>{st['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b>\n",
    ]
    fp = [f"Раздел: <b>{dict(all='Все', top='ТОП', boost='Буст', vip='VIP').get(f['tab'], 'Все')}</b>"]
    if f["mod"]:
        fp.append(f"Мод: <b>{html.escape(f['mod'])}</b>")
    if f["search"]:
        fp.append(f"Поиск: <code>{html.escape(f['search'])}</code>")
    lines.append(" · ".join(fp) + "\n")

    rows = [[btn(f"• {lbl}" if f["tab"] == k else lbl, f"mon_tab:{k}") for k, lbl in [("all", "Все"), ("top", "ТОП"), ("boost", "Буст"), ("vip", "VIP")]]]
    if not res["items"]:
        lines.append("Серверов по выбранным условиям пока нет.")
    else:
        for s in res["items"]:
            dot = "🟢" if s["is_online"] else "🔴"
            lines.append(f"{_mbadge(s)} {dot} <b>{html.escape(s['name'])}</b>\n   <code>{s['ip']}:{s['port']}</code> · {s['last_players']}/{s['last_max_players']} · {html.escape(s['last_map'] or '—')} · 👍 {s['votes_total']}")
            rows.append([btn(f"{dot} {s['name'][:22]} ({s['last_players']}/{s['last_max_players']})", f"mon_srv:{s['id']}")])

    if res["total_pages"] > 1:
        nav = []
        if res["page"] > 1:
            nav.append(btn("⬅️", f"mon_page:{res['page'] - 1}"))
        nav.append(btn(f"{res['page']}/{res['total_pages']}", "mon_noop"))
        if res["page"] < res["total_pages"]:
            nav.append(btn("➡️", f"mon_page:{res['page'] + 1}"))
        rows.append(nav)

    ctrl = [btn("🎮 Мод", "mon_modmenu"), btn("🔎 Поиск", "mon_search")]
    if f["mod"] or f["search"]:
        ctrl.append(btn("✖ Сброс", "mon_clr"))
    rows.append(ctrl)
    rows.append([btn("🎲 Куда зайти?", "mon_rand"), btn("⭐ Избранное", "mon_favs"), btn("🔔 Радары", "cab_radars")])
    rows.append([btn("ℹ️ Слоты ТОП / Буст", "mon_topinfo"), btn("🏠 Меню", "menu_home")])
    if is_bot_admin(uid):
        rows.append([btn("🛠 Модерация каталога", "mon_adm")])
    return "\n".join(lines), kb_rows(rows)


async def _render_pub_card(s: Dict[str, Any], uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(s["id"])
    tags = []
    if s.get("is_top"):
        tags.append(f"🥇 ТОП #{s['top_slot']} (до {format_utc_dt(s.get('top_until'))})")
    if s.get("is_boost"):
        tags.append(f"🚀 Буст #{s['boost_pos']} (кругов: {s['boost_rounds']})")
    elif s.get("reserve_pos"):
        tags.append(f"🔄 В резерве круга #{s['reserve_pos']} (кругов: {s['boost_rounds']})")
    if s.get("is_vip"):
        tags.append(f"💎 VIP (до {format_utc_dt(s.get('vip_until'))})")
    if s.get("is_banned"):
        tags.append("🚫 Скрыт модератором")

    st24 = await db.get_online_stats_24h(sid)
    spark = await db.get_online_sparkline_24h(sid, 12)
    gw = await db.get_active_giveaway(sid)
    fav = await db.is_favorite(uid, sid)

    gw_block = f"\n🎁 <b>Розыгрыш среди голосующих:</b> {html.escape(gw['prize_title'])} (до {format_utc_dt(gw['ends_at'])})" if gw else ""
    spark_ln = f"\n📈 Активность 24 ч: <code>{spark}</code>" if spark else ""
    text = (
        f"🖥 <b>{html.escape(s['name'])}</b>\n🎮 Мод: <b>{html.escape(s['mod_type'])}</b> | {'🟢 Онлайн' if s['is_online'] else '🔴 Оффлайн'}\n"
        f"🔗 Подключиться: <code>connect {s['ip']}:{s['port']}</code>\n🗺 Карта: <code>{html.escape(s['last_map'] or '—')}</code>\n"
        f"👥 Живых: <b>{s['last_players']}/{s['last_max_players']}</b> · 24ч: ср. <b>{st24['avg_players']:.1f}</b> / пик <b>{st24['peak_players']}</b>{spark_ln}\n"
        f"👍 Голосов: <b>{s['votes_total']}</b>{gw_block}"
        + ("\n" + "\n".join(tags) if tags else "")
        + (f"\n\n📝 {html.escape(s['description'])}" if s.get("description") else "")
    )
    rows = [
        [btn("🔄 Обновить", f"mon_ref:{sid}"), btn("👥 Кто играет?", f"mon_pl:{sid}")],
        [btn("👍 Голосовать", f"mon_vote:{sid}"), btn("💔 Из избр." if fav else "⭐ В избранное", f"mon_fav:{sid}")],
        [btn("🔔 Радар онлайна/карты", f"rad_menu:{sid}"), btn("✉️ Написать админу", f"tkt_new:{sid}")],
        [btn("🎲 Где ещё онлайн?", "mon_rand"), btn("🚀 Продвинуть", f"mon_promo:{sid}")],
    ]
    if int(s["owner_id"]) == uid:
        rows.append([btn("⚙️ Настройки карточки", f"mon_manage:{sid}")])
    if is_bot_admin(uid):
        rows.append([
            btn("🎁 Выдать ТОП / Буст / VIP", f"mon_agift:{sid}"),
            btn("✅ Разблокировать" if s.get("is_banned") else "🚫 Скрыть / Забанить", f"mon_ban:{sid}"),
        ])
    rows.append([btn("⬅️ Весь каталог", "menu_mon"), btn("🏠 Меню", "menu_home")])
    return text, kb_rows(rows)


async def _render_mon_manage(s: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(s["id"])
    vis = "🚫 Заблокирован" if s["is_banned"] else ("🌐 Опубликован в каталоге" if s["is_public"] else "🔒 Скрыт из каталога")
    link = f"https://t.me/{BOT_USERNAME}?start=srv_{sid}" if BOT_USERNAME else f"?start=srv_{sid}"
    text = (
        f"🔗 <b>Ссылка и каталог — {html.escape(s['name'])}</b>\n<code>{s['ip']}:{s['port']}</code>\n\n"
        f"• Статус: <b>{vis}</b>\n• Мод: <b>{html.escape(s['mod_type'])}</b> | 👍 <b>{s['votes_total']}</b>\n"
        f"• Описание: {html.escape(s['description']) if s['description'] else 'не задано'}\n\n"
        f"📣 <b>Личная ссылка для твоих игроков (в чат / MOTD):</b>\n<code>{link}</code>"
    )
    rows = []
    if not s["is_banned"]:
        rows.append([btn("🙈 Скрыть из каталога", f"mon_pub:{sid}:0") if s["is_public"] else btn("🌐 Опубликовать в каталоге", f"mon_pub:{sid}:1")])
        rows.append([btn("🎮 Выбрать мод", f"mon_smod:{sid}"), btn("📝 Описание", f"mon_desc:{sid}")])
        rows.append([btn("👁 Как видят игроки", f"mon_srv:{sid}")])
    rows.append([btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")])
    return text, kb_rows(rows)


async def _render_radar_menu(uid: int, sid: int) -> Optional[Tuple[str, InlineKeyboardMarkup]]:
    s = await mon_db.get_public_server(sid)
    if not _can_view(s, uid):
        return None
    rads = await db.get_user_radars(uid, sid)
    cur = "\n".join(f"• {'Онлайн ≥ ' + r['target_value'] if r['alert_type'] == 'players' else 'Карта «' + r['target_value'] + '»'}" for r in rads) if rads else "пока нет"
    text = (
        f"🔔 <b>Радар — {html.escape(s['name'])}</b>\n\n"
        "Выбери условие — бот пришлёт уведомление с <code>connect</code>, как только оно сработает.\n\n"
        f"<b>Активные радары здесь:</b>\n{cur}"
    )
    rows = [
        [btn("👥 При 8+ игроках", f"rad_p:{sid}:8"), btn("👥 При 12+ игроках", f"rad_p:{sid}:12"), btn("👥 При 16+", f"rad_p:{sid}:16")],
        [btn("🗺 При de_dust2", f"rad_m:{sid}:0"), btn("🗺 При de_inferno", f"rad_m:{sid}:1"), btn("🗺 Своя карта", f"rad_mc:{sid}")],
    ]
    for r in rads:
        rows.append([btn(f"🗑 Удалить ({r['target_value']})", f"rad_del:{r['id']}:{sid}")])
    rows.append([btn("⬅️ К серверу", f"mon_srv:{sid}")])
    return text, kb_rows(rows)


@router.callback_query(F.data == "mon_noop")
async def cb_mon_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.callback_query(F.data == "menu_mon")
async def cb_menu_mon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_rand")
async def cb_mon_rand(call: CallbackQuery, bot: Bot) -> None:
    s = await mon_db.get_random_playable_server(_mflt(call.from_user.id)["mod"])
    if not s:
        await call.answer("Подходящих онлайн-серверов сейчас нет.", show_alert=True)
        return
    text, kb = await _render_pub_card(s, call.from_user.id)
    await update_screen(bot, call.from_user.id, f"🎲 <b>Подобрал живой сервер:</b>\n\n{text}", kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_favs")
async def cb_mon_favs(call: CallbackQuery, bot: Bot) -> None:
    favs = await db.get_user_favorites(call.from_user.id)
    lines = ["⭐ <b>Избранные серверы</b>\n"]
    rows = []
    if not favs:
        lines.append("Список пуст. Открой любой сервер и нажми «⭐ В избранное».")
    else:
        for s in favs:
            dot = "🟢" if s["is_online"] else "🔴"
            lines.append(f"{dot} <b>{html.escape(s['name'])}</b> — {s['last_players']}/{s['last_max_players']} · {html.escape(s['last_map'] or '—')}\n   <code>connect {s['ip']}:{s['port']}</code>")
            rows.append([btn(f"{dot} {s['name'][:22]} ({s['last_players']}/{s['last_max_players']})", f"mon_srv:{s['id']}")])
    rows.append([btn("⬅️ В каталог", "menu_mon"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_fav:"))
async def cb_mon_fav_toggle(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    added = await db.toggle_favorite(call.from_user.id, sid)
    await call.answer("Добавлено в избранное ⭐" if added else "Убрано из избранного.")
    s = await mon_db.get_public_server(sid)
    if s:
        text, kb = await _render_pub_card(s, call.from_user.id)
        await update_screen(bot, call.from_user.id, text, kb, call=call)


# --- Радар онлайна и карты ---

@router.callback_query(F.data.startswith("rad_menu:"))
async def cb_rad_menu(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    rendered = await _render_radar_menu(call.from_user.id, sid)
    if not rendered:
        await call.answer("Сервер недоступен.", show_alert=True)
        return
    await update_screen(bot, call.from_user.id, rendered[0], rendered[1], call=call)
    await call.answer()


@router.callback_query(F.data.startswith("rad_p:"))
async def cb_rad_p(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, cnt = call.data.split(":")
    sid = int(sid_s)
    await db.add_radar_alert(call.from_user.id, sid, "players", cnt)
    await call.answer(f"Радар включён! Позову при {cnt}+ игроках.", show_alert=True)
    rendered = await _render_radar_menu(call.from_user.id, sid)
    if rendered:
        await update_screen(bot, call.from_user.id, rendered[0], rendered[1], call=call)


@router.callback_query(F.data.startswith("rad_m:"))
async def cb_rad_m(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, idx_s = call.data.split(":")
    sid, idx = int(sid_s), int(idx_s)
    if not (0 <= idx < len(config.RCON_QUICK_MAPS)):
        await call.answer("Карта не найдена.", show_alert=True)
        return
    mp = config.RCON_QUICK_MAPS[idx]
    await db.add_radar_alert(call.from_user.id, sid, "map", mp)
    await call.answer(f"Радар включён! Позову при {mp}.", show_alert=True)
    rendered = await _render_radar_menu(call.from_user.id, sid)
    if rendered:
        await update_screen(bot, call.from_user.id, rendered[0], rendered[1], call=call)


@router.callback_query(F.data.startswith("rad_mc:"))
async def cb_rad_mc(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    await state.set_state(BotStates.radar_map)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🗺 Введи название нужной карты (например <code>de_mirage</code>):", cancel_kb(f"rad_menu:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.radar_map)
async def fsm_rad_map(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = int((await state.get_data())["sid"])
    mp = (message.text or "").strip().lower()[:32]
    await try_delete(message)
    await state.clear()
    if mp:
        await db.add_radar_alert(message.from_user.id, sid, "map", mp)
    s = await mon_db.get_public_server(sid)
    if s:
        text, kb = await _render_pub_card(s, message.from_user.id)
        await update_screen(bot, message.from_user.id, f"🔔 Радар на карту <code>{html.escape(mp)}</code> включён!\n\n{text}", kb)


@router.callback_query(F.data.startswith("rad_del:"))
async def cb_rad_del(call: CallbackQuery, bot: Bot) -> None:
    _, rid_s, sid_s = call.data.split(":")
    await db.delete_radar_alert(int(rid_s), call.from_user.id)
    await call.answer("Радар удалён.")
    sid = int(sid_s)
    if sid > 0:
        rendered = await _render_radar_menu(call.from_user.id, sid)
        if rendered:
            await update_screen(bot, call.from_user.id, rendered[0], rendered[1], call=call)
    else:
        await cb_cab_radars(call, bot)


# --- Стол заявок (уведомляет владельца и всех помощников) ---

TICKET_TOPICS = {
    "unban": "🔓 Заявка на разбан",
    "rep": "🚨 Жалоба на игрока/админа",
    "adm": "🛡 Заявка в админы",
    "prize": "🎁 Получить приз розыгрыша",
}


@router.callback_query(F.data.startswith("tkt_new:"))
async def cb_tkt_new(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not _can_view(s, call.from_user.id):
        await call.answer("Сервер недоступен.", show_alert=True)
        return
    rows = [[btn(lbl, f"tkt_t:{sid}:{k}")] for k, lbl in TICKET_TOPICS.items()]
    rows.append([btn("⬅️ К серверу", f"mon_srv:{sid}")])
    await update_screen(bot, call.from_user.id, f"✉️ <b>Написать админу — {html.escape(s['name'])}</b>\nВыбери тему:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("tkt_t:"))
async def cb_tkt_t(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, sid_s, key = call.data.split(":")
    sid = int(sid_s)
    topic = TICKET_TOPICS.get(key, "Обращение")
    await state.set_state(BotStates.tkt_text)
    await state.update_data(sid=sid, topic=topic)
    await update_screen(bot, call.from_user.id, f"✉️ <b>{topic}</b>\n\nОпиши ситуацию одним сообщением (укажи свой ник / SteamID):", cancel_kb(f"mon_srv:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.tkt_text)
async def fsm_tkt_text(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await state.get_data()
    sid, topic = int(d["sid"]), d["topic"]
    txt = (message.text or "").strip()[:900]
    await try_delete(message)
    if not txt:
        return
    await state.clear()
    u = message.from_user
    srv = await db.get_server(sid)
    if not srv:
        return
    tid = await db.create_ticket(sid, u.id, u.username or "", u.full_name, topic, txt)
    uname = f"@{u.username}" if u.username else f"ID {u.id}"
    okb = kb_rows([[btn("💬 Ответить игроку", f"tkt_rep:{tid}"), btn("✅ Закрыть", f"tkt_cls:{tid}")]])
    notice = (
        f"✉️ <b>Обращение #{tid} — {html.escape(srv['name'])}</b>\n• Тема: <b>{html.escape(topic)}</b>\n"
        f"• От: <b>{html.escape(u.full_name)}</b> ({html.escape(uname)})\n\n{html.escape(txt)}"
    )
    recipients = {int(srv["owner_id"])} | {int(h["helper_id"]) for h in await db.get_server_helpers(sid)}
    for rid in recipients:
        await safe_send_message(bot, rid, notice, okb)
    await update_screen(bot, u.id, f"✅ <b>Обращение #{tid} отправлено админам сервера!</b> Ответ придёт сюда в бота.", kb_rows([[btn("⬅️ К серверу", f"mon_srv:{sid}")]]))


@router.callback_query(F.data.startswith("tkt_rep:"))
async def cb_tkt_rep(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    tid = int(call.data.split(":", 1)[1])
    t = await db.get_ticket(tid)
    if not t:
        await call.answer("Заявка не найдена.", show_alert=True)
        return
    _, role = await get_srv_role(int(t["server_id"]), call.from_user.id)
    if not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.tkt_reply)
    await state.update_data(tid=tid)
    await call.message.reply(f"💬 Введи ответ по заявке <b>#{tid}</b>:", reply_markup=cancel_kb("menu_home"))
    await call.answer()


@router.message(BotStates.tkt_reply)
async def fsm_tkt_reply(message: Message, state: FSMContext, bot: Bot) -> None:
    tid = int((await state.get_data())["tid"])
    ans = (message.text or "").strip()[:900]
    await try_delete(message)
    await state.clear()
    t = await db.get_ticket(tid)
    if not t or not ans:
        return
    _, role = await get_srv_role(int(t["server_id"]), message.from_user.id)
    if not role:
        return
    await db.close_ticket(tid)
    await safe_send_message(
        bot, int(t["user_id"]),
        f"💬 <b>Ответ от админа «{html.escape(t['server_name'])}»</b> (заявка #{tid}):\n\n{html.escape(ans)}",
        kb_rows([[btn("🌐 Карточка сервера", f"mon_srv:{t['server_id']}")]]),
    )
    await update_screen(bot, message.from_user.id, f"✅ Ответ по заявке <b>#{tid}</b> отправлен игроку.", home_kb())


@router.callback_query(F.data.startswith("tkt_cls:"))
async def cb_tkt_cls(call: CallbackQuery) -> None:
    tid = int(call.data.split(":", 1)[1])
    t = await db.get_ticket(tid)
    if not t:
        await call.answer("Заявка не найдена.", show_alert=True)
        return
    _, role = await get_srv_role(int(t["server_id"]), call.from_user.id)
    if not role:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.close_ticket(tid)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.answer("Обращение закрыто.")


# --- Фильтры, карточка, публикация и продвижение ---

@router.callback_query(F.data.startswith("mon_tab:"))
async def cb_mon_tab(call: CallbackQuery, bot: Bot) -> None:
    tab = call.data.split(":", 1)[1]
    f = _mflt(call.from_user.id)
    f["tab"], f["page"] = (tab if tab in {"all", "top", "boost", "vip"} else "all"), 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_page:"))
async def cb_mon_page(call: CallbackQuery, bot: Bot) -> None:
    raw = call.data.split(":", 1)[1]
    _mflt(call.from_user.id)["page"] = int(raw) if raw.isdigit() else 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_modmenu")
async def cb_mon_modmenu(call: CallbackQuery, bot: Bot) -> None:
    rows = [[btn("Все моды", "mon_mod:all")]]
    rows += [[btn(config.MON_MODS[j], f"mon_mod:{j}") for j in range(i, min(i + 2, len(config.MON_MODS)))] for i in range(0, len(config.MON_MODS), 2)]
    rows.append([btn("⬅️ К каталогу", "menu_mon")])
    await update_screen(bot, call.from_user.id, "🎮 <b>Фильтр по моду:</b>", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_mod:"))
async def cb_mon_mod(call: CallbackQuery, bot: Bot) -> None:
    raw = call.data.split(":", 1)[1]
    f = _mflt(call.from_user.id)
    f["mod"] = "" if raw == "all" else (config.MON_MODS[int(raw)] if raw.isdigit() and int(raw) < len(config.MON_MODS) else "")
    f["page"] = 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_search")
async def cb_mon_search(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.mon_search)
    await update_screen(bot, call.from_user.id, "🔎 Введи название, часть IP или слово из описания:", cancel_kb("menu_mon"), call=call)
    await call.answer()


@router.message(BotStates.mon_search)
async def fsm_mon_search(message: Message, state: FSMContext, bot: Bot) -> None:
    await try_delete(message)
    await state.clear()
    f = _mflt(message.from_user.id)
    f["search"], f["page"] = (message.text or "").strip()[:40], 1
    text, kb = await _render_catalog(message.from_user.id)
    await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "mon_clr")
async def cb_mon_clr(call: CallbackQuery, bot: Bot) -> None:
    f = _mflt(call.from_user.id)
    f["mod"], f["search"], f["page"] = "", "", 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Фильтры сброшены.")


@router.callback_query(F.data.startswith("mon_srv:"))
async def cb_mon_srv(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    s = await mon_db.get_public_server(int(call.data.split(":", 1)[1]))
    if not _can_view(s, call.from_user.id):
        await call.answer("Сервер скрыт или не найден.", show_alert=True)
        return
    text, kb = await _render_pub_card(s, call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_ref:"))
async def cb_mon_ref(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not _can_view(s, call.from_user.id):
        await call.answer("Недоступно.", show_alert=True)
        return
    now_t = time.monotonic()
    if now_t - _mon_ref_cd.get(sid, 0.0) < 10.0:
        await call.answer("Подожди несколько секунд.", show_alert=True)
        return
    _mon_ref_cd[sid] = now_t
    res = await query_server_a2s(s["ip"], s["port"], timeout=3.0)
    if res["online"]:
        await db.update_server_field(sid, is_online=1, last_players=res["human_players"], last_max_players=res["max_players"], last_map=res["map"])
    else:
        await db.update_server_field(sid, is_online=0)
    text, kb = await _render_pub_card(await mon_db.get_public_server(sid), call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Обновлено!")


@router.callback_query(F.data.startswith("mon_pl:"))
async def cb_mon_pl(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not _can_view(s, call.from_user.id):
        await call.answer("Недоступно.", show_alert=True)
        return
    res = await query_server_a2s(s["ip"], s["port"], timeout=3.0, with_players=True)
    if not res["online"]:
        await call.answer("Сервер не отвечает.", show_alert=True)
        return
    pl = res["player_list"]
    body = "\n".join(f"{i}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({p['duration'] // 60} мин)" for i, p in enumerate(pl[:32], 1)) if pl else "Игроков нет или список скрыт."
    await update_screen(bot, call.from_user.id, f"👥 <b>{html.escape(s['name'])}</b> ({len(pl)}):\n\n{body}", kb_rows([[btn("⬅️ К карточке", f"mon_srv:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_vote:"))
async def cb_mon_vote(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    ok, msg, _ = await mon_db.cast_vote(sid, call.from_user.id)
    await call.answer(msg, show_alert=True)
    if ok:
        s = await mon_db.get_public_server(sid)
        if s:
            text, kb = await _render_pub_card(s, call.from_user.id)
            await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("mon_manage:"))
async def cb_mon_manage(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    s = await mon_db.get_public_server(int(call.data.split(":", 1)[1]))
    if not s or int(s["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    text, kb = await _render_mon_manage(s)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_pub:"))
async def cb_mon_pub(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, val = call.data.split(":")
    sid = int(sid_s)
    s = await mon_db.get_public_server(sid)
    if not s or int(s["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ok, msg = await mon_db.set_listing_public(sid, val == "1")
    await call.answer(msg, show_alert=not ok)
    text, kb = await _render_mon_manage(await mon_db.get_public_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("mon_smod:"))
async def cb_mon_smod(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    rows = [[btn(config.MON_MODS[j], f"mon_setm:{sid}:{j}") for j in range(i, min(i + 2, len(config.MON_MODS)))] for i in range(0, len(config.MON_MODS), 2)]
    rows.append([btn("⬅️ Назад", f"mon_manage:{sid}")])
    await update_screen(bot, call.from_user.id, "🎮 Выбери мод сервера:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_setm:"))
async def cb_mon_setm(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, idx_s = call.data.split(":")
    sid, idx = int(sid_s), int(idx_s)
    if 0 <= idx < len(config.MON_MODS):
        await mon_db.set_listing_mod(sid, config.MON_MODS[idx])
    text, kb = await _render_mon_manage(await mon_db.get_public_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Мод обновлён!")


@router.callback_query(F.data.startswith("mon_desc:"))
async def cb_mon_desc(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    await state.set_state(BotStates.mon_edit_desc)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "📝 Введи описание (до 250 символов, <code>-</code> чтобы очистить):", cancel_kb(f"mon_manage:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.mon_edit_desc)
async def fsm_mon_desc(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = int((await state.get_data())["sid"])
    raw = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    await mon_db.set_listing_description(sid, "" if raw == "-" else raw)
    s = await mon_db.get_public_server(sid)
    if s:
        text, kb = await _render_mon_manage(s)
        await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "mon_topinfo")
async def cb_mon_topinfo(call: CallbackQuery, bot: Bot) -> None:
    info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
    lines = [f"🥇 <b>Слоты ТОП ({len(info['occupied'])}/{config.MON_TOP_MAX_SLOTS})</b>\n"]
    for i in range(1, config.MON_TOP_MAX_SLOTS + 1):
        occ = info["occupied"].get(i)
        lines.append(f"• <b>ТОП #{i}:</b> {html.escape(occ['name'])} (до {format_utc_dt(occ['top_until'])})" if occ else f"• <b>ТОП #{i}:</b> 🟢 свободно")
    lines.append(f"\n🚀 <b>Буст по кругу ({config.MON_BOOST_MAX_SLOTS} мест):</b> покупка ставит сервер на #1; при вытеснении списывается 1 круг.\n💎 <b>VIP:</b> выделение выше обычных серверов.")
    rows = [[btn("🔔 Уведомить о свободном ТОПе", "mon_wl_top")]] if not info["free_slots"] else []
    rows.append([btn("⬅️ Каталог", "menu_mon"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data == "mon_wl_top")
async def cb_mon_wl(call: CallbackQuery) -> None:
    await mon_db.subscribe_top_waitlist(call.from_user.id)
    await call.answer("Уведомлю, как только освободится место в ТОПе.", show_alert=True)


@router.callback_query(F.data.startswith("mon_promo:"))
async def cb_mon_promo(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not s or not _can_promo(s, call.from_user.id):
        await call.answer("Недоступно.", show_alert=True)
        return
    t_s = f"#{s['top_slot']} до {format_utc_dt(s['top_until'])}" if s.get("is_top") else "нет"
    b_s = f"#{s['boost_pos']} (кр.: {s['boost_rounds']})" if s.get("is_boost") else (f"резерв #{s['reserve_pos']}" if s.get("reserve_pos") else "нет")
    v_s = f"до {format_utc_dt(s['vip_until'])}" if s.get("is_vip") else "нет"
    rows = [[btn(f"{ {'boost':'🚀','top':'🥇','vip':'💎'}[p['type']] } {p['title']} — {p['rub']} ₽ / {p['stars']} ⭐", f"mon_buy:{sid}:{c}")] for c, p in config.MON_PACKAGES.items()]
    rows.append([btn("⬅️ К карточке", f"mon_srv:{sid}"), btn("🌐 Каталог", "menu_mon")])
    await update_screen(bot, call.from_user.id, f"🚀 <b>Продвижение — {html.escape(s['name'])}</b>\n• ТОП: <b>{t_s}</b> | Буст: <b>{b_s}</b> | VIP: <b>{v_s}</b>", kb_rows(rows), call=call)
    await call.answer()


async def _top_free_check(s: Dict[str, Any], pack: Dict[str, Any]) -> Tuple[bool, str]:
    if pack["type"] != "top" or s.get("is_top"):
        return True, ""
    info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
    return (True, "") if info["free_slots"] else (False, f"Все слоты ТОП заняты. Ближайшее освобождение: <b>{format_utc_dt(info.get('earliest_until'))}</b>.")


@router.callback_query(F.data.startswith("mon_buy:"))
async def cb_mon_buy(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, code = call.data.split(":")
    sid, pack = int(sid_s), config.MON_PACKAGES.get(code)
    s = await mon_db.get_public_server(sid)
    if not s or not pack or not _can_promo(s, call.from_user.id):
        await call.answer("Недоступно.", show_alert=True)
        return
    ok_t, msg_t = await _top_free_check(s, pack)
    if not ok_t:
        await update_screen(bot, call.from_user.id, f"🥇 {msg_t}", kb_rows([[btn("🔔 Уведомить", "mon_wl_top")], [btn("⬅️ Назад", f"mon_promo:{sid}")]]), call=call)
        await call.answer()
        return
    rows = []
    if config.SBP_ENABLED:
        rows.append([btn(f"💳 СБП — {pack['rub']} ₽", f"mon_pay:sbp:{sid}:{code}")])
    rows.append([btn(f"⭐ Telegram Stars — {pack['stars']} ⭐", f"mon_pay:str:{sid}:{code}")])
    if config.CRYPTOBOT_TOKEN:
        rows.append([btn(f"🪙 CryptoBot — {pack['usd']} USDT", f"mon_pay:cry:{sid}:{code}")])
    rows.append([btn("⬅️ Назад", f"mon_promo:{sid}")])
    await update_screen(bot, call.from_user.id, f"🛒 <b>{html.escape(pack['title'])}</b> — {html.escape(s['name'])}\nВыбери способ оплаты:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_pay:"))
async def cb_mon_pay(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, meth, sid_s, code = call.data.split(":")
    sid, pack, uid = int(sid_s), config.MON_PACKAGES.get(code), call.from_user.id
    s = await mon_db.get_public_server(sid)
    if not s or not pack or not _can_promo(s, uid):
        await call.answer("Недоступно.", show_alert=True)
        return
    ok_t, msg_t = await _top_free_check(s, pack)
    if not ok_t:
        await call.answer("Все слоты ТОП заняты.", show_alert=True)
        await update_screen(bot, uid, f"🥇 {msg_t}", kb_rows([[btn("🔔 Уведомить", "mon_wl_top")], [btn("⬅️ Назад", f"mon_promo:{sid}")]]), call=call)
        return
    oid = await mon_db.create_order(sid, uid, pack["type"], code, pack["rub"], pack["stars"], {"sbp": "sbp", "str": "stars", "cry": "cryptobot"}[meth])
    if meth == "sbp":
        await state.set_state(BotStates.mon_sbp_receipt)
        await state.update_data(order_id=oid, sid=sid)
        await update_screen(
            bot, uid,
            f"💳 <b>Заказ #{oid} по СБП</b>\n• <b>{html.escape(pack['title'])}</b> ({html.escape(s['name'])})\n"
            f"• Сумма: <b>{pack['rub']} ₽</b>\n• СБП: <code>{html.escape(config.SBP_PHONE)}</code> ({html.escape(config.SBP_BANK)}, {html.escape(config.SBP_RECIPIENT)})\n\n📸 Пришли скриншот чека или PDF.",
            cancel_kb(f"mon_cancel:{oid}:{sid}"), call=call,
        )
    elif meth == "str":
        await call.message.answer_invoice(
            title=f"{pack['title']} — {s['name'][:25]}",
            description=f"Продвижение {s['ip']}:{s['port']} (#{oid})",
            payload=f"mon|{oid}",
            currency="XTR",
            provider_token="",
            prices=[LabeledPrice(label=pack["title"], amount=int(pack["stars"]))],
        )
    elif meth == "cry":
        inv = await create_cryptobot_invoice(float(pack["usd"]), f"{pack['title']} (#{oid})", f"mon|{oid}")
        if not inv:
            await mon_db.update_order_status(oid, "cancelled", "Ошибка CryptoBot")
            await call.answer("Ошибка CryptoBot.", show_alert=True)
            return
        await update_screen(bot, uid, f"🪙 Заказ <b>#{oid}</b> на <b>{pack['usd']} USDT</b> создан.", kb_rows([[btn("💳 Оплатить", url=inv["bot_invoice_url"])], [btn("🔄 Проверить", f"mon_chk:{oid}:{inv['invoice_id']}")], [btn("❌ Отмена", f"mon_cancel:{oid}:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_cancel:"))
async def cb_mon_cancel(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    _, oid_s, sid_s = call.data.split(":")
    o = await mon_db.get_order(int(oid_s))
    if o and int(o["buyer_id"]) == call.from_user.id and o["status"] == "pending":
        await mon_db.update_order_status(int(oid_s), "cancelled", "Отменён")
    await call.answer("Отменено.")
    await update_screen(bot, call.from_user.id, "Заказ отменён.", kb_rows([[btn("🚀 К тарифам", f"mon_promo:{sid_s}")], [btn("🏠 Меню", "menu_home")]]), call=call)


@router.message(BotStates.mon_sbp_receipt)
async def fsm_mon_sbp(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await state.get_data()
    oid, sid = int(d["order_id"]), int(d["sid"])
    if not message.photo and not message.document:
        await update_screen(bot, message.from_user.id, "Пришли фото чека или PDF.", cancel_kb(f"mon_cancel:{oid}:{sid}"))
        return
    await state.clear()
    o = await mon_db.get_order(oid)
    if not o or o["status"] != "pending":
        await update_screen(bot, message.from_user.id, "Заказ уже неактивен.", home_kb())
        return
    s = await mon_db.get_public_server(int(o["server_id"]))
    pack = config.MON_PACKAGES.get(o["pack_code"])
    u = message.from_user
    akb = kb_rows([[btn("✅ Подтвердить", f"mon_sbp_ok:{oid}"), btn("❌ Отклонить", f"mon_sbp_no:{oid}")]])
    cap = f"💳 <b>СБП каталог (#{oid})</b>\n• {html.escape(pack['title'] if pack else o['pack_code'])} ({o['amount_rub']} ₽)\n• {html.escape(s['name']) if s else o['server_id']}\n• <b>{html.escape(u.full_name)}</b> (<code>{u.id}</code>)"
    for aid in config.ADMIN_IDS:
        try:
            if message.photo:
                await bot.send_photo(aid, message.photo[-1].file_id, caption=cap, reply_markup=akb)
            else:
                await bot.send_document(aid, message.document.file_id, caption=cap, reply_markup=akb)
        except Exception:
            pass
    await update_screen(bot, u.id, f"✅ Чек по заказу <b>#{oid}</b> отправлен на проверку!", home_kb())


@router.callback_query(F.data.startswith("mon_sbp_ok:"))
async def cb_mon_sbp_ok(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    oid = int(call.data.split(":", 1)[1])
    res = await fulfill_monitoring_order(bot, mon_db, oid)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"✅ Заказ #{oid}: {html.escape(res['summary'])}" if res.get("ok") else f"⚠️ {html.escape(res.get('error', 'Ошибка'))}")
    await call.answer("Готово!")


@router.callback_query(F.data.startswith("mon_sbp_no:"))
async def cb_mon_sbp_no(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    oid = int(call.data.split(":", 1)[1])
    o = await mon_db.get_order(oid)
    if not o or not await mon_db.claim_order_for_apply(oid):
        await call.answer("Заказ уже обработан.", show_alert=True)
        return
    await mon_db.update_order_status(oid, "rejected", "Отклонён")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"❌ Заказ #{oid} отклонён.")
    await safe_send_message(bot, int(o["buyer_id"]), f"❌ Платёж по заказу #{oid} не подтверждён.")
    await call.answer("Отклонено.")


@router.callback_query(F.data.startswith("mon_chk:"))
async def cb_mon_chk(call: CallbackQuery, bot: Bot) -> None:
    _, oid_s, inv_s = call.data.split(":")
    oid = int(oid_s)
    o = await mon_db.get_order(oid)
    if not o or (int(o["buyer_id"]) != call.from_user.id and not is_bot_admin(call.from_user.id)):
        await call.answer("Нет доступа.", show_alert=True)
        return
    st = await check_cryptobot_invoice(int(inv_s))
    if st == "paid":
        res = await fulfill_monitoring_order(bot, mon_db, oid)
        if res.get("ok"):
            await update_screen(bot, call.from_user.id, f"🎉 <b>Оплачено!</b>\n{html.escape(res['summary'])}", home_kb(), call=call)
            await call.answer("Активировано!", show_alert=True)
        else:
            await call.answer(res.get("error", "Уже обработан."), show_alert=True)
    else:
        await call.answer("Оплата ещё не поступила." if st == "active" else f"Статус: {st}", show_alert=True)


@router.inline_query()
async def on_inline_query(iq: InlineQuery) -> None:
    items = await mon_db.search_inline_servers(iq.query or "", limit=12)
    results = []
    for s in items:
        dot = "🟢" if s["is_online"] else "🔴"
        title = f"{dot} {s['name']} ({s['last_players']}/{s['last_max_players']})"
        desc = f"{s['ip']}:{s['port']} · {s['last_map'] or '—'} · {s['mod_type']} · 👍 {s['votes_total']}"
        msg = (
            f"{_mbadge(s)} {dot} <b>{html.escape(s['name'])}</b>\n"
            f"🎮 Мод: <b>{html.escape(s['mod_type'])}</b> · 🗺 <code>{html.escape(s['last_map'] or '—')}</code>\n"
            f"👥 Живых: <b>{s['last_players']}/{s['last_max_players']}</b> · 👍 <b>{s['votes_total']}</b>\n"
            f"🔗 <code>connect {s['ip']}:{s['port']}</code>"
        )
        rm = kb_rows([[btn("🌐 Открыть и голосовать", url=f"https://t.me/{BOT_USERNAME}?start=srv_{s['id']}")]]) if BOT_USERNAME else None
        results.append(InlineQueryResultArticle(id=f"srv_{s['id']}", title=title, description=desc, input_message_content=InputTextMessageContent(message_text=msg, parse_mode=ParseMode.HTML), reply_markup=rm))
    await iq.answer(results, cache_time=15, is_personal=False)


# ==============================================================================
# 6. ОПЦИОНАЛЬНЫЙ PRO, ОПЛАТЫ, МОДЕРАЦИЯ И АДМИН-ПАНЕЛЬ (С БЭКАПОМ/ВОССТАНОВЛЕНИЕМ)
# ==============================================================================

@router.callback_query(F.data == "menu_pro")
async def cb_menu_pro(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    u = await db.get_user(call.from_user.id)
    is_pro = await db.is_pro(call.from_user.id)
    st = f"⚡ PRO активен до <b>{format_utc_dt(u['pro_until'])}</b>" if (is_pro and u and u.get("pro_until")) else "🆓 Free"
    text = (
        f"⚡ <b>Расширенный тариф PRO</b> ({st})\n\n"
        "Все основные инструменты бесплатны.\n"
        f"PRO увеличивает лимиты для сетей: до <b>{config.PRO_SERVER_LIMIT}</b> серверов и FastDL-архивы до <b>{config.PRO_MAX_FILE_MB} МБ</b>."
    )
    rows = []
    if config.SBP_ENABLED:
        rows.append([btn(f"💳 СБП ({config.PRO_PRICE_RUB} ₽ / {config.PRO_DAYS} дн.)", "buy_pro_sbp")])
    rows.append([btn(f"⭐ Telegram Stars ({config.PRO_PRICE_STARS} ⭐)", "buy_pro_stars")])
    if config.CRYPTOBOT_TOKEN:
        rows.append([btn(f"🪙 CryptoBot ({config.PRO_PRICE_USD} USDT)", "buy_pro_crypto")])
    rows.append([btn("⬅️ Настройки", "menu_cabinet"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, text, kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data == "buy_pro_sbp")
async def cb_pro_sbp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_sbp_receipt)
    await update_screen(bot, call.from_user.id, f"💳 <b>PRO по СБП ({config.PRO_PRICE_RUB} ₽)</b>\n• СБП: <code>{html.escape(config.SBP_PHONE)}</code> ({html.escape(config.SBP_BANK)}, {html.escape(config.SBP_RECIPIENT)})\n\n📸 Пришли скриншот чека или PDF.", cancel_kb("menu_pro"), call=call)
    await call.answer()


@router.message(BotStates.wait_sbp_receipt)
async def fsm_pro_sbp(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.photo and not message.document:
        await update_screen(bot, message.from_user.id, "Пришли фото чека или PDF.", cancel_kb("menu_pro"))
        return
    u = message.from_user
    await state.clear()
    akb = kb_rows([[btn(f"✅ Подтвердить (+{config.PRO_DAYS} дн.)", f"sbp_ok:{u.id}"), btn("❌ Отклонить", f"sbp_no:{u.id}")]])
    cap = f"💳 <b>PRO по СБП ({config.PRO_PRICE_RUB} ₽)</b>\n👤 <b>{html.escape(u.full_name)}</b> (<code>{u.id}</code>)"
    for aid in config.ADMIN_IDS:
        try:
            if message.photo:
                await bot.send_photo(aid, message.photo[-1].file_id, caption=cap, reply_markup=akb)
            else:
                await bot.send_document(aid, message.document.file_id, caption=cap, reply_markup=akb)
        except Exception:
            pass
    await update_screen(bot, u.id, "✅ Чек отправлен на проверку!", home_kb())


@router.callback_query(F.data.startswith("sbp_ok:"))
async def cb_sbp_ok(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    uid = int(call.data.split(":")[1])
    dt = format_utc_dt(await db.grant_pro(uid, config.PRO_DAYS))
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"✅ PRO выдан <code>{uid}</code> до <b>{dt}</b>.")
    await safe_send_message(bot, uid, f"🎉 PRO активирован до <b>{dt}</b>!")
    await call.answer("Готово!")


@router.callback_query(F.data.startswith("sbp_no:"))
async def cb_sbp_no(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    uid = int(call.data.split(":")[1])
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.reply(f"❌ Оплата <code>{uid}</code> отклонена.")
    await safe_send_message(bot, uid, "❌ Платёж по СБП не подтверждён.")
    await call.answer("Отклонено.")


@router.callback_query(F.data == "buy_pro_stars")
async def cb_pro_stars(call: CallbackQuery) -> None:
    await call.message.answer_invoice(
        title=f"PRO на {config.PRO_DAYS} дней",
        description="Расширенные лимиты PRO.",
        payload=f"pro|{call.from_user.id}|{config.PRO_DAYS}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label=f"PRO ({config.PRO_DAYS} дн.)", amount=config.PRO_PRICE_STARS)],
    )
    await call.answer()


@router.callback_query(F.data == "buy_pro_crypto")
async def cb_pro_crypto(call: CallbackQuery, bot: Bot) -> None:
    inv = await create_cryptobot_invoice(config.PRO_PRICE_USD, f"PRO ({config.PRO_DAYS} дн.)", f"pro|{call.from_user.id}")
    if not inv:
        await call.answer("Ошибка CryptoBot.", show_alert=True)
        return
    await update_screen(bot, call.from_user.id, f"🪙 Счёт на <b>{config.PRO_PRICE_USD} USDT</b> создан:", kb_rows([[btn("💳 Оплатить", url=inv["bot_invoice_url"])], [btn("🔄 Проверить", f"chk_crypto:{inv['invoice_id']}")], [btn("⬅️ Назад", "menu_pro")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("chk_crypto:"))
async def cb_chk_crypto(call: CallbackQuery, bot: Bot) -> None:
    st = await check_cryptobot_invoice(int(call.data.split(":")[1]))
    if st == "paid":
        dt = format_utc_dt(await db.grant_pro(call.from_user.id, config.PRO_DAYS))
        await update_screen(bot, call.from_user.id, f"🎉 PRO активирован до <b>{dt}</b>!", home_kb(), call=call)
        await call.answer("PRO активирован!", show_alert=True)
    else:
        await call.answer("Оплата ещё не поступила." if st == "active" else f"Статус: {st}", show_alert=True)


@router.pre_checkout_query()
async def on_pre_checkout(pq: PreCheckoutQuery) -> None:
    await pq.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message, bot: Bot) -> None:
    payload = message.successful_payment.invoice_payload
    if payload.startswith("mon|"):
        try:
            await fulfill_monitoring_order(bot, mon_db, int(payload.split("|", 1)[1]))
        except ValueError:
            pass
        return
    if payload.startswith("pro|"):
        _, uid_s, days_s = payload.split("|")
        dt = format_utc_dt(await db.grant_pro(int(uid_s), int(days_s)))
        await message.answer(f"🎉 Тариф ⚡ <b>PRO</b> активен до <b>{dt}</b>.", reply_markup=home_kb())
        return
    if payload.startswith("vip|"):
        parts = payload.split("|")
        prod = await db.get_vip_product(int(parts[1]))
        srv = await db.get_server(prod["server_id"]) if prod else None
        if not prod or not srv:
            return
        auth, pw = parts[2], (parts[3] if len(parts) > 3 else "")
        await db.add_vip_sale(prod["id"], srv["id"], message.from_user.id, auth, pw, prod["flags"], prod["days"])
        ok, dmsg = await deliver_vip_to_server(srv, auth, pw, prod["flags"], prod["days"], prod["delivery_method"])
        hint = f"\n🔑 <code>setinfo _pw {html.escape(pw)}</code>" if pw else ""
        await message.answer(
            f"🎉 <b>«{html.escape(prod['title'])}» выдана!</b>\n🖥 {html.escape(srv['name'])}\n👤 <code>{html.escape(auth)}</code>{hint}\n<i>{html.escape(dmsg)}</i>"
            if ok else "✅ Оплата прошла! Владелец уведомлён и выдаст права вручную."
        )
        await safe_send_message(bot, srv["owner_id"], f"💰 <b>Продажа VIP ({html.escape(srv['name'])})</b>: {html.escape(prod['title'])} → <code>{html.escape(auth)}</code> ({html.escape(dmsg)})")


@router.callback_query(F.data == "mon_adm")
async def cb_mon_adm(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    st = await mon_db.get_monitoring_stats()
    text = f"🛠 <b>Модерация каталога</b>\n• В каталоге: <b>{st['public_cnt']}</b> | ТОП: <b>{st['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b>\n• Буст: <b>{st['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b> (резерв: {st['reserve_cnt']}) | VIP: <b>{st['vip_cnt']}</b> | Блок: <b>{st['banned_cnt']}</b>"
    await update_screen(bot, call.from_user.id, text, kb_rows([[btn("📜 Журнал ТОП / Буст", "mon_hist")], [btn("⬅️ В каталог", "menu_mon")]]), call=call)
    await call.answer()


@router.callback_query(F.data == "mon_hist")
async def cb_mon_hist(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    rh = await mon_db.get_recent_history(12)
    body = "\n".join(f"• <code>{str(h['created_at'])[5:16].replace('T', ' ')}</code> <b>{html.escape(h['name'])}</b> — {html.escape(h['note'])}" for h in rh) if rh else "Журнал пуст."
    await update_screen(bot, call.from_user.id, f"📜 <b>События каталога</b>\n\n{body}", kb_rows([[btn("⬅️ К модерации", "mon_adm")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_agift:"))
async def cb_mon_agift(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not s:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    icons = {"boost": "🚀", "top": "🥇", "vip": "💎"}
    rows = [
        [btn(f"🎁 {icons.get(p['type'], '✨')} {p['title']}", f"mon_agift_go:{sid}:{code}")]
        for code, p in config.MON_PACKAGES.items()
    ]
    rows.append([btn("⬅️ К карточке", f"mon_srv:{sid}")])
    await update_screen(
        bot, call.from_user.id,
        f"🎁 <b>Прямая выдача — {html.escape(s['name'])}</b>\n"
        f"<code>{s['ip']}:{s['port']}</code>\n\nВыбери пакет для мгновенной активации без оплаты:",
        kb_rows(rows), call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("mon_agift_go:"))
async def cb_mon_agift_go(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    _, sid_s, code = call.data.split(":")
    sid, pack = int(sid_s), config.MON_PACKAGES.get(code)
    s = await mon_db.get_public_server(sid)
    if not s or not pack:
        await call.answer("Сервер или пакет не найден.", show_alert=True)
        return

    pt = pack["type"]
    summary = ""
    if pt == "boost":
        res = await mon_db.apply_boost_purchase(sid, int(pack["value"]), config.MON_BOOST_MAX_SLOTS)
        if res.get("ok"):
            await dispatch_monitoring_events(bot, res.get("events", []))
            summary = f"Буст #1 (кругов: {res['rounds']})"
    elif pt == "top":
        res = await mon_db.apply_top_purchase(sid, int(pack["value"]), config.MON_TOP_MAX_SLOTS)
        if res.get("ok"):
            summary = f"ТОП #{res['slot']} до {format_utc_dt(res['until'])}"
    elif pt == "vip":
        res = await mon_db.apply_vip_purchase(sid, int(pack["value"]))
        if res.get("ok"):
            summary = f"VIP до {format_utc_dt(res['until'])}"
    else:
        res = {"ok": False, "error": "Неизвестный тип пакета."}

    if not res.get("ok"):
        await call.answer(res.get("error", "Ошибка выдачи."), show_alert=True)
        return

    await call.answer(f"Выдано: {summary}", show_alert=True)
    if int(s["owner_id"]) != call.from_user.id:
        await safe_send_message(
            bot, int(s["owner_id"]),
            f"🎁 <b>Администратор выдал продвижение для «{html.escape(s['name'])}»!</b>\n"
            f"• Пакет: <b>{html.escape(pack['title'])}</b> ({html.escape(summary)})",
            kb_rows([[btn("🌐 Карточка сервера", f"mon_srv:{sid}")]]),
            closable=True,
        )
    updated = await mon_db.get_public_server(sid)
    if updated:
        text, kb = await _render_pub_card(updated, call.from_user.id)
        await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("mon_ban:"))
async def cb_mon_ban(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    sid = int(call.data.split(":", 1)[1])
    ok, msg = await mon_db.admin_toggle_ban(sid)
    await call.answer(msg, show_alert=True)
    if ok:
        s = await mon_db.get_public_server(sid)
        if s:
            text, kb = await _render_pub_card(s, call.from_user.id)
            await update_screen(bot, call.from_user.id, text, kb, call=call)


async def _render_admin() -> Tuple[str, InlineKeyboardMarkup]:
    st, mst = await db.get_bot_stats(), await mon_db.get_monitoring_stats()
    text = (
        f"🛠 <b>Админ-панель бота</b>\n\n"
        f"👤 Пользователей: <b>{st['users']}</b> (PRO: <b>{st['pro_users']}</b>)\n"
        f"🖥 Серверов: <b>{st['servers']}</b> (в каталоге: <b>{mst['public_cnt']}</b>, ТОП: {mst['top_cnt']}, Буст: {mst['boost_cnt']})\n"
        f"🔔 Радаров: <b>{st['radars']}</b> | 🎁 Розыгрышей: <b>{st['giveaways']}</b> | 💎 VIP-продаж: <b>{st['vip_sales']}</b>\n"
        f"💾 Путь БД: <code>{html.escape(config.DB_PATH)}</code>"
    )
    kb = kb_rows([
        [btn("💾 Скачать бэкап (.db)", "adm_backup"), btn("📥 Загрузить бэкап", "adm_restore")],
        [btn("⚡ Выдать PRO", "adm_grant_pro"), btn("📢 Рассылка", "adm_broadcast")],
        [btn("🌐 Модерация каталога", "mon_adm")],
        [btn("🏠 Главное меню", "menu_home")],
    ])
    return text, kb


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)
    text, kb = await _render_admin()
    await update_screen(bot, message.from_user.id, text, kb)


@router.callback_query(F.data == "menu_admin")
async def cb_menu_admin(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.clear()
    text, kb = await _render_admin()
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "adm_backup")
async def cb_adm_backup(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id) or not os.path.exists(config.DB_PATH):
        await call.answer("БД не найдена.", show_alert=True)
        return
    await call.answer("Собираю актуальный бэкап...")
    try:
        await db.checkpoint()
    except Exception as e:
        logger.warning("WAL checkpoint перед бэкапом: %s", e)
    await bot.send_document(
        call.from_user.id,
        FSInputFile(config.DB_PATH),
        caption=f"💾 Бэкап <code>{config.DB_PATH}</code> ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
    )


@router.callback_query(F.data == "adm_restore")
async def cb_adm_restore(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_restore_db)
    await update_screen(
        bot, call.from_user.id,
        f"📥 <b>Восстановление базы данных</b>\n\n"
        f"Текущий путь: <code>{html.escape(config.DB_PATH)}</code>\n"
        "Пришли файл бэкапа <code>.db</code> — текущая база будет безопасно заменена.",
        cancel_kb("menu_admin"), call=call,
    )
    await call.answer()


@router.message(BotStates.admin_restore_db)
async def fsm_adm_restore(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    if not message.document:
        await update_screen(bot, message.from_user.id, "Пришли файл базы <code>.db</code> как документ.", cancel_kb("menu_admin"))
        return

    doc = message.document
    if doc.file_size and doc.file_size > 20 * 1048576:
        await update_screen(bot, message.from_user.id, "Файл слишком большой (максимум 20 МБ).", cancel_kb("menu_admin"))
        return

    await update_screen(bot, message.from_user.id, "⏳ Проверяю и загружаю базу...")
    try:
        fobj = await bot.get_file(doc.file_id)
        raw = (await bot.download_file(fobj.file_path)).read()

        if len(raw) < 100 or raw[:16] != b"SQLite format 3\x00":
            await update_screen(bot, message.from_user.id, "❌ Это не файл базы SQLite. Пришли корректный <code>.db</code>.", cancel_kb("menu_admin"))
            return

        db_dir = os.path.dirname(os.path.abspath(config.DB_PATH))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        tmp_path = f"{config.DB_PATH}.restore_tmp"
        with open(tmp_path, "wb") as f:
            f.write(raw)

        for suffix in ("-wal", "-shm"):
            side_file = f"{config.DB_PATH}{suffix}"
            if os.path.exists(side_file):
                try:
                    os.remove(side_file)
                except Exception:
                    pass

        os.replace(tmp_path, config.DB_PATH)
        await db.init()
        await mon_db.init()
        await state.clear()

        text, kb = await _render_admin()
        await update_screen(bot, message.from_user.id, f"✅ <b>База успешно восстановлена!</b>\n\n{text}", kb)
    except Exception as e:
        logger.exception("Ошибка восстановления БД: %s", e)
        await update_screen(bot, message.from_user.id, f"❌ Ошибка восстановления: {html.escape(str(e))}", cancel_kb("menu_admin"))


@router.callback_query(F.data == "adm_grant_pro")
async def cb_adm_pro(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_grant_pro)
    await update_screen(bot, call.from_user.id, "⚡ Введи <code>USER_ID ДНИ</code>:", cancel_kb("menu_admin"), call=call)
    await call.answer()


@router.message(BotStates.admin_grant_pro)
async def fsm_adm_pro(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    p = (message.text or "").strip().split()
    await try_delete(message)
    if len(p) != 2 or not p[0].isdigit() or not p[1].isdigit():
        await update_screen(bot, message.from_user.id, "Формат: <code>USER_ID ДНИ</code>", cancel_kb("menu_admin"))
        return
    await state.clear()
    dt = format_utc_dt(await db.grant_pro(int(p[0]), int(p[1])))
    text, kb = await _render_admin()
    await update_screen(bot, message.from_user.id, f"✅ PRO выдан <code>{p[0]}</code> до {dt}.\n\n{text}", kb)
    await safe_send_message(bot, int(p[0]), f"🎁 Тебе выдан ⚡ <b>PRO</b> до <b>{dt}</b>!", closable=True)


@router.callback_query(F.data == "adm_broadcast")
async def cb_adm_bc(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_broadcast)
    await update_screen(bot, call.from_user.id, "📢 Введи текст рассылки (HTML):", cancel_kb("menu_admin"), call=call)
    await call.answer()


@router.message(BotStates.admin_broadcast)
async def fsm_adm_bc(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    msg_txt = message.text or ""
    await try_delete(message)
    await state.clear()
    uids = await db.get_all_user_ids()
    sent = sum([1 for u in uids if await safe_send_message(bot, u, msg_txt, closable=True)])
    text, kb = await _render_admin()
    await update_screen(bot, message.from_user.id, f"📢 Доставлено <b>{sent}/{len(uids)}</b>.\n\n{text}", kb)


# ==============================================================================
# 7. ТОЧКА ВХОДА (БОТ + ВЕБ-СЕРВЕР MINI APP)
# ==============================================================================

async def setup_bot_commands(bot: Bot) -> None:
    base = [BotCommand(command="start", description="Открыть ServerGuard CS")]
    adm = base + [BotCommand(command="admin", description="Админ-панель и бэкап БД")]
    try:
        await bot.set_my_commands(base, scope=BotCommandScopeDefault())
    except Exception:
        pass
    for aid in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(adm, scope=BotCommandScopeChat(chat_id=aid))
        except Exception:
            pass
    url = _webapp_url()
    if url:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🚀 Открыть", web_app=WebAppInfo(url=url))
            )
        except Exception as e:
            logger.warning("Не удалось установить MenuButtonWebApp: %s", e)


async def main() -> None:
    global BOT_USERNAME
    await db.init()
    await mon_db.init()
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await setup_bot_commands(bot)

    webapp = create_webapp(db, mon_db, bot)
    runner = web.AppRunner(webapp)
    await runner.setup()
    web_port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, host="0.0.0.0", port=web_port)
    await site.start()
    logger.info("Mini App веб-сервер запущен на порту %s.", web_port)

    sched = MonitorScheduler(bot, db, bot_username=BOT_USERNAME)
    mon_hk = MonitoringHousekeeper(bot, mon_db, interval_sec=config.MON_CHECK_INTERVAL_SEC)
    sched.start()
    mon_hk.start()
    try:
        logger.info("Бот @%s запущен и готов к работе.", BOT_USERNAME)
        await dp.start_polling(bot)
    finally:
        await mon_hk.stop()
        await sched.stop()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())