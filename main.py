import asyncio
import html
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, Optional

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
from cs_engine import (
    analyze_crash_log,
    deliver_vip_to_server,
    disable_plugin_ftp,
    fetch_latest_error_log_ftp,
    optimize_fastdl_file,
    query_server_a2s,
    send_hl1_rcon,
    vault,
)
from database import Database
from scheduler import MonitorScheduler, safe_send_message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cs_pilot")

db = Database(config.DB_PATH)
router = Router()

# Хранит ID последнего сообщения-меню для каждого пользователя (чтобы не засорять чат)
last_menu_msg: Dict[int, int] = {}


# ==============================================================================
# FSM СОСТОЯНИЯ
# ==============================================================================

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


# ==============================================================================
# УТИЛИТЫ ЧИСТОГО ИНТЕРФЕЙСА (ОДНО ОКНО) И КЛАВИАТУРЫ
# ==============================================================================

def is_bot_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


def format_ai_html(text: str) -> str:
    """Преобразует остатки Markdown от ИИ в безопасный HTML для Telegram."""
    blocks: list[str] = []

    def _save_block(match: re.Match) -> str:
        code = html.escape(match.group(1).strip("\n"))
        blocks.append(f"<pre>{code}</pre>")
        return f"@@CODEBLOCK{len(blocks) - 1}@@"

    tmp = re.sub(r"```(?:\w+)?\n?(.*?)```", _save_block, text, flags=re.DOTALL)
    safe = html.escape(tmp)
    safe = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", safe)
    safe = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", safe)
    for idx, block_html in enumerate(blocks):
        safe = safe.replace(f"@@CODEBLOCK{idx}@@", block_html)
    return safe


async def try_delete(message: Optional[Message]) -> None:
    if not message:
        return
    try:
        await message.delete()
    except Exception:
        pass


async def remove_legacy_reply_kb(bot: Bot, chat_id: int) -> None:
    """Удаляет старую нижнюю клавиатуру, если она осталась в кэше Telegram."""
    try:
        tmp = await bot.send_message(chat_id, "⏳", reply_markup=ReplyKeyboardRemove())
        await tmp.delete()
    except Exception:
        pass


async def update_screen(
    bot: Bot,
    user_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    call: Optional[CallbackQuery] = None,
) -> Optional[Message]:
    """Показывает и обновляет единое окно меню вместо создания новых сообщений."""
    if call and call.message:
        try:
            msg = await call.message.edit_text(text, reply_markup=reply_markup)
            last_menu_msg[user_id] = msg.message_id
            return msg
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                last_menu_msg[user_id] = call.message.message_id
                return call.message
        except Exception:
            pass

    prev_id = last_menu_msg.get(user_id)
    if prev_id:
        try:
            msg = await bot.edit_message_text(
                chat_id=user_id,
                message_id=prev_id,
                text=text,
                reply_markup=reply_markup,
            )
            return msg
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return None
        except Exception:
            pass
        try:
            await bot.delete_message(chat_id=user_id, message_id=prev_id)
        except Exception:
            pass

    msg = await bot.send_message(chat_id=user_id, text=text, reply_markup=reply_markup)
    last_menu_msg[user_id] = msg.message_id
    return msg


def home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")]]
    )


def cancel_kb(back_cb: str = "menu_home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=back_cb)]]
    )


def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🖥 Мои серверы", callback_data="menu_servers")],
        [
            InlineKeyboardButton(text="🩺 Доктор крашей", callback_data="menu_crash"),
            InlineKeyboardButton(text="📦 FastDL", callback_data="menu_fastdl"),
        ],
        [
            InlineKeyboardButton(text="🚀 Раскрутки", callback_data="menu_boosts"),
            InlineKeyboardButton(text="💎 Автодонат VIP", callback_data="menu_vip"),
        ],
        [
            InlineKeyboardButton(text="🛡 Патруль (.sma)", callback_data="menu_patrol"),
            InlineKeyboardButton(text="⚡ PRO и оплата", callback_data="menu_pro"),
        ],
        [InlineKeyboardButton(text="ℹ️ О боте и безопасности", callback_data="menu_help")],
    ]
    if is_bot_admin(user_id):
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="menu_admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def server_card_kb(srv: Dict[str, Any]) -> InlineKeyboardMarkup:
    sid = srv["id"]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"srv_view:{sid}"),
                InlineKeyboardButton(text="👥 Игроки", callback_data=f"srv_players:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🩺 Логи FTP", callback_data=f"srv_ftplog:{sid}"),
                InlineKeyboardButton(text="⌨️ RCON", callback_data=f"srv_rcon:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🚀 Раскрутки", callback_data=f"srv_boosts:{sid}"),
                InlineKeyboardButton(text="💎 VIP", callback_data=f"srv_vip:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🛡 Патруль (.sma)", callback_data=f"srv_patrol:{sid}"),
                InlineKeyboardButton(text="⚙️ Доступы", callback_data=f"srv_sec:{sid}"),
            ],
            [
                InlineKeyboardButton(text="⬅️ К серверам", callback_data="menu_servers"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
            ],
        ]
    )


