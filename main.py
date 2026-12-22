import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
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
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardRemove,
)

from config import config
from database import (
    Database,
    MonitoringDB,
    MonitoringHousekeeper,
    MonitorScheduler,
    analyze_crash_log,
    deliver_vip_to_server,
    disable_plugin_ftp,
    fetch_latest_error_log_ftp,
    format_utc_dt,
    fulfill_monitoring_order,
    optimize_fastdl_file,
    query_server_a2s,
    safe_send_message,
    send_hl1_rcon,
    vault,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("cs_pilot")

db = Database(config.DB_PATH)
mon_db = MonitoringDB(config.DB_PATH)
router = Router()

last_menu_msg: Dict[int, int] = {}
_mon_filters: Dict[int, Dict[str, Any]] = {}
_mon_ref_cd: Dict[int, float] = {}


class BotStates(StatesGroup):
    add_srv_name = State()
    add_srv_addr = State()
    set_rcon = State()
    set_ftp = State()
    set_mysql = State()
    send_rcon_cmd = State()
    wait_crash_log = State()
    wait_fastdl_file = State()
    boost_service = State()
    boost_cost = State()
    boost_hours = State()
    vip_title = State()
    vip_flags = State()
    vip_days = State()
    vip_price_stars = State()
    buy_vip_auth = State()
    buy_vip_pass = State()
    wait_sbp_receipt = State()
    admin_broadcast = State()
    admin_grant_pro = State()
    mon_search = State()
    mon_edit_desc = State()
    mon_sbp_receipt = State()


# ==============================================================================
# УТИЛИТЫ, КЛАВИАТУРЫ И ОДНО-ОКОННЫЙ ИНТЕРФЕЙС
# ==============================================================================

def is_bot_admin(uid: int) -> bool:
    return uid in config.ADMIN_IDS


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

    tmp = re.sub(r"```(?:\w+)?\n?(.*?)```", _save, text, flags=re.DOTALL)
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


def main_menu_kb(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [btn("🌐 Мониторинг серверов", "menu_mon")],
        [btn("🖥 Мои серверы", "menu_servers")],
        [btn("🩺 Доктор крашей", "menu_crash"), btn("📦 FastDL", "menu_fastdl")],
        [btn("🚀 Раскрутки", "menu_boosts"), btn("💎 Автодонат VIP", "menu_vip")],
        [btn("🛡 Патруль (.sma)", "menu_patrol"), btn("⚡ PRO и оплата", "menu_pro")],
        [btn("ℹ️ О боте и безопасности", "menu_help")],
    ]
    if is_bot_admin(uid):
        rows.append([btn("🛠 Админ-панель", "menu_admin")])
    return kb_rows(rows)


def server_card_kb(srv: Dict[str, Any]) -> InlineKeyboardMarkup:
    sid = srv["id"]
    return kb_rows([
        [btn("🔄 Обновить", f"srv_view:{sid}"), btn("👥 Игроки", f"srv_players:{sid}")],
        [btn("🩺 Логи FTP", f"srv_ftplog:{sid}"), btn("⌨️ RCON", f"srv_rcon:{sid}")],
        [btn("🚀 Раскрутки", f"srv_boosts:{sid}"), btn("💎 VIP", f"srv_vip:{sid}")],
        [btn("🛡 Патруль (.sma)", f"srv_patrol:{sid}"), btn("⚙️ Доступы", f"srv_sec:{sid}")],
        [btn("🌐 В мониторинг / ТОП / Буст", f"mon_manage:{sid}")],
        [btn("⬅️ К серверам", "menu_servers"), btn("🏠 Меню", "menu_home")],
    ])


async def render_main_menu(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    srvs = await db.get_user_servers(uid)
    is_pro = await db.is_pro(uid)
    lim = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT
    onl = sum(1 for s in srvs if s.get("is_online"))
    text = (
        "👋 <b>Привет! Я — твой карманный технарь и управляющий для серверов CS 1.6 (ReHLDS / AMXX).</b>\n\n"
        "<b>Что работает сразу и без паролей:</b>\n"
        "🌐 <b>Мониторинг серверов</b> — каталог с голосованием, фильтрами, ТОП-закрепом и бустом по кругу.\n"
        "📡 <b>Мониторинг 24/7</b> — уведомление о падении и обвале онлайна.\n"
        "🩺 <b>Доктор крашей</b> — скинь <code>error_*.log</code> или <code>.sma</code>, и я найду проблему.\n"
        "📊 <b>Трекер раскруток</b> — учёт бустов, пик онлайна и цена за игрока.\n"
        "📦 <b>Оптимизатор FastDL</b> — перекодировка <code>.wav</code> в 22kHz mono, проверка <code>.mdl</code> и сжатие в <code>.bz2</code>.\n\n"
        "<b>Дополнительно (по желанию):</b>\n"
        "🛡 <b>Патруль</b> — <code>/report</code> в админ-чат и анти-беспредел через открытый <code>.sma</code> плагин.\n"
        "💎 <b>Автодонат VIP</b> — продажа привилегий и авто-напоминания игрокам за 48 часов до конца.\n\n"
        f"Тариф: <b>{'⚡ PRO' if is_pro else '🆓 Free'}</b>  |  Серверы: <b>{len(srvs)}/{lim}</b> (онлайн: {onl})\n"
        "🔒 <i>Для старта нужен только публичный IP:PORT. RCON и FTP не обязательны.</i>"
    )
    return text, main_menu_kb(uid)


async def render_servers_list(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    srvs = await db.get_user_servers(uid)
    is_pro = await db.is_pro(uid)
    lim = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT
    rows = [[btn(f"{'🟢' if s['is_online'] else '🔴'} {s['name']} ({s['last_players']}/{s['last_max_players']})", f"srv_view:{s['id']}")] for s in srvs]
    rows += [[btn("➕ Добавить сервер (IP:PORT)", "srv_add")], [btn("🏠 Главное меню", "menu_home")]]
    text = f"🖥 <b>Мои серверы ({len(srvs)}/{lim})</b>\nТариф: <b>{'⚡ PRO' if is_pro else '🆓 Free'}</b>\n\nВыбери сервер или добавь новый:"
    return text, kb_rows(rows)


async def render_server_card(srv: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = srv["id"]
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    st24 = await db.get_online_stats_24h(sid)
    if res["online"]:
        await db.update_server_field(sid, is_online=1, last_players=res["human_players"], last_max_players=res["max_players"], last_map=res["map"])
        st = f"🟢 <b>Онлайн</b>\n🗺 Карта: <code>{html.escape(res['map'])}</code>\n👥 Живых игроков: <b>{res['human_players']}/{res['max_players']}</b> (ботов: {res['bots']})"
    else:
        await db.update_server_field(sid, is_online=0)
        st = "🔴 <b>Оффлайн / не отвечает</b>"
    r_i = "✅" if srv.get("rcon_password") else "➖"
    f_i = "✅" if srv.get("ftp_host") else "➖"
    m_i = "✅" if srv.get("mysql_host") else "➖"
    c_i = "✅" if srv.get("admin_chat_id") else "➖"
    text = (
        f"🖥 <b>{html.escape(srv['name'])}</b>\n🌐 <code>{srv['ip']}:{srv['port']}</code>\n\n{st}\n\n"
        f"📊 <b>За 24 ч:</b> средний <b>{st24['avg_players']:.1f}</b> | пик <b>{st24['peak_players']}</b>\n"
        f"🔐 <b>Доступы:</b> RCON {r_i} | FTP {f_i} | MySQL {m_i} | Чат {c_i}"
    )
    return text, server_card_kb(srv)


async def render_pro_screen(uid: int) -> Tuple[str, InlineKeyboardMarkup]:
    user = await db.get_user(uid)
    is_pro = await db.is_pro(uid)
    status = f"⚡ Текущий тариф: <b>PRO активен до {format_utc_dt(user['pro_until'])}</b>" if (is_pro and user and user.get("pro_until")) else "🆓 Текущий тариф: <b>Free</b>"
    text = (
        f"⚡ <b>Подписка PRO и оплата</b>\n\n{status}\n\n"
        f"<b>Что даёт PRO на {config.PRO_DAYS} дней:</b>\n"
        f"• До {config.PRO_SERVER_LIMIT} серверов и опрос каждые 2 мин\n"
        "• Тревоги при обвале онлайна (−40%)\n"
        "• Безлимитный ИИ-разбор логов и <code>.sma</code> + авто-чтение FTP\n"
        f"• Пакетный FastDL (<code>.zip</code> до {config.PRO_MAX_FILE_MB} МБ + <code>.res</code>)\n"
        "• Безлимит раскруток и модуль автодоната VIP"
    )
    rows = []
    if config.SBP_ENABLED:
        rows.append([btn(f"💳 СБП ({config.PRO_PRICE_RUB} ₽ / {config.PRO_DAYS} дн.)", "buy_pro_sbp")])
    rows.append([btn(f"⭐ Telegram Stars ({config.PRO_PRICE_STARS} ⭐)", "buy_pro_stars")])
    if config.CRYPTOBOT_TOKEN:
        rows.append([btn(f"🪙 CryptoBot ({config.PRO_PRICE_USD} USDT)", "buy_pro_crypto")])
    rows.append([btn("🏠 Главное меню", "menu_home")])
    return text, kb_rows(rows)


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
# 1. СТАРТ, ГЛАВНОЕ МЕНЮ И ПОМОЩЬ
# ==============================================================================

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
    if command.args and command.args.startswith("shop_"):
        try:
            await show_public_vip_shop(message, int(command.args.split("_", 1)[1]))
            return
        except ValueError:
            pass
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


@router.callback_query(F.data == "menu_help")
async def cb_menu_help(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text = (
        "ℹ️ <b>О боте и уровнях безопасности</b>\n\n"
        "• <b>Уровень 0 (без паролей):</b> публичный каталог, мониторинг 24/7, ИИ-доктор крашей, FastDL и раскрутки.\n"
        "• <b>Уровень 1 (Read-Only FTP):</b> авто-чтение <code>error_*.log</code> с папки <code>logs</code>.\n"
        "• <b>Уровень 2 (RCON / MySQL):</b> шифруются (Fernet AES) и стираются в 1 клик в настройках сервера."
    )
    await update_screen(bot, call.from_user.id, text, home_kb(), call=call)
    await call.answer()


# ==============================================================================
# 2. МОИ СЕРВЕРЫ, ДОСТУПЫ И RCON
# ==============================================================================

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
        await call.answer(f"Лимит серверов ({lim}) достигнут. Подключи PRO!", show_alert=True)
        return
    await state.set_state(BotStates.add_srv_name)
    await update_screen(bot, uid, "➕ <b>Добавление сервера (1/2)</b>\nВведи короткое название (например: <code>Public Dust2</code>):", cancel_kb("menu_servers"), call=call)
    await call.answer()


@router.message(BotStates.add_srv_name)
async def fsm_add_srv_name(message: Message, state: FSMContext, bot: Bot) -> None:
    name = (message.text or "").strip()[:40]
    await try_delete(message)
    if not name:
        await update_screen(bot, message.from_user.id, "Название не может быть пустым. Попробуй снова:", cancel_kb("menu_servers"))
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
        await update_screen(bot, message.from_user.id, "Неверный формат. Нужен <code>IP:PORT</code>:", cancel_kb("menu_servers"))
        return
    data = await state.get_data()
    uid = message.from_user.id
    await state.clear()
    await update_screen(bot, uid, "📡 Проверяю сервер по A2S...")
    sid = await db.add_server(uid, data["srv_name"], m.group(1), int(m.group(2)))
    text, kb = await render_server_card(await db.get_server(sid))
    await update_screen(bot, uid, f"✅ <b>Сервер добавлен!</b>\n\n{text}", kb)


@router.callback_query(F.data.startswith("srv_view:"))
async def cb_srv_view(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    srv = await db.get_server(int(call.data.split(":")[1]))
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    await call.answer("Опрашиваю сервер...")
    text, kb = await render_server_card(srv)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("srv_players:"))
async def cb_srv_players(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=True)
    if not res["online"]:
        await call.answer("Сервер не отвечает.", show_alert=True)
        return
    pl = res["player_list"]
    body = "\n".join(f"{i}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({p['duration'] // 60} мин)" for i, p in enumerate(pl[:32], 1)) if pl else "Игроков нет или список скрыт."
    await update_screen(bot, call.from_user.id, f"👥 <b>Игроки — {html.escape(srv['name'])}</b> ({len(pl)}):\n\n{body}", kb_rows([[btn("🔄 Обновить", f"srv_players:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("srv_sec:"))
async def cb_srv_sec(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    kb = kb_rows([
        [btn("🔑 Задать RCON-пароль", f"set_rcon:{sid}")],
        [btn("📁 Подключить FTP (можно Read-Only)", f"set_ftp:{sid}")],
        [btn("🗄 Подключить MySQL (для VIP)", f"set_mysql:{sid}")],
        [btn("🧹 Стереть все пароли", f"wipe_sec_ask:{sid}"), btn("🗑 Удалить сервер", f"del_srv_ask:{sid}")],
        [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")],
    ])
    await update_screen(bot, call.from_user.id, f"⚙️ <b>Доступы — {html.escape(srv['name'])}</b>\nПароли шифруются (Fernet AES) и стираются в 1 клик.", kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec_ask:"))
async def cb_wipe_sec_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await update_screen(bot, call.from_user.id, f"🧹 Стереть все пароли (RCON, FTP, MySQL) для <b>{html.escape(srv['name'])}</b>?", kb_rows([[btn("✅ Да, стереть", f"wipe_sec:{sid}"), btn("⬅️ Отмена", f"srv_sec:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec:"))
async def cb_wipe_sec(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await db.clear_server_secrets(sid, call.from_user.id)
    await call.answer("Пароли стёрты!", show_alert=True)
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv)
        await update_screen(bot, call.from_user.id, f"🧹 Доступы очищены.\n\n{text}", kb, call=call)


@router.callback_query(F.data.startswith("del_srv_ask:"))
async def cb_del_srv_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await update_screen(bot, call.from_user.id, f"🗑 Удалить сервер <b>{html.escape(srv['name'])}</b> из бота вместе с историей?", kb_rows([[btn("🗑 Да, удалить", f"del_srv:{sid}"), btn("⬅️ Отмена", f"srv_sec:{sid}")]]), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("del_srv:"))
async def cb_del_srv(call: CallbackQuery, bot: Bot) -> None:
    await db.delete_server(int(call.data.split(":")[1]), call.from_user.id)
    await call.answer("Сервер удалён.", show_alert=True)
    text, kb = await render_servers_list(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("set_rcon:"))
async def cb_set_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(BotStates.set_rcon)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🔑 Отправь <b>RCON-пароль</b> (сообщение удалится автоматически):", cancel_kb(f"srv_sec:{sid}"), call=call)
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
        text, kb = await render_server_card(srv)
        await update_screen(bot, message.from_user.id, f"✅ RCON сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_ftp:"))
async def cb_set_ftp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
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
        text, kb = await render_server_card(srv)
        await update_screen(bot, message.from_user.id, f"✅ FTP сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_mysql:"))
async def cb_set_mysql(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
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
        text, kb = await render_server_card(srv)
        await update_screen(bot, message.from_user.id, f"✅ MySQL сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("srv_rcon:"))
async def cb_srv_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Сначала задай RCON в «⚙️ Доступы».", show_alert=True)
        return
    await state.set_state(BotStates.send_rcon_cmd)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, f"⌨️ <b>RCON — {html.escape(srv['name'])}</b>\nВведи команду (например <code>status</code> или <code>changelevel de_dust2</code>):", cancel_kb(f"srv_view:{sid}"), call=call)
    await call.answer()


@router.message(BotStates.send_rcon_cmd)
async def fsm_send_rcon_cmd(message: Message, state: FSMContext, bot: Bot) -> None:
    sid = (await state.get_data())["sid"]
    cmd = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        return
    ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    await update_screen(bot, message.from_user.id, f"{'✅ Ответ:' if ok else '❌ Ошибка:'}\n<pre>{html.escape(out[:3400])}</pre>", kb_rows([[btn("⌨️ Ещё команда", f"srv_rcon:{sid}"), btn("⬅️ К серверу", f"srv_view:{sid}")]]))


# ==============================================================================
# 3. ДОКТОР КРАШЕЙ И FASTDL
# ==============================================================================

@router.callback_query(F.data == "menu_crash")
async def cb_menu_crash(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_crash_log)
    is_pro = await db.is_pro(call.from_user.id)
    hint = "🤖 <b>PRO:</b> безлимит" if is_pro else f"🆓 <b>Free:</b> до {config.FREE_LOG_WEEKLY_LIMIT} в неделю"
    await update_screen(bot, call.from_user.id, f"🩺 <b>Доктор крашей и плагинов CS 1.6</b>\n\nПришли <code>error_*.log</code>, <code>.sma</code> или вставь текст ошибки.\n{hint}", cancel_kb("menu_home"), call=call)
    await call.answer()


@router.message(BotStates.wait_crash_log)
async def fsm_crash_log(message: Message, state: FSMContext, bot: Bot) -> None:
    uid = message.from_user.id
    if not await db.is_pro(uid) and await db.count_usage_since(uid, "log_check", 168) >= config.FREE_LOG_WEEKLY_LIMIT:
        await state.clear()
        await update_screen(bot, uid, f"⏳ Лимит Free ({config.FREE_LOG_WEEKLY_LIMIT} в неделю) исчерпан.", kb_rows([[btn("⚡ Подключить PRO", "menu_pro")], [btn("🏠 Меню", "menu_home")]]))
        return
    if message.document:
        if message.document.file_size and message.document.file_size > 5 * 1024 * 1024:
            await update_screen(bot, uid, "Файл больше 5 МБ.", cancel_kb("menu_home"))
            return
        fobj = await bot.get_file(message.document.file_id)
        log_text = (await bot.download_file(fobj.file_path)).read().decode("utf-8", errors="replace")
    elif message.text:
        log_text = message.text
        await try_delete(message)
    else:
        await update_screen(bot, uid, "Пришли файл (.log / .txt / .sma) или текст ошибки.", cancel_kb("menu_home"))
        return

    await update_screen(bot, uid, "🔎 Анализирую с помощью ИИ...")
    res = await analyze_crash_log(log_text, use_ai=True, show_ai_error=is_bot_admin(uid))
    await db.log_usage(uid, "log_check")
    await state.clear()
    badge = "🤖 ИИ-разбор" if res["used_ai"] else "📘 База AMXX"
    await update_screen(
        bot, uid,
        f"🩺 <b>Результат ({badge})</b>\n\n🧩 Плагин: <code>{html.escape(res['plugin_name'] or 'не определён')}</code>\n"
        f"📌 Причина: {html.escape(res['summary'])}\n\n🛠 <b>Рекомендация:</b>\n{format_ai_html(res['advice'][:3000])}",
        kb_rows([[btn("🩺 Проверить ещё", "menu_crash")], [btn("🏠 Главное меню", "menu_home")]]),
    )


@router.callback_query(F.data.startswith("srv_ftplog:"))
async def cb_srv_ftplog(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not srv.get("ftp_host"):
        await call.answer("Сначала настрой FTP в «⚙️ Доступы».", show_alert=True)
        return
    await call.answer("Читаю лог по FTP...")
    ok, fname, content = await fetch_latest_error_log_ftp(srv)
    bkb = kb_rows([[btn("⬅️ К серверу", f"srv_view:{sid}")]])
    if not ok:
        await update_screen(bot, call.from_user.id, f"❌ {html.escape(content)}", bkb, call=call)
        return
    if not content.strip():
        await update_screen(bot, call.from_user.id, f"✅ На <b>{html.escape(srv['name'])}</b> файлов <code>error_*.log</code> нет.", bkb, call=call)
        return
    res = await analyze_crash_log(content, use_ai=True, show_ai_error=is_bot_admin(call.from_user.id))
    rows = []
    if res["plugin_name"]:
        sp = res["plugin_name"][:40].replace(":", "")
        rows.append([btn(f"🛑 Отключить {sp} и restart", f"displg:{sid}:{sp}")])
    rows.append([btn("⬅️ К серверу", f"srv_view:{sid}")])
    await update_screen(
        bot, call.from_user.id,
        f"🩺 <b>{html.escape(fname)}</b> ({html.escape(srv['name'])})\n🧩 <code>{html.escape(res['plugin_name'] or 'не определён')}</code>\n"
        f"📌 {html.escape(res['summary'])}\n\n🛠 {format_ai_html(res['advice'][:3000])}",
        kb_rows(rows), call=call,
    )


@router.callback_query(F.data.startswith("displg:"))
async def cb_displg(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, plg = call.data.split(":", 2)
    sid = int(sid_s)
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await call.answer("Отключаю плагин...")
    ok, msg = await disable_plugin_ftp(srv, plg)
    extra = ""
    if ok and srv.get("rcon_password"):
        r_ok, _ = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "restart")
        extra = "\n🔄 Отправлен restart по RCON." if r_ok else "\n⚠️ RCON не ответил."
    await update_screen(bot, call.from_user.id, f"{'✅' if ok else '❌'} {html.escape(msg)}{extra}", kb_rows([[btn("⬅️ К серверу", f"srv_view:{sid}")]]), call=call)


@router.callback_query(F.data == "menu_fastdl")
async def cb_menu_fastdl(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_fastdl_file)
    is_pro = await db.is_pro(call.from_user.id)
    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    await update_screen(
        bot, call.from_user.id,
        f"📦 <b>Оптимизатор FastDL</b>\n\nПришли <code>.mdl/.wav/.mp3/.bsp/.spr/.wad</code>{' или <code>.zip</code>' if is_pro else ' (.zip в PRO)'}.\nМаксимум: <b>{max_mb} МБ</b>.",
        cancel_kb("menu_home"), call=call,
    )
    await call.answer()


@router.message(BotStates.wait_fastdl_file)
async def fsm_fastdl(message: Message, state: FSMContext, bot: Bot) -> None:
    uid = message.from_user.id
    if not message.document:
        await update_screen(bot, uid, "Отправь файл как документ.", cancel_kb("menu_home"))
        return
    is_pro = await db.is_pro(uid)
    doc = message.document
    fname = doc.file_name or "file.bin"
    if fname.lower().endswith(".zip") and not is_pro:
        await update_screen(bot, uid, "🔒 Пакетный <code>.zip</code> доступен в ⚡ PRO.", cancel_kb("menu_home"))
        return
    if not is_pro and await db.count_usage_since(uid, "fastdl", 24) >= config.FREE_FASTDL_DAILY_LIMIT:
        await state.clear()
        await update_screen(bot, uid, f"⏳ Лимит Free ({config.FREE_FASTDL_DAILY_LIMIT} файлов/сутки) исчерпан.", home_kb())
        return
    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    if doc.file_size and doc.file_size > max_mb * 1048576:
        await update_screen(bot, uid, f"Файл больше {max_mb} МБ.", cancel_kb("menu_home"))
        return

    await update_screen(bot, uid, "⚙️ Обрабатываю и сжимаю для FastDL...")
    try:
        fobj = await bot.get_file(doc.file_id)
        res = await optimize_fastdl_file(fname, (await bot.download_file(fobj.file_path)).read())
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
        logger.exception("FastDL: %s", e)
        await update_screen(bot, uid, f"❌ Ошибка: {html.escape(str(e))}", cancel_kb("menu_home"))


# ==============================================================================
# 4. РАСКРУТКИ, ПАТРУЛЬ (.SMA) И АВТОДОНАТ VIP
# ==============================================================================

async def _pick_user_server(call: CallbackQuery, bot: Bot, prefix: str, title: str, open_fn) -> None:
    srvs = await db.get_user_servers(call.from_user.id)
    if not srvs:
        await update_screen(bot, call.from_user.id, f"{title}\n\nСначала добавь сервер.", kb_rows([[btn("➕ Добавить сервер", "srv_add")], [btn("🏠 Меню", "menu_home")]]), call=call)
        await call.answer()
        return
    if len(srvs) == 1:
        await open_fn(call, bot, srvs[0]["id"])
        return
    rows = [[btn(s["name"], f"{prefix}:{s['id']}")] for s in srvs] + [[btn("🏠 Меню", "menu_home")]]
    await update_screen(bot, call.from_user.id, f"{title}\nВыбери сервер:", kb_rows(rows), call=call)
    await call.answer()


async def _open_boosts(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    boosts = await db.get_server_boosts(sid, 8)
    lines = [f"🚀 <b>Раскрутки — {html.escape(srv['name'])}</b>\n"]
    if not boosts:
        lines.append("Записей пока нет.")
    else:
        for b in boosts:
            gain = max(0, int(b["peak_players"]) - int(b["players_before"]))
            lines.append(f"• <b>{html.escape(b['service_name'])}</b> ({b['cost_rub']:.0f} ₽) — {'🟢' if b['is_active'] else '🏁'} До {b['players_before']} → Пик <b>{b['peak_players']}</b> (+{gain})")
    kb = kb_rows([[btn("➕ Записать буст / VIP", f"boost_add:{sid}")], [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")]])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb, call=call)
    await call.answer()


@router.callback_query(F.data == "menu_boosts")
async def cb_menu_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _pick_user_server(call, bot, "srv_boosts", "🚀 <b>Раскрутки</b>", _open_boosts)


@router.callback_query(F.data.startswith("srv_boosts:"))
async def cb_srv_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_boosts(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("boost_add:"))
async def cb_boost_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not await db.is_pro(call.from_user.id) and sum(1 for b in await db.get_server_boosts(sid, 20) if b["is_active"]) >= 1:
        await call.answer("На Free доступен 1 активный буст. Подключи PRO!", show_alert=True)
        return
    await state.set_state(BotStates.boost_service)
    await state.update_data(sid=sid)
    await update_screen(bot, call.from_user.id, "🚀 <b>Буст (1/3)</b>\nВведи сервис и услугу (например <code>Top-MS VIP</code>):", cancel_kb(f"srv_boosts:{sid}"), call=call)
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
    data = await state.get_data()
    sid = data["sid"]
    await try_delete(message)
    try:
        hrs = int((message.text or "").strip())
        if hrs <= 0:
            raise ValueError
    except ValueError:
        await update_screen(bot, message.from_user.id, "Введи целое число часов:", cancel_kb(f"srv_boosts:{sid}"))
        return
    await state.clear()
    srv = await db.get_server(sid)
    if not srv:
        return
    a2s_r = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    pb = a2s_r["human_players"] if a2s_r["online"] else int(srv["last_players"] or 0)
    await db.add_boost(sid, message.from_user.id, data["service_name"], data["cost_rub"], hrs, pb)
    await update_screen(bot, message.from_user.id, f"✅ Раскрутка <b>{html.escape(data['service_name'])}</b> записана! Старт: <b>{pb}</b>.", kb_rows([[btn("🚀 К раскруткам", f"srv_boosts:{sid}")], [btn("🏠 Меню", "menu_home")]]))


def _amxx_cfg(srv: Dict[str, Any]) -> str:
    cid = str(srv["admin_chat_id"]) if srv.get("admin_chat_id") else "-100ID_АДМИН_ЧАТА"
    return f'tg_api_url "{config.PATROL_PROXY_URL}"\ntg_admin_chat_id "{cid}"\ntg_server_id "{srv["id"]}"\ntg_bridge_token "{srv["bridge_token"]}"\ntg_report_cooldown "60"\ntg_abuse_limit "3"\ntg_notify_admin_connect "1"'


async def _open_patrol(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ci = f"<code>{srv['admin_chat_id']}</code> ✅" if srv.get("admin_chat_id") else f"не привязан (в группе напиши <code>/bind_chat {sid}</code>)"
    kb = kb_rows([[btn("📥 Скачать tg_patrol_bridge.sma", f"dl_sma:{sid}")], [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")]])
    await update_screen(bot, call.from_user.id, f"🛡 <b>Патруль — {html.escape(srv['name'])}</b>\n💬 Чат админов: {ci}\n\nВставь в <code>amxx.cfg</code>:\n<pre>{html.escape(_amxx_cfg(srv))}</pre>", kb, call=call)
    await call.answer()


@router.callback_query(F.data == "menu_patrol")
async def cb_menu_patrol(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _pick_user_server(call, bot, "srv_patrol", "🛡 <b>Патруль (.sma)</b>", _open_patrol)


@router.callback_query(F.data.startswith("srv_patrol:"))
async def cb_srv_patrol(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_patrol(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("dl_sma:"))
async def cb_dl_sma(call: CallbackQuery, bot: Bot) -> None:
    srv = await db.get_server(int(call.data.split(":")[1]))
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    path = next((p for p in (config.PATROL_SMA_PATH, "tg_patrol_bridge.sma") if os.path.exists(p)), None)
    if not path:
        await call.answer("Файл tg_patrol_bridge.sma не найден на хостинге.", show_alert=True)
        return
    await call.answer("Отправляю...")
    await bot.send_document(call.from_user.id, FSInputFile(path, filename="tg_patrol_bridge.sma"), caption=f"📥 <b>{html.escape(srv['name'])}</b>\n<pre>{html.escape(_amxx_cfg(srv))}</pre>")


@router.message(Command("bind_chat"))
async def cmd_bind_chat(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: <code>/bind_chat ID_СЕРВЕРА</code>")
        return
    sid = int(command.args.strip())
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != message.from_user.id:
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
    srv = await db.get_server(sid)
    if not srv or (call.from_user.id != srv["owner_id"] and call.message.chat.id != srv.get("admin_chat_id")):
        await call.answer("Нет прав.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Задай RCON в настройках сервера.", show_alert=True)
        return
    cmd = {"kick": f'amx_kick "{target}" "Telegram Patrol"', "ban1d": f'amx_ban 1440 "{target}" "Telegram Patrol"', "banperm": f'amx_ban 0 "{target}" "Telegram Patrol"'}.get(act)
    if not cmd:
        return
    ok, resp = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    if ok:
        await call.answer("Выполнено!", show_alert=True)
        await call.message.reply(f"🛡 <b>{html.escape(call.from_user.full_name)}</b> → <code>{act}</code> для <code>{html.escape(target)}</code>.")
    else:
        await call.answer(f"Ошибка RCON: {resp[:150]}", show_alert=True)


async def _open_vip(call: CallbackQuery, bot: Bot, sid: int) -> None:
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    me = await bot.get_me()
    prods = await db.get_server_products(sid)
    lines = [f"💎 <b>Автодонат VIP — {html.escape(srv['name'])}</b>\n🔗 <code>https://t.me/{me.username}?start=shop_{sid}</code>\n"]
    rows = []
    for p in prods:
        lines.append(f"• <b>{html.escape(p['title'])}</b> ({p['flags']}, {p['days']} дн.) — <b>{p['price_stars']} ⭐</b>")
        rows.append([btn(f"🗑 Удалить «{p['title']}»", f"vip_del:{sid}:{p['id']}")])
    if not prods:
        lines.append("Товаров пока нет.")
    rows += [[btn("➕ Добавить привилегию", f"vip_add:{sid}")], [btn("⬅️ К серверу", f"srv_view:{sid}"), btn("🏠 Меню", "menu_home")]]
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data == "menu_vip")
async def cb_menu_vip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _pick_user_server(call, bot, "srv_vip", "💎 <b>Автодонат VIP</b>", _open_vip)


@router.callback_query(F.data.startswith("srv_vip:"))
async def cb_srv_vip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_vip(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("vip_del:"))
async def cb_vip_del(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, pid_s = call.data.split(":")
    sid = int(sid_s)
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.delete_vip_product(int(pid_s), sid)
    await _open_vip(call, bot, sid)


@router.callback_query(F.data.startswith("vip_add:"))
async def cb_vip_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if not await db.is_pro(call.from_user.id):
        await call.answer("Автодонат VIP доступен в ⚡ PRO!", show_alert=True)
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
    data = await state.get_data()
    sid = data["sid"]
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
    await db.add_vip_product(sid, data["title"], data["flags"], data["days"], st * 2, st, m)
    await update_screen(bot, message.from_user.id, f"✅ Привилегия <b>{html.escape(data['title'])}</b> добавлена ({m.upper()}).", kb_rows([[btn("💎 К магазину VIP", f"srv_vip:{sid}")], [btn("🏠 Меню", "menu_home")]]))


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
# 5. ПУБЛИЧНЫЙ МОНИТОРИНГ СЕРВЕРОВ (ТОП, БУСТ ПО КРУГУ, VIP, ГОЛОСОВАНИЕ)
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
        "🌐 <b>Мониторинг серверов CS 1.6</b>\n",
        f"Каталог: <b>{st['public_cnt']}</b> | ТОП: <b>{st['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b> | Буст: <b>{st['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b> | VIP: <b>{st['vip_cnt']}</b>\n",
    ]
    fp = [f"Раздел: <b>{{'all':'Все','top':'ТОП','boost':'Буст','vip':'VIP'}}[f['tab']]</b>"]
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
    rows.append([btn("📢 Мои в мониторинге", "mon_mine"), btn("ℹ️ ТОП / Буст", "mon_topinfo")])
    if is_bot_admin(uid):
        rows.append([btn("🛠 Модерация каталога", "mon_adm")])
    rows.append([btn("🏠 Главное меню", "menu_home")])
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
    text = (
        f"🖥 <b>{html.escape(s['name'])}</b>\n🎮 Мод: <b>{html.escape(s['mod_type'])}</b> | {'🟢 Онлайн' if s['is_online'] else '🔴 Оффлайн'}\n"
        f"🔗 <code>connect {s['ip']}:{s['port']}</code>\n🗺 Карта: <code>{html.escape(s['last_map'] or '—')}</code>\n"
        f"👥 Живых: <b>{s['last_players']}/{s['last_max_players']}</b> | 24ч: ср. <b>{st24['avg_players']:.1f}</b> / пик <b>{st24['peak_players']}</b>\n"
        f"👍 Голосов: <b>{s['votes_total']}</b>"
        + ("\n" + "\n".join(tags) if tags else "")
        + (f"\n\n📝 {html.escape(s['description'])}" if s.get("description") else "")
    )
    rows = [
        [btn("🔄 Обновить", f"mon_ref:{sid}"), btn("👥 Игроки", f"mon_pl:{sid}")],
        [btn("👍 Голосовать", f"mon_vote:{sid}"), btn("🚀 Продвинуть", f"mon_promo:{sid}")],
    ]
    if int(s["owner_id"]) == uid:
        rows.append([btn("⚙️ Настройки карточки", f"mon_manage:{sid}")])
    if is_bot_admin(uid):
        rows.append([btn("✅ Разблокировать" if s.get("is_banned") else "🚫 Скрыть / Забанить", f"mon_ban:{sid}")])
    rows.append([btn("⬅️ К каталогу", "menu_mon"), btn("🏠 Меню", "menu_home")])
    return text, kb_rows(rows)


async def _render_mon_manage(s: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    sid = int(s["id"])
    vis = "🚫 Заблокирован" if s["is_banned"] else ("🌐 Опубликован" if s["is_public"] else "🔒 Скрыт")
    text = f"⚙️ <b>Мониторинг — {html.escape(s['name'])}</b>\n<code>{s['ip']}:{s['port']}</code>\n\n• Статус: <b>{vis}</b>\n• Мод: <b>{html.escape(s['mod_type'])}</b>\n• Описание: {html.escape(s['description']) if s['description'] else 'не задано'}\n• Голосов: <b>{s['votes_total']}</b>"
    rows = []
    if not s["is_banned"]:
        rows.append([btn("🙈 Скрыть из каталога", f"mon_pub:{sid}:0") if s["is_public"] else btn("🌐 Опубликовать в каталоге", f"mon_pub:{sid}:1")])
        rows.append([btn("🎮 Выбрать мод", f"mon_smod:{sid}"), btn("📝 Описание", f"mon_desc:{sid}")])
        rows.append([btn("🚀 ТОП / Буст / VIP", f"mon_promo:{sid}"), btn("👁 Карточка", f"mon_srv:{sid}")])
    rows.append([btn("⬅️ Мои в каталоге", "mon_mine"), btn("🌐 Каталог", "menu_mon")])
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


@router.callback_query(F.data.startswith("mon_tab:"))
async def cb_mon_tab(call: CallbackQuery, bot: Bot) -> None:
    tab = call.data.split(":", 1)[1]
    f = _mflt(call.from_user.id)
    f["tab"] = tab if tab in {"all", "top", "boost", "vip"} else "all"
    f["page"] = 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_page:"))
async def cb_mon_page(call: CallbackQuery, bot: Bot) -> None:
    f = _mflt(call.from_user.id)
    f["page"] = int(call.data.split(":", 1)[1]) if call.data.split(":", 1)[1].isdigit() else 1
    text, kb = await _render_catalog(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "mon_modmenu")
async def cb_mon_modmenu(call: CallbackQuery, bot: Bot) -> None:
    rows = [[btn("Все моды", "mon_mod:all")]]
    for i in range(0, len(config.MON_MODS), 2):
        rows.append([btn(config.MON_MODS[j], f"mon_mod:{j}") for j in range(i, min(i + 2, len(config.MON_MODS)))])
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
    f["search"] = (message.text or "").strip()[:40]
    f["page"] = 1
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
        await call.answer("Подожди несколько секунд перед обновлением.", show_alert=True)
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


@router.callback_query(F.data == "mon_mine")
async def cb_mon_mine(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    srvs = await db.get_user_servers(call.from_user.id)
    if not srvs:
        await update_screen(bot, call.from_user.id, "📢 Сначала добавь сервер.", kb_rows([[btn("➕ Добавить сервер", "srv_add")], [btn("⬅️ К каталогу", "menu_mon")]]), call=call)
        await call.answer()
        return
    lines, rows = ["📢 <b>Мои серверы в мониторинге</b>\n"], []
    for s in srvs:
        pub = await mon_db.get_public_server(s["id"])
        st = "🚫 Блок" if (pub and pub["is_banned"]) else (f"🌐 В каталоге ({_mbadge(pub)})" if (pub and pub["is_public"]) else "🔒 Скрыт")
        lines.append(f"• <b>{html.escape(s['name'])}</b> — {st}")
        rows.append([btn(f"⚙️ {s['name']}", f"mon_manage:{s['id']}")])
    rows.append([btn("⬅️ К каталогу", "menu_mon"), btn("🏠 Меню", "menu_home")])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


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
    s = await mon_db.get_public_server(sid)
    if not s or int(s["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = [[btn(config.MON_MODS[j], f"mon_setm:{sid}:{j}") for j in range(i, min(i + 2, len(config.MON_MODS)))] for i in range(0, len(config.MON_MODS), 2)]
    rows.append([btn("⬅️ Назад", f"mon_manage:{sid}")])
    await update_screen(bot, call.from_user.id, f"🎮 Выбери мод для <b>{html.escape(s['name'])}</b>:", kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_setm:"))
async def cb_mon_setm(call: CallbackQuery, bot: Bot) -> None:
    _, sid_s, idx_s = call.data.split(":")
    sid, idx = int(sid_s), int(idx_s)
    s = await mon_db.get_public_server(sid)
    if not s or int(s["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    if 0 <= idx < len(config.MON_MODS):
        await mon_db.set_listing_mod(sid, config.MON_MODS[idx])
    text, kb = await _render_mon_manage(await mon_db.get_public_server(sid))
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer("Мод обновлён!")


@router.callback_query(F.data.startswith("mon_desc:"))
async def cb_mon_desc(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not s or int(s["owner_id"]) != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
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
    lines.append(
        f"\n🚀 <b>Буст по кругу ({config.MON_BOOST_MAX_SLOTS} мест):</b> покупка ставит сервер на #1. "
        "При вытеснении с последнего места списывается 1 круг; если круги остались, сервер возвращается на #1 при ротации.\n"
        "💎 <b>VIP:</b> выделение выше обычных серверов."
    )
    rows = [[btn("🔔 Уведомить о свободном ТОПе", "mon_wl_top")]] if not info["free_slots"] else []
    rows.append([btn("📢 Мои серверы", "mon_mine"), btn("⬅️ К каталогу", "menu_mon")])
    await update_screen(bot, call.from_user.id, "\n".join(lines), kb_rows(rows), call=call)
    await call.answer()


@router.callback_query(F.data == "mon_wl_top")
async def cb_mon_wl(call: CallbackQuery) -> None:
    await mon_db.subscribe_top_waitlist(call.from_user.id)
    await call.answer("Подписка оформлена! Уведомлю, как освободится ТОП.", show_alert=True)


@router.callback_query(F.data.startswith("mon_promo:"))
async def cb_mon_promo(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":", 1)[1])
    s = await mon_db.get_public_server(sid)
    if not s or not _can_promo(s, call.from_user.id):
        await call.answer("Недоступно.", show_alert=True)
        return
    t_s = f"#{s['top_slot']} до {format_utc_dt(s['top_until'])}" if s.get("is_top") else "нет"
    b_s = f"#{s['boost_pos']} (кр.: {s['boost_rounds']})" if s.get("is_boost") else (f"резерв #{s['reserve_pos']} (кр.: {s['boost_rounds']})" if s.get("reserve_pos") else "нет")
    v_s = f"до {format_utc_dt(s['vip_until'])}" if s.get("is_vip") else "нет"
    rows = [[btn(f"{ {'boost':'🚀','top':'🥇','vip':'💎'}[p['type']] } {p['title']} — {p['rub']} ₽ / {p['stars']} ⭐", f"mon_buy:{sid}:{c}")] for c, p in config.MON_PACKAGES.items()]
    rows.append([btn("⬅️ К карточке", f"mon_srv:{sid}"), btn("🌐 Каталог", "menu_mon")])
    await update_screen(bot, call.from_user.id, f"🚀 <b>Продвижение — {html.escape(s['name'])}</b>\n• ТОП: <b>{t_s}</b>\n• Буст: <b>{b_s}</b>\n• VIP: <b>{v_s}</b>", kb_rows(rows), call=call)
    await call.answer()


async def _top_free_check(s: Dict[str, Any], pack: Dict[str, Any]) -> Tuple[bool, str]:
    if pack["type"] != "top" or s.get("is_top"):
        return True, ""
    info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
    if info["free_slots"]:
        return True, ""
    return False, f"Все слоты ТОП заняты. Ближайшее освобождение: <b>{format_utc_dt(info.get('earliest_until'))}</b>."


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
        await update_screen(bot, call.from_user.id, f"🥇 {msg_t}", kb_rows([[btn("🔔 Уведомить о слоте", "mon_wl_top")], [btn("⬅️ Назад", f"mon_promo:{sid}")]]), call=call)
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
            f"💳 <b>Заказ #{oid} по СБП</b>\n• Услуга: <b>{html.escape(pack['title'])}</b> ({html.escape(s['name'])})\n"
            f"• Сумма: <b>{pack['rub']} ₽</b>\n• СБП: <code>{html.escape(config.SBP_PHONE)}</code> ({html.escape(config.SBP_BANK)}, {html.escape(config.SBP_RECIPIENT)})\n\n📸 Отправь скриншот чека или PDF.",
            cancel_kb(f"mon_cancel:{oid}:{sid}"), call=call,
        )
    elif meth == "str":
        await call.message.answer_invoice(
            title=f"{pack['title']} — {s['name'][:25]}",
            description=f"Продвижение {s['ip']}:{s['port']} (заказ #{oid})",
            payload=f"mon|{oid}", currency="XTR", provider_token="",
            prices=[LabeledPrice(label=pack["title"], amount=int(pack["stars"]))],
        )
    elif meth == "cry":
        inv = await create_cryptobot_invoice(float(pack["usd"]), f"{pack['title']} (#{oid})", f"mon|{oid}")
        if not inv:
            await mon_db.update_order_status(oid, "cancelled", "Ошибка CryptoBot")
            await call.answer("Ошибка создания счёта CryptoBot.", show_alert=True)
            return
        kb = kb_rows([[btn("💳 Оплатить", url=inv["bot_invoice_url"])], [btn("🔄 Проверить оплату", f"mon_chk:{oid}:{inv['invoice_id']}")], [btn("❌ Отмена", f"mon_cancel:{oid}:{sid}")]])
        await update_screen(bot, uid, f"🪙 Заказ <b>#{oid}</b> на <b>{pack['usd']} USDT</b> создан.", kb, call=call)
    await call.answer()


@router.callback_query(F.data.startswith("mon_cancel:"))
async def cb_mon_cancel(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    _, oid_s, sid_s = call.data.split(":")
    o = await mon_db.get_order(int(oid_s))
    if o and int(o["buyer_id"]) == call.from_user.id and o["status"] == "pending":
        await mon_db.update_order_status(int(oid_s), "cancelled", "Отменён")
    await call.answer("Заказ отменён.")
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
    cap = f"💳 <b>СБП мониторинг (заказ #{oid})</b>\n• {html.escape(pack['title'] if pack else o['pack_code'])} ({o['amount_rub']} ₽)\n• Сервер: <b>{html.escape(s['name']) if s else o['server_id']}</b>\n• От: <b>{html.escape(u.full_name)}</b> (<code>{u.id}</code>)"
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
    await mon_db.update_order_status(oid, "rejected", "Отклонён админом")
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


@router.callback_query(F.data == "mon_adm")
async def cb_mon_adm(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    st = await mon_db.get_monitoring_stats()
    text = f"🛠 <b>Модерация каталога</b>\n• В каталоге: <b>{st['public_cnt']}</b> | ТОП: <b>{st['top_cnt']}/{config.MON_TOP_MAX_SLOTS}</b>\n• Буст: <b>{st['boost_cnt']}/{config.MON_BOOST_MAX_SLOTS}</b> (резерв: {st['reserve_cnt']}) | VIP: <b>{st['vip_cnt']}</b>\n• Скрыто/блок: <b>{st['banned_cnt']}</b>"
    await update_screen(bot, call.from_user.id, text, kb_rows([[btn("📜 Журнал ТОП / Буст", "mon_hist")], [btn("⬅️ К каталогу", "menu_mon")]]), call=call)
    await call.answer()


@router.callback_query(F.data == "mon_hist")
async def cb_mon_hist(call: CallbackQuery, bot: Bot) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    rows_h = await mon_db.get_recent_history(12)
    body = "\n".join(f"• <code>{str(h['created_at'])[5:16].replace('T', ' ')}</code> <b>{html.escape(h['name'])}</b> — {html.escape(h['note'])}" for h in rows_h) if rows_h else "Журнал пуст."
    await update_screen(bot, call.from_user.id, f"📜 <b>События мониторинга</b>\n\n{body}", kb_rows([[btn("⬅️ К модерации", "mon_adm")]]), call=call)
    await call.answer()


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


# ==============================================================================
# 6. PRO, ОПЛАТЫ (STARS / СБП / CRYPTOBOT), АДМИНКА И СТАРЫЕ КНОПКИ
# ==============================================================================

@router.callback_query(F.data == "menu_pro")
async def cb_menu_pro(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await render_pro_screen(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "buy_pro_sbp")
async def cb_pro_sbp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_sbp_receipt)
    await update_screen(
        bot, call.from_user.id,
        f"💳 <b>PRO по СБП ({config.PRO_DAYS} дн.)</b>\n• Сумма: <b>{config.PRO_PRICE_RUB} ₽</b>\n"
        f"• СБП: <code>{html.escape(config.SBP_PHONE)}</code> ({html.escape(config.SBP_BANK)}, {html.escape(config.SBP_RECIPIENT)})\n\n📸 Пришли скриншот чека или PDF.",
        cancel_kb("menu_pro"), call=call,
    )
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
    await update_screen(bot, u.id, "✅ Чек отправлен на проверку! После подтверждения придёт уведомление.", home_kb())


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
    await call.message.reply(f"✅ Пользователю <code>{uid}</code> выдан PRO до <b>{dt}</b>.")
    await safe_send_message(bot, uid, f"🎉 <b>Оплата по СБП подтверждена!</b> PRO активен до <b>{dt}</b>.")
    await call.answer("Активировано!")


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
        title=f"PRO на {config.PRO_DAYS} дней", description="Все функции PRO-тарифа.",
        payload=f"pro|{call.from_user.id}|{config.PRO_DAYS}", currency="XTR", provider_token="",
        prices=[LabeledPrice(label=f"PRO ({config.PRO_DAYS} дн.)", amount=config.PRO_PRICE_STARS)],
    )
    await call.answer()


@router.callback_query(F.data == "buy_pro_crypto")
async def cb_pro_crypto(call: CallbackQuery, bot: Bot) -> None:
    inv = await create_cryptobot_invoice(config.PRO_PRICE_USD, f"PRO ({config.PRO_DAYS} дн.)", f"pro|{call.from_user.id}")
    if not inv:
        await call.answer("Ошибка CryptoBot.", show_alert=True)
        return
    kb = kb_rows([[btn("💳 Оплатить", url=inv["bot_invoice_url"])], [btn("🔄 Проверить", f"chk_crypto:{inv['invoice_id']}")], [btn("⬅️ Назад", "menu_pro")]])
    await update_screen(bot, call.from_user.id, f"🪙 Счёт на <b>{config.PRO_PRICE_USD} USDT</b> создан:", kb, call=call)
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
        await message.answer(f"🎉 Спасибо! Тариф ⚡ <b>PRO</b> активен до <b>{dt}</b>.", reply_markup=home_kb())
        return
    if payload.startswith("vip|"):
        parts = payload.split("|")
        prod = await db.get_vip_product(int(parts[1]))
        if not prod:
            return
        srv = await db.get_server(prod["server_id"])
        if not srv:
            return
        auth, pw = parts[2], (parts[3] if len(parts) > 3 else "")
        await db.add_vip_sale(prod["id"], srv["id"], message.from_user.id, auth, pw, prod["flags"], prod["days"])
        ok, dmsg = await deliver_vip_to_server(srv, auth, pw, prod["flags"], prod["days"], prod["delivery_method"])
        hint = f"\n🔑 <code>setinfo _pw {html.escape(pw)}</code>" if pw else ""
        await message.answer(
            f"🎉 <b>«{html.escape(prod['title'])}» выдана!</b>\n🖥 {html.escape(srv['name'])} (<code>{srv['ip']}:{srv['port']}</code>)\n👤 <code>{html.escape(auth)}</code>{hint}\n<i>{html.escape(dmsg)}</i>"
            if ok else "✅ Оплата прошла! Владелец уведомлён и выдаст права вручную."
        )
        await safe_send_message(bot, srv["owner_id"], f"💰 <b>Продажа VIP ({html.escape(srv['name'])})</b>: {html.escape(prod['title'])} ({prod['price_stars']} ⭐) → <code>{html.escape(auth)}</code> ({html.escape(dmsg)})")


async def _render_admin() -> Tuple[str, InlineKeyboardMarkup]:
    st = await db.get_bot_stats()
    mst = await mon_db.get_monitoring_stats()
    text = (
        f"🛠 <b>Админ-панель</b>\n\n👤 Пользователей: <b>{st['users']}</b> (PRO: <b>{st['pro_users']}</b>)\n"
        f"🖥 Серверов: <b>{st['servers']}</b> (в каталоге: <b>{mst['public_cnt']}</b>, ТОП: {mst['top_cnt']}, Буст: {mst['boost_cnt']})\n"
        f"🚀 Раскруток: <b>{st['active_boosts']}</b> | 💎 VIP-продаж: <b>{st['vip_sales']}</b> | 🩺 Крашей: <b>{st['crashes']}</b>"
    )
    kb = kb_rows([
        [btn("💾 Скачать бэкап SQLite (.db)", "adm_backup")],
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
    await call.answer("Отправляю бэкап...")
    await bot.send_document(call.from_user.id, FSInputFile(config.DB_PATH), caption=f"💾 Бэкап <code>{config.DB_PATH}</code> ({datetime.now().strftime('%d.%m.%Y %H:%M')})")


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
    await safe_send_message(bot, int(p[0]), f"🎁 Тебе выдан ⚡ <b>PRO</b> до <b>{dt}</b>!")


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
    sent = sum([1 for u in uids if await safe_send_message(bot, u, msg_txt)])
    text, kb = await _render_admin()
    await update_screen(bot, message.from_user.id, f"📢 Доставлено <b>{sent}/{len(uids)}</b>.\n\n{text}", kb)


LEGACY_BTNS = {"🖥 Мои серверы", "🩺 Доктор крашей", "📦 FastDL Оптимизатор", "🚀 Раскрутки", "💎 Автодонат VIP", "⚡ PRO / Безопасность"}


@router.message(F.text.in_(LEGACY_BTNS))
async def on_legacy_btn(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    uid = message.from_user.id
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)
    text, kb = await render_main_menu(uid)
    await update_screen(bot, uid, text, kb)


# ==============================================================================
# ТОЧКА ВХОДА
# ==============================================================================

async def setup_bot_commands(bot: Bot) -> None:
    base = [BotCommand(command="menu", description="Открыть главное меню"), BotCommand(command="start", description="Перезапустить бота")]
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


async def main() -> None:
    await db.init()
    await mon_db.init()
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await setup_bot_commands(bot)

    sched = MonitorScheduler(bot, db)
    mon_hk = MonitoringHousekeeper(bot, mon_db, interval_sec=config.MON_CHECK_INTERVAL_SEC)
    sched.start()
    mon_hk.start()
    try:
        logger.info("Бот запущен и готов к работе.")
        await dp.start_polling(bot)
    finally:
        await mon_hk.stop()
        await sched.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())