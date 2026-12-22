import html
import logging
import re
from datetime import datetime
from typing import Any, Dict, Optional

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)

from config import config
from cs_engine import query_server_a2s
from database import Database
from monitoring_db import MonitoringDB

logger = logging.getLogger("cs_pilot.shared")

db = Database(config.DB_PATH)
mon_db = MonitoringDB(config.DB_PATH)

# Хранит ID последнего сообщения-меню для каждого пользователя (работа в одном окне)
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

    # Публичный мониторинг серверов
    mon_search = State()
    mon_edit_desc = State()
    mon_sbp_receipt = State()


# ==============================================================================
# УТИЛИТЫ ИНТЕРФЕЙСА И ФОРМАТИРОВАНИЯ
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
    """Показывает и обновляет единое окно меню вместо накопления сообщений."""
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
            return await bot.edit_message_text(
                chat_id=user_id,
                message_id=prev_id,
                text=text,
                reply_markup=reply_markup,
            )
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


# ==============================================================================
# КЛАВИАТУРЫ
# ==============================================================================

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
        [InlineKeyboardButton(text="🌐 Мониторинг серверов", callback_data="menu_mon")],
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
                InlineKeyboardButton(text="🌐 В мониторинг / ТОП / Буст", callback_data=f"mon_manage:{sid}"),
            ],
            [
                InlineKeyboardButton(text="⬅️ К серверам", callback_data="menu_servers"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="menu_home"),
            ],
        ]
    )


# ==============================================================================
# ОБЩИЕ ЭКРАНЫ (МЕНЮ, СЕРВЕРЫ, PRO, ПУБЛИЧНЫЙ МАГАЗИН VIP)
# ==============================================================================

async def render_main_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    servers = await db.get_user_servers(user_id)
    is_pro = await db.is_pro(user_id)
    limit = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT
    plan = "⚡ PRO" if is_pro else "🆓 Free"
    online_cnt = sum(1 for s in servers if s.get("is_online"))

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
        f"Тариф: <b>{plan}</b>  |  Серверы: <b>{len(servers)}/{limit}</b> (онлайн: {online_cnt})\n"
        "🔒 <i>Для старта нужен только публичный IP:PORT. RCON и FTP не обязательны.</i>"
    )
    return text, main_menu_kb(user_id)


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