async def render_main_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    servers = await db.get_user_servers(user_id)
    is_pro = await db.is_pro(user_id)
    limit = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT
    plan = "⚡ PRO" if is_pro else "🆓 Free"
    online_cnt = sum(1 for s in servers if s.get("is_online"))

    text = (
        "🎮 <b>CS 1.6 Control — Главное меню</b>\n\n"
        f"Тариф: <b>{plan}</b>  |  Серверы: <b>{len(servers)}/{limit}</b> (онлайн: {online_cnt})\n\n"
        "Все разделы собраны в одном месте — выбери действие ниже:"
    )
    return text, main_menu_kb(user_id)


# ==============================================================================
# CRYPTOBOT HELPER (ОПЦИОНАЛЬНО)
# ==============================================================================

async def create_cryptobot_invoice(amount_usd: float, description: str, payload: str) -> Optional[Dict[str, Any]]:
    if not config.CRYPTOBOT_TOKEN:
        return None
    url = "https://pay.crypt.bot/api/createInvoice"
    headers = {"Crypto-Pay-API-Token": config.CRYPTOBOT_TOKEN}
    body = {
        "currency_type": "fiat",
        "fiat": "USD",
        "amount": str(amount_usd),
        "description": description,
        "payload": payload,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(url, headers=headers, json=body) as resp:
                data = await resp.json()
                if data.get("ok"):
                    return data["result"]
    except Exception as e:
        logger.warning("CryptoBot createInvoice error: %s", e)
    return None


async def check_cryptobot_invoice(invoice_id: int) -> str:
    if not config.CRYPTOBOT_TOKEN:
        return "error"
    url = "https://pay.crypt.bot/api/getInvoices"
    headers = {"Crypto-Pay-API-Token": config.CRYPTOBOT_TOKEN}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url, headers=headers, params={"invoice_ids": str(invoice_id)}) as resp:
                data = await resp.json()
                if data.get("ok") and data["result"]["items"]:
                    return data["result"]["items"][0]["status"]
    except Exception as e:
        logger.warning("CryptoBot getInvoices error: %s", e)
    return "error"


# ==============================================================================
# СТАРТ, ГЛАВНОЕ МЕНЮ И ПОМОЩЬ
# ==============================================================================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    user = message.from_user
    await db.upsert_user(user.id, user.username, user.full_name)
    await remove_legacy_reply_kb(bot, message.chat.id)
    await try_delete(message)

    if command.args and command.args.startswith("shop_"):
        try:
            server_id = int(command.args.split("_", 1)[1])
            await show_public_vip_shop(message, server_id)
            return
        except ValueError:
            pass

    text, kb = await render_main_menu(user.id)
    await update_screen(bot, user.id, text, kb)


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
        "<b>Работает сразу (без паролей):</b>\n"
        "• 📡 Мониторинг 24/7 (уведомления о падении и обвале онлайна)\n"
        "• 🩺 Доктор крашей (ИИ-разбор <code>error_*.log</code> и <code>.sma</code>)\n"
        "• 📦 Оптимизатор FastDL (<code>.wav</code> → 22kHz mono, проверка <code>.mdl</code>, <code>.bz2</code>)\n"
        "• 🚀 Трекер раскруток (прирост онлайна и цена за игрока)\n\n"
        "<b>Дополнительно (по желанию):</b>\n"
        "• 🛡 Патруль — <code>/report</code> в чат админов через открытый <code>.sma</code> плагин\n"
        "• 💎 Автодонат VIP — продажа привилегий и напоминания за 48 ч.\n\n"
        "<b>Безопасность доступов:</b>\n"
        "• <b>Уровень 0:</b> только публичный <code>IP:PORT</code>.\n"
        "• <b>Уровень 1:</b> Read-Only FTP на папку <code>logs</code>.\n"
        "• <b>Уровень 2:</b> RCON/MySQL шифруются (Fernet AES) и стираются в 1 клик."
    )
    await update_screen(bot, call.from_user.id, text, home_kb(), call=call)
    await call.answer()
	
	async def render_servers_list(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    servers = await db.get_user_servers(user_id)
    is_pro = await db.is_pro(user_id)
    limit = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT

    rows = []
    for s in servers:
        icon = "🟢" if s["is_online"] else "🔴"
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} {s['name']} ({s['last_players']}/{s['last_max_players']})",
                callback_data=f"srv_view:{s['id']}",
            )
        ])

    rows.append([InlineKeyboardButton(text="➕ Добавить сервер (IP:PORT)", callback_data="srv_add")])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])

    text = (
        f"🖥 <b>Мои серверы ({len(servers)}/{limit})</b>\n"
        f"Тариф: <b>{'⚡ PRO' if is_pro else '🆓 Free'}</b>\n\n"
        "Выбери сервер для управления или добавь новый:"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def render_server_card(srv: Dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    sid = srv["id"]
    res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
    stats_24 = await db.get_online_stats_24h(sid)

    if res["online"]:
        await db.update_server_field(
            sid,
            is_online=1,
            last_players=res["human_players"],
            last_max_players=res["max_players"],
            last_map=res["map"],
        )
        status_str = (
            f"🟢 <b>Онлайн</b>\n"
            f"🗺 Карта: <code>{html.escape(res['map'])}</code>\n"
            f"👥 Живых игроков: <b>{res['human_players']}/{res['max_players']}</b> (ботов: {res['bots']})"
        )
    else:
        await db.update_server_field(sid, is_online=0)
        status_str = "🔴 <b>Оффлайн / не отвечает</b>"

    rcon_st = "✅" if srv.get("rcon_password") else "➖"
    ftp_st = "✅" if srv.get("ftp_host") else "➖"
    sql_st = "✅" if srv.get("mysql_host") else "➖"
    chat_st = "✅" if srv.get("admin_chat_id") else "➖"

    text = (
        f"🖥 <b>{html.escape(srv['name'])}</b>\n"
        f"🌐 <code>{srv['ip']}:{srv['port']}</code>\n\n"
        f"{status_str}\n\n"
        f"📊 <b>За 24 часа:</b> средний <b>{stats_24['avg_players']:.1f}</b> | пик <b>{stats_24['peak_players']}</b>\n"
        f"🔐 <b>Доступы:</b> RCON {rcon_st} | FTP {ftp_st} | MySQL {sql_st} | Чат {chat_st}"
    )
    return text, server_card_kb(srv)


@router.callback_query(F.data.in_({"menu_servers", "srv_list"}))
async def cb_menu_servers(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text, kb = await render_servers_list(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)
    await call.answer()


@router.callback_query(F.data == "srv_add")
async def cb_srv_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    user_id = call.from_user.id
    servers = await db.get_user_servers(user_id)
    is_pro = await db.is_pro(user_id)
    limit = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT

    if len(servers) >= limit:
        await call.answer(
            f"Достигнут лимит серверов ({limit}). Подключи PRO для расширения!",
            show_alert=True,
        )
        return

    await state.set_state(BotStates.add_srv_name)
    await update_screen(
        bot,
        user_id,
        "➕ <b>Добавление сервера (Шаг 1/2)</b>\n\n"
        "Введи короткое название сервера (например: <code>Public Dust2</code>):",
        cancel_kb("menu_servers"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.add_srv_name)
async def fsm_add_srv_name(message: Message, state: FSMContext, bot: Bot) -> None:
    name = (message.text or "").strip()[:40]
    await try_delete(message)
    if not name:
        await update_screen(
            bot,
            message.from_user.id,
            "Название не может быть пустым. Введи короткое название сервера:",
            cancel_kb("menu_servers"),
        )
        return
    await state.update_data(srv_name=name)
    await state.set_state(BotStates.add_srv_addr)
    await update_screen(
        bot,
        message.from_user.id,
        "➕ <b>Добавление сервера (Шаг 2/2)</b>\n\n"
        "Отправь адрес в формате <code>IP:PORT</code> (например: <code>46.174.50.10:27015</code>).\n"
        "<i>Пароли не нужны — мониторинг заработает сразу.</i>",
        cancel_kb("menu_servers"),
    )


@router.message(BotStates.add_srv_addr)
async def fsm_add_srv_addr(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    await try_delete(message)
    match = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", raw)
    if not match:
        await update_screen(
            bot,
            message.from_user.id,
            "Неверный формат. Введи в виде <code>IP:PORT</code>, например <code>46.174.50.10:27015</code>:",
            cancel_kb("menu_servers"),
        )
        return

    ip, port = match.group(1), int(match.group(2))
    data = await state.get_data()
    name = data["srv_name"]
    user_id = message.from_user.id
    await state.clear()

    await update_screen(bot, user_id, "📡 Проверяю сервер по A2S...")
    sid = await db.add_server(user_id, name, ip, port)
    srv = await db.get_server(sid)
    card_text, kb = await render_server_card(srv)
    await update_screen(
        bot,
        user_id,
        f"✅ <b>Сервер добавлен!</b>\n\n{card_text}",
        kb,
    )


@router.callback_query(F.data.startswith("srv_view:"))
async def cb_srv_view(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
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

    plist = res["player_list"]
    if not plist:
        body = "На сервере сейчас нет игроков (или сервер скрывает список по A2S)."
    else:
        lines = [
            f"{idx}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({p['duration'] // 60} мин)"
            for idx, p in enumerate(plist[:32], 1)
        ]
        body = "\n".join(lines)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data=f"srv_players:{sid}"),
            InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
        ]]
    )
    await update_screen(
        bot,
        call.from_user.id,
        f"👥 <b>Игроки на {html.escape(srv['name'])}</b> ({len(plist)}):\n\n{body}",
        kb,
        call=call,
    )
    await call.answer()


# --- Доступы и подтверждение опасных действий ---

@router.callback_query(F.data.startswith("srv_sec:"))
async def cb_srv_sec(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Задать RCON-пароль", callback_data=f"set_rcon:{sid}")],
            [InlineKeyboardButton(text="📁 Подключить FTP (можно Read-Only)", callback_data=f"set_ftp:{sid}")],
            [InlineKeyboardButton(text="🗄 Подключить MySQL (для VIP)", callback_data=f"set_mysql:{sid}")],
            [InlineKeyboardButton(text="🧹 Стереть все пароли", callback_data=f"wipe_sec_ask:{sid}")],
            [InlineKeyboardButton(text="🗑 Удалить сервер", callback_data=f"del_srv_ask:{sid}")],
            [
                InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
            ],
        ]
    )
    await update_screen(
        bot,
        call.from_user.id,
        f"⚙️ <b>Доступы — {html.escape(srv['name'])}</b>\n\n"
        "Все пароли шифруются в базе (Fernet AES) и нужны только для расширенных функций.\n"
        "Для чтения краш-логов достаточно отдельного FTP <b>Read-Only</b> на папку <code>logs</code>.",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec_ask:"))
async def cb_wipe_sec_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, стереть пароли", callback_data=f"wipe_sec:{sid}"),
            InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"srv_sec:{sid}"),
        ]]
    )
    await update_screen(
        bot,
        call.from_user.id,
        f"🧹 Стереть RCON, FTP и MySQL для сервера <b>{html.escape(srv['name'])}</b>?\n"
        "Сам сервер и его статистика останутся в боте.",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec:"))
async def cb_wipe_sec(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await db.clear_server_secrets(sid, call.from_user.id)
    await call.answer("Все пароли удалены из базы!", show_alert=True)
    srv = await db.get_server(sid)
    if srv:
        text, kb = await render_server_card(srv)
        await update_screen(bot, call.from_user.id, f"🧹 Доступы очищены.\n\n{text}", kb, call=call)


@router.callback_query(F.data.startswith("del_srv_ask:"))
async def cb_del_srv_ask(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Да, удалить сервер", callback_data=f"del_srv:{sid}"),
            InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"srv_sec:{sid}"),
        ]]
    )
    await update_screen(
        bot,
        call.from_user.id,
        f"🗑 Точно удалить сервер <b>{html.escape(srv['name'])}</b> из бота вместе с историей?",
        kb,
        call=call,
    )
    await call.answer()


@router.callback_query(F.data.startswith("del_srv:"))
async def cb_del_srv(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    await db.delete_server(sid, call.from_user.id)
    await call.answer("Сервер удалён.", show_alert=True)
    text, kb = await render_servers_list(call.from_user.id)
    await update_screen(bot, call.from_user.id, text, kb, call=call)


@router.callback_query(F.data.startswith("set_rcon:"))
async def cb_set_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    await state.set_state(BotStates.set_rcon)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        "🔑 Отправь <b>RCON-пароль</b> (сообщение сразу удалится, пароль зашифруется):",
        cancel_kb(f"srv_sec:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.set_rcon)
async def fsm_set_rcon(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    raw_pass = (message.text or "").strip()
    await try_delete(message)
    await state.clear()
    await db.update_server_field(sid, rcon_password=vault.encrypt(raw_pass))
    srv = await db.get_server(sid)
    text, kb = await render_server_card(srv)
    await update_screen(bot, message.from_user.id, f"✅ RCON-пароль сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_ftp:"))
async def cb_set_ftp(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    await state.set_state(BotStates.set_ftp)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        "📁 Отправь данные FTP одной строкой через пробел:\n"
        "<code>HOST PORT USER PASSWORD /cstrike</code>\n\n"
        "Пример: <code>ftp.myarena.ru 21 user123 mypass /cstrike</code>",
        cancel_kb(f"srv_sec:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.set_ftp)
async def fsm_set_ftp(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    parts = (message.text or "").strip().split()
    await try_delete(message)
    if len(parts) < 4:
        await update_screen(
            bot,
            message.from_user.id,
            "Нужно минимум 4 параметра: <code>HOST PORT USER PASSWORD</code>. Попробуй снова:",
            cancel_kb(f"srv_sec:{sid}"),
        )
        return

    await state.clear()
    await db.update_server_field(
        sid,
        ftp_host=parts[0],
        ftp_port=int(parts[1]) if parts[1].isdigit() else 21,
        ftp_user=parts[2],
        ftp_pass=vault.encrypt(parts[3]),
        ftp_root=parts[4] if len(parts) >= 5 else "/cstrike",
    )
    srv = await db.get_server(sid)
    text, kb = await render_server_card(srv)
    await update_screen(bot, message.from_user.id, f"✅ FTP-доступ сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("set_mysql:"))
async def cb_set_mysql(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    await state.set_state(BotStates.set_mysql)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        "🗄 Отправь данные MySQL одной строкой через пробел:\n"
        "<code>HOST PORT USER PASSWORD DB_NAME</code>\n\n"
        "<i>Лучше отдельного юзера с правами только на таблицу amx_amxadmins.</i>",
        cancel_kb(f"srv_sec:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.set_mysql)
async def fsm_set_mysql(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    parts = (message.text or "").strip().split()
    await try_delete(message)
    if len(parts) < 5:
        await update_screen(
            bot,
            message.from_user.id,
            "Нужно 5 параметров: <code>HOST PORT USER PASSWORD DB_NAME</code>. Попробуй снова:",
            cancel_kb(f"srv_sec:{sid}"),
        )
        return

    await state.clear()
    await db.update_server_field(
        sid,
        mysql_host=parts[0],
        mysql_port=int(parts[1]) if parts[1].isdigit() else 3306,
        mysql_user=parts[2],
        mysql_pass=vault.encrypt(parts[3]),
        mysql_db=parts[4],
    )
    srv = await db.get_server(sid)
    text, kb = await render_server_card(srv)
    await update_screen(bot, message.from_user.id, f"✅ MySQL-доступ сохранён.\n\n{text}", kb)


@router.callback_query(F.data.startswith("srv_rcon:"))
async def cb_srv_rcon(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Сначала задай RCON-пароль в «⚙️ Доступы».", show_alert=True)
        return

    await state.set_state(BotStates.send_rcon_cmd)
    await state.update_data(sid=sid)
    await update_screen(
        bot,
        call.from_user.id,
        f"⌨️ <b>RCON — {html.escape(srv['name'])}</b>\n\n"
        "Введи команду (например: <code>status</code>, <code>changelevel de_dust2</code>, <code>amx_plugins</code>):",
        cancel_kb(f"srv_view:{sid}"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.send_rcon_cmd)
async def fsm_send_rcon_cmd(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    sid = data["sid"]
    cmd = (message.text or "").strip()
    await try_delete(message)
    await state.clear()

    srv = await db.get_server(sid)
    if not srv:
        return
    ok, output = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    prefix = "✅ Ответ сервера:" if ok else "❌ Ошибка:"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="⌨️ Ещё команда", callback_data=f"srv_rcon:{sid}"),
            InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}"),
        ]]
    )
    await update_screen(
        bot,
        message.from_user.id,
        f"{prefix}\n<pre>{html.escape(output[:3400])}</pre>",
        kb,
    )


# ==============================================================================
# 2. ДОКТОР КРАШЕЙ (ИИ-РАЗБОР ЛОГОВ И .SMA + FTP)
# ==============================================================================

@router.callback_query(F.data == "menu_crash")
async def cb_menu_crash(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_crash_log)
    is_pro = await db.is_pro(call.from_user.id)
    mode_str = (
        "🤖 <b>PRO:</b> безлимитный ИИ-разбор логов и <code>.sma</code>"
        if is_pro
        else f"🆓 <b>Free:</b> до {config.FREE_LOG_WEEKLY_LIMIT} ИИ-разборов в неделю"
    )
    await update_screen(
        bot,
        call.from_user.id,
        "🩺 <b>Доктор крашей и плагинов CS 1.6</b>\n\n"
        "Отправь файл <code>error_*.log</code>, исходник <code>.sma</code> или вставь текст ошибки.\n"
        "ИИ определит проблемный плагин, объяснит причину и подскажет решение.\n\n"
        f"{mode_str}",
        cancel_kb("menu_home"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.wait_crash_log)
async def fsm_process_crash_log(message: Message, state: FSMContext, bot: Bot) -> None:
    user_id = message.from_user.id
    is_pro = await db.is_pro(user_id)

    if not is_pro:
        used = await db.count_usage_since(user_id, "log_check", hours=168)
        if used >= config.FREE_LOG_WEEKLY_LIMIT:
            await state.clear()
            await update_screen(
                bot,
                user_id,
                f"⏳ Лимит Free ({config.FREE_LOG_WEEKLY_LIMIT} разборов в неделю) исчерпан.\n"
                "Подключи ⚡ <b>PRO</b> для безлимитных ИИ-разборов.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⚡ Подключить PRO", callback_data="menu_pro")],
                    [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
                ]),
            )
            return

    log_text = ""
    if message.document:
        if message.document.file_size and message.document.file_size > 5 * 1024 * 1024:
            await update_screen(bot, user_id, "Файл слишком большой (максимум 5 МБ).", cancel_kb("menu_home"))
            return
        file_obj = await bot.get_file(message.document.file_id)
        buf = await bot.download_file(file_obj.file_path)
        log_text = buf.read().decode("utf-8", errors="replace")
    elif message.text:
        log_text = message.text
        await try_delete(message)
    else:
        await update_screen(
            bot,
            user_id,
            "Пришли файл (<code>.log</code> / <code>.txt</code> / <code>.sma</code>) или вставь текст ошибки.",
            cancel_kb("menu_home"),
        )
        return

    await update_screen(bot, user_id, "🔎 Анализирую с помощью ИИ...")
    result = await analyze_crash_log(log_text, use_ai=True, show_ai_error=is_bot_admin(user_id))
    await db.log_usage(user_id, "log_check")
    await state.clear()

    badge = "🤖 ИИ-разбор" if result["used_ai"] else "📘 База ошибок AMXX"
    advice_html = format_ai_html(result["advice"][:3000])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🩺 Проверить ещё файл", callback_data="menu_crash")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")],
    ])
    await update_screen(
        bot,
        user_id,
        f"🩺 <b>Результат разбора ({badge})</b>\n\n"
        f"🧩 <b>Плагин:</b> <code>{html.escape(result['plugin_name'] or 'не определён')}</code>\n"
        f"📌 <b>Причина:</b> {html.escape(result['summary'])}\n\n"
        f"🛠 <b>Рекомендация:</b>\n{advice_html}",
        kb,
    )


@router.callback_query(F.data.startswith("srv_ftplog:"))
async def cb_srv_ftplog(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if not srv.get("ftp_host"):
        await call.answer("FTP не настроен. Подключи его в «⚙️ Доступы» или пришли лог вручную.", show_alert=True)
        return

    await call.answer("Читаю свежий error-лог по FTP...")
    ok, filename, content = await fetch_latest_error_log_ftp(srv)
    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}")]]
    )
    if not ok:
        await update_screen(bot, call.from_user.id, f"❌ {html.escape(content)}", back_kb, call=call)
        return
    if not content.strip():
        await update_screen(
            bot,
            call.from_user.id,
            f"✅ На <b>{html.escape(srv['name'])}</b> файлов <code>error_*.log</code> не найдено.",
            back_kb,
            call=call,
        )
        return

    res = await analyze_crash_log(content, use_ai=True, show_ai_error=is_bot_admin(call.from_user.id))
    plugin = res["plugin_name"]
    rows = []
    if plugin:
        safe_plg = plugin[:40]
        rows.append([InlineKeyboardButton(text=f"🛑 Отключить {safe_plg} и restart", callback_data=f"displg:{sid}:{safe_plg}")])
    rows.append([InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}")])

    badge = "🤖 ИИ-разбор" if res["used_ai"] else "📘 База ошибок AMXX"
    advice_html = format_ai_html(res["advice"][:3000])
    await update_screen(
        bot,
        call.from_user.id,
        f"🩺 <b>Лог {html.escape(filename)}</b> ({html.escape(srv['name'])}) — {badge}\n"
        f"🧩 Плагин: <code>{html.escape(plugin or 'не определён')}</code>\n"
        f"📌 Причина: {html.escape(res['summary'])}\n\n"
        f"🛠 {advice_html}",
        InlineKeyboardMarkup(inline_keyboard=rows),
        call=call,
    )


@router.callback_query(F.data.startswith("displg:"))
async def cb_disable_plugin(call: CallbackQuery, bot: Bot) -> None:
    parts = call.data.split(":", 2)
    sid, plugin_name = int(parts[1]), parts[2]
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return

    await call.answer("Отключаю плагин...")
    ok, msg = await disable_plugin_ftp(srv, plugin_name)
    extra = ""
    if ok and srv.get("rcon_password"):
        r_ok, _ = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "restart")
        extra = "\n🔄 Отправлена команда restart по RCON." if r_ok else "\n⚠️ RCON не ответил — перезапусти вручную."
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ К серверу", callback_data=f"srv_view:{sid}")]])
    await update_screen(bot, call.from_user.id, f"{'✅' if ok else '❌'} {html.escape(msg)}{extra}", kb, call=call)


# ==============================================================================
# 3. ОПТИМИЗАТОР FASTDL (.BZ2, .WAV, .MDL, .ZIP + .RES)
# ==============================================================================

@router.callback_query(F.data == "menu_fastdl")
async def cb_menu_fastdl(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.set_state(BotStates.wait_fastdl_file)
    is_pro = await db.is_pro(call.from_user.id)
    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    zip_hint = (
        "или целый <code>.zip</code> (пакетно + авто-генерация <code>.res</code>)"
        if is_pro
        else "(пакетный <code>.zip</code> доступен в ⚡ PRO)"
    )
    await update_screen(
        bot,
        call.from_user.id,
        "📦 <b>Оптимизатор FastDL для CS 1.6</b>\n\n"
        f"Пришли файл (<code>.mdl</code>, <code>.wav</code>, <code>.mp3</code>, <code>.bsp</code>, <code>.spr</code>, <code>.wad</code>) {zip_hint}.\n"
        f"Максимум: <b>{max_mb} МБ</b>.\n\n"
        "• <code>.wav</code> → <code>22050 Hz / 16-bit / mono</code>\n"
        "• <code>.mdl</code> проверяется на вес и нагрузку на FPS\n"
        "• Всё сжимается в <code>.bz2</code>",
        cancel_kb("menu_home"),
        call=call,
    )
    await call.answer()


@router.message(BotStates.wait_fastdl_file)
async def fsm_process_fastdl(message: Message, state: FSMContext, bot: Bot) -> None:
    user_id = message.from_user.id
    if not message.document:
        await update_screen(bot, user_id, "Отправь файл как документ (без сжатия Telegram).", cancel_kb("menu_home"))
        return

    is_pro = await db.is_pro(user_id)
    doc = message.document
    filename = doc.file_name or "file.bin"
    ext = os.path.splitext(filename)[1].lower()

    if ext == ".zip" and not is_pro:
        await update_screen(
            bot,
            user_id,
            "🔒 Пакетная обработка <code>.zip</code> доступна в ⚡ <b>PRO</b>. На Free отправляй файлы поштучно.",
            cancel_kb("menu_home"),
        )
        return

    if not is_pro:
        used_today = await db.count_usage_since(user_id, "fastdl", hours=24)
        if used_today >= config.FREE_FASTDL_DAILY_LIMIT:
            await state.clear()
            await update_screen(
                bot,
                user_id,
                f"⏳ Лимит Free ({config.FREE_FASTDL_DAILY_LIMIT} файлов/сутки) исчерпан. Подключи ⚡ <b>PRO</b>.",
                home_kb(),
            )
            return

    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    if doc.file_size and doc.file_size > max_mb * 1024 * 1024:
        await update_screen(bot, user_id, f"Файл слишком большой! Лимит: {max_mb} МБ.", cancel_kb("menu_home"))
        return

    await update_screen(bot, user_id, "⚙️ Обрабатываю и сжимаю для FastDL...")
    try:
        file_obj = await bot.get_file(doc.file_id)
        buf = await bot.download_file(file_obj.file_path)
        result = await optimize_fastdl_file(filename, buf.read())
        await db.log_usage(user_id, "fastdl")
        await state.clear()

        old_id = last_menu_msg.pop(user_id, None)
        if old_id:
            try:
                await bot.delete_message(user_id, old_id)
            except Exception:
                pass

        out_doc = BufferedInputFile(result["out_bytes"], filename=result["out_filename"])
        await message.answer_document(
            document=out_doc,
            caption=f"✅ <b>Готово для FastDL!</b>\n\n{html.escape(result['report'])}",
        )
        text, kb = await render_main_menu(user_id)
        await update_screen(bot, user_id, text, kb)
    except Exception as e:
        logger.exception("FastDL error: %s", e)
        await update_screen(bot, user_id, f"❌ Ошибка обработки: {html.escape(str(e))}", cancel_kb("menu_home"))


# ==============================================================================
# 4. ТРЕКЕР РАСКРУТОК (БУСТЫ / VIP / TOP)
# ==============================================================================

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
    await update_screen(bot, call.from_user.id, "🚀 Выбери сервер для трекера раскруток:", InlineKeyboardMarkup(inline_keyboard=rows), call=call)
    await call.answer()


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


@router.callback_query(F.data.startswith("srv_boosts:"))
async def cb_srv_boosts(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await _open_server_boosts(call, bot, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("boost_add:"))
async def cb_boost_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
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
    await try_delete(message)
    await state.update_data(service_name=(message.text or "").strip()[:50])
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
    except ValueError:
        await update_screen(
            bot,
            message.from_user.id,
            "Нужно число (например: <code>500</code>). Попробуй снова:",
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
# 5. КАРМАННЫЙ ПАТРУЛЬ (СКАЧИВАНИЕ .SMA, ГОТОВЫЙ AMXX.CFG, БАН/КИК)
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
    await update_screen(bot, call.from_user.id, "🛡 Выбери сервер для настройки патруля:", InlineKeyboardMarkup(inline_keyboard=rows), call=call)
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
# 6. АВТОДОНАТ VIP (МАГАЗИН ВЛАДЕЛЬЦА + ПОКУПКА ИГРОКАМИ ЧЕРЕЗ STARS)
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
    _, sid_str, pid_str = call.data.split(":")
    sid = int(sid_str)
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await db.delete_vip_product(int(pid_str), sid)
    await _open_server_vip(call, bot, sid)


@router.callback_query(F.data.startswith("vip_add:"))
async def cb_vip_add(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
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

async def show_public_vip_shop(message: Message, server_id: int) -> None:
    srv = await db.get_server(server_id)
    if not srv:
        await message.answer("Магазин этого сервера не найден.")
        return
    products = await db.get_server_products(server_id)
    if not products:
        await message.answer(f"На сервере <b>{html.escape(srv['name'])}</b> пока нет доступных привилегий.")
        return

    rows = [
        [
            InlineKeyboardButton(
                text=f"💎 {p['title']} ({p['days']} дн.) — {p['price_stars']} ⭐",
                callback_data=f"buyvip:{p['id']}",
            )
        ]
        for p in products
    ]
    await message.answer(
        f"💎 <b>Магазин привилегий — {html.escape(srv['name'])}</b>\n"
        f"🌐 Адрес: <code>{srv['ip']}:{srv['port']}</code>\n\n"
        "Выбери тариф — выдача на сервере происходит автоматически после оплаты:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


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
    data = await state.get_data()
    await state.clear()
    await send_vip_stars_invoice(message, data["product_id"], data["player_auth"], pw)


async def send_vip_stars_invoice(message: Message, product_id: int, player_auth: str, player_pass: str) -> None:
    product = await db.get_vip_product(product_id)
    if not product:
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
# 7. ТАРИФ PRO И ОПЛАТЫ (СБП + TELEGRAM STARS + CRYPTOBOT)
# ==============================================================================

async def render_pro_screen(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    user = await db.get_user(user_id)
    is_pro = await db.is_pro(user_id)

    status_block = "🆓 Текущий тариф: <b>Free</b>"
    if is_pro and user and user.get("pro_until"):
        dt = datetime.fromisoformat(user["pro_until"]).strftime("%d.%m.%Y %H:%M UTC")
        status_block = f"⚡ Текущий тариф: <b>PRO активен до {dt}</b>"

    text = (
        f"⚡ <b>Подписка PRO и оплата</b>\n\n"
        f"{status_block}\n\n"
        f"<b>Что даёт PRO на {config.PRO_DAYS} дней:</b>\n"
        f"• До {config.PRO_SERVER_LIMIT} серверов и опрос каждые 2 минуты\n"
        "• Тревоги при резком обвале онлайна (−40%)\n"
        "• Безлимитный ИИ-разбор логов и <code>.sma</code> + авто-чтение FTP\n"
        f"• Пакетный FastDL (<code>.zip</code> до {config.PRO_MAX_FILE_MB} МБ + генерация <code>.res</code>)\n"
        "• Безлимит раскруток и модуль автодоната VIP"
    )

    rows = []
    if config.SBP_ENABLED:
        rows.append([
            InlineKeyboardButton(
                text=f"💳 Оплатить по СБП ({config.PRO_PRICE_RUB} ₽ / {config.PRO_DAYS} дн.)",
                callback_data="buy_pro_sbp",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text=f"⭐ Telegram Stars ({config.PRO_PRICE_STARS} ⭐)",
            callback_data="buy_pro_stars",
        )
    ])
    if config.CRYPTOBOT_TOKEN:
        rows.append([
            InlineKeyboardButton(
                text=f"🪙 CryptoBot ({config.PRO_PRICE_USD} USDT)",
                callback_data="buy_pro_crypto",
            )
        ])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu_home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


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
# 8. АДМИН-ПАНЕЛЬ ВЛАДЕЛЬЦА БОТА (/admin + РУЧНОЙ БЭКАП SQLITE)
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
# 9. ПЕРЕХВАТ СТАРЫХ НИЖНИХ КНОПОК (ЕСЛИ ОСТАЛИСЬ В КЭШЕ TELEGRAM)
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
    elif btn == "⚡ PRO / Безопасность":
        text, kb = await render_pro_screen(user_id)
        await update_screen(bot, user_id, text, kb)
    else:
        text, kb = await render_main_menu(user_id)
        await update_screen(bot, user_id, text, kb)


# ==============================================================================
# ТОЧКА ВХОДА И КОМАНДЫ В КНОПКЕ МЕНЮ TELEGRAM
# ==============================================================================

async def setup_bot_commands(bot: Bot) -> None:
    default_cmds = [
        BotCommand(command="menu", description="Открыть главное меню"),
        BotCommand(command="start", description="Перезапустить бота"),
    ]
    admin_cmds = default_cmds + [
        BotCommand(command="admin", description="Админ-панель и бэкап БД"),
    ]
    try:
        await bot.set_my_commands(default_cmds, scope=BotCommandScopeDefault())
    except Exception as e:
        logger.warning("Не удалось установить команды по умолчанию: %s", e)

    for admin_id in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as e:
            logger.warning("Не удалось установить команды для админа %s: %s", admin_id, e)


async def main() -> None:
    await db.init()

    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await setup_bot_commands(bot)

    scheduler = MonitorScheduler(bot, db)
    scheduler.start()

    try:
        logger.info("Бот запущен и готов к работе.")
        await dp.start_polling(bot)
    finally:
        await scheduler.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())