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
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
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


# ==============================================================================
# FSM СОСТОЯНИЯ
# ==============================================================================

class BotStates(StatesGroup):
    # Добавление сервера
    add_srv_name = State()
    add_srv_addr = State()

    # Настройки сервера (уровни доступа)
    set_rcon = State()
    set_ftp = State()
    set_mysql = State()
    send_rcon_cmd = State()

    # Доктор крашей и FastDL
    wait_crash_log = State()
    wait_fastdl_file = State()

    # Раскрутки (бусты)
    boost_service = State()
    boost_cost = State()
    boost_hours = State()

    # Автодонат VIP (создание товара владельцем)
    vip_title = State()
    vip_flags = State()
    vip_days = State()
    vip_price_stars = State()

    # Покупка VIP игроком
    buy_vip_auth = State()
    buy_vip_pass = State()

    # Оплата PRO переводом по СБП (ожидание чека)
    wait_sbp_receipt = State()

    # Админ-панель бота
    admin_broadcast = State()
    admin_grant_pro = State()


# ==============================================================================
# КЛАВИАТУРЫ
# ==============================================================================

def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🖥 Мои серверы"), KeyboardButton(text="🩺 Доктор крашей")],
            [KeyboardButton(text="📦 FastDL Оптимизатор"), KeyboardButton(text="🚀 Раскрутки")],
            [KeyboardButton(text="💎 Автодонат VIP"), KeyboardButton(text="⚡ PRO / Безопасность")],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]]
    )


def server_card_kb(srv: Dict[str, Any]) -> InlineKeyboardMarkup:
    sid = srv["id"]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить A2S", callback_data=f"srv_view:{sid}"),
                InlineKeyboardButton(text="👥 Игроки онлайн", callback_data=f"srv_players:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🩺 Проверить логи FTP", callback_data=f"srv_ftplog:{sid}"),
                InlineKeyboardButton(text="⌨️ RCON-консоль", callback_data=f"srv_rcon:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🚀 Раскрутки", callback_data=f"srv_boosts:{sid}"),
                InlineKeyboardButton(text="💎 Магазин VIP", callback_data=f"srv_vip:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🛡 Патруль (.sma)", callback_data=f"srv_patrol:{sid}"),
                InlineKeyboardButton(text="⚙️ Доступы / Пароли", callback_data=f"srv_sec:{sid}"),
            ],
            [InlineKeyboardButton(text="⬅️ К списку серверов", callback_data="srv_list")],
        ]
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


# ==============================================================================
# СТАРТ, ПОМОЩЬ И ОТМЕНА FSM
# ==============================================================================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    await db.upsert_user(user.id, user.username, user.full_name)

    if command.args and command.args.startswith("shop_"):
        try:
            server_id = int(command.args.split("_", 1)[1])
            await show_public_vip_shop(message, server_id)
            return
        except ValueError:
            pass

    welcome_text = (
        "👋 <b>Привет! Я — твой карманный технарь и управляющий для серверов CS 1.6 (ReHLDS / AMXX).</b>\n\n"
        "<b>Что работает сразу и без паролей:</b>\n"
        "📡 <b>Мониторинг 24/7</b> — уведомление о падении и обвале онлайна.\n"
        "🩺 <b>Доктор крашей</b> — скинь <code>error_*.log</code>, и я найду проблемный плагин.\n"
        "📊 <b>Трекер раскруток</b> — учёт бустов, пик онлайна и цена за игрока.\n"
        "📦 <b>Оптимизатор FastDL</b> — перекодировка <code>.wav</code> в 22kHz mono, проверка <code>.mdl</code> и сжатие в <code>.bz2</code>.\n\n"
        "<b>Дополнительно (по желанию):</b>\n"
        "🛡 <b>Патруль</b> — <code>/report</code> в админ-чат и анти-беспредел через открытый <code>.sma</code> плагин.\n"
        "💎 <b>Автодонат VIP</b> — продажа привилегий и авто-напоминания игрокам за 48 часов до конца.\n\n"
        "🔒 <i>Для старта нужен только публичный IP:PORT. RCON и FTP не обязательны.</i>"
    )
    await message.answer(welcome_text, reply_markup=main_menu_kb())


@router.callback_query(F.data == "cancel_fsm")
async def cb_cancel_fsm(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.edit_text("Действие отменено.")
    await call.answer()


# ==============================================================================
# 1. МОИ СЕРВЕРЫ (БЕСПАРОЛЬНОЕ ДОБАВЛЕНИЕ, СТАТУС, RCON, ДОСТУПЫ)
# ==============================================================================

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

    rows.append([InlineKeyboardButton(text="➕ Добавить сервер (нужен только IP:PORT)", callback_data="srv_add")])

    text = (
        f"🖥 <b>Твои серверы ({len(servers)}/{limit})</b>\n"
        f"Тариф: <b>{'⚡ PRO' if is_pro else '🆓 Free'}</b>\n\n"
        "Выбери сервер для управления или добавь новый."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text == "🖥 Мои серверы")
async def menu_servers(message: Message, state: FSMContext) -> None:
    await state.clear()
    await db.upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    text, kb = await render_servers_list(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "srv_list")
async def cb_srv_list(call: CallbackQuery) -> None:
    text, kb = await render_servers_list(call.from_user.id)
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "srv_add")
async def cb_srv_add(call: CallbackQuery, state: FSMContext) -> None:
    user_id = call.from_user.id
    servers = await db.get_user_servers(user_id)
    is_pro = await db.is_pro(user_id)
    limit = config.PRO_SERVER_LIMIT if is_pro else config.FREE_SERVER_LIMIT

    if len(servers) >= limit:
        await call.answer(
            f"Достигнут лимит серверов ({limit}). Подключи PRO для расширения лимита!",
            show_alert=True,
        )
        return

    await state.set_state(BotStates.add_srv_name)
    await call.message.edit_text(
        "➕ <b>Добавление сервера (Шаг 1/2)</b>\n\n"
        "Введи короткое название сервера (например: <code>Public Dust2</code>):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.add_srv_name)
async def fsm_add_srv_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()[:40]
    if not name:
        await message.answer("Название не может быть пустым. Попробуй ещё раз:")
        return
    await state.update_data(srv_name=name)
    await state.set_state(BotStates.add_srv_addr)
    await message.answer(
        "➕ <b>Добавление сервера (Шаг 2/2)</b>\n\n"
        "Отправь адрес сервера в формате <code>IP:PORT</code> (например: <code>46.174.50.10:27015</code>).\n"
        "<i>Пароли вводить не нужно — мониторинг заработает сразу.</i>",
        reply_markup=cancel_kb(),
    )


@router.message(BotStates.add_srv_addr)
async def fsm_add_srv_addr(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    match = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", raw)
    if not match:
        await message.answer("Неверный формат. Введи в виде <code>IP:PORT</code>, например <code>46.174.50.10:27015</code>:")
        return

    ip, port = match.group(1), int(match.group(2))
    data = await state.get_data()
    name = data["srv_name"]
    await state.clear()

    wait_msg = await message.answer("📡 Проверяю сервер по A2S...")
    a2s_res = await query_server_a2s(ip, port, timeout=3.0)

    sid = await db.add_server(message.from_user.id, name, ip, port)
    if a2s_res["online"]:
        await db.update_server_field(
            sid,
            is_online=1,
            last_players=a2s_res["human_players"],
            last_max_players=a2s_res["max_players"],
            last_map=a2s_res["map"],
        )
        status_line = (
            f"🟢 Сервер отвечает! Карта: <code>{html.escape(a2s_res['map'])}</code>, "
            f"игроки: <b>{a2s_res['human_players']}/{a2s_res['max_players']}</b>."
        )
    else:
        await db.update_server_field(sid, is_online=0)
        status_line = "🟡 Сервер добавлен, но сейчас не ответил по A2S (проверь IP/порт или статус на хостинге)."

    srv = await db.get_server(sid)
    await wait_msg.edit_text(
        f"✅ <b>Сервер «{html.escape(name)}» добавлен!</b>\n{status_line}",
        reply_markup=server_card_kb(srv),
    )


@router.callback_query(F.data.startswith("srv_view:"))
async def cb_srv_view(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    await call.answer("Опрашиваю сервер...")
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
        f"📊 <b>За последние 24 часа:</b>\n"
        f"• Средний онлайн: <b>{stats_24['avg_players']:.1f}</b> | Пик: <b>{stats_24['peak_players']}</b>\n\n"
        f"🔐 <b>Подключённые доступы:</b>\n"
        f"RCON: {rcon_st} | FTP: {ftp_st} | MySQL: {sql_st} | Чат админов: {chat_st}"
    )
    try:
        await call.message.edit_text(text, reply_markup=server_card_kb(srv))
    except Exception:
        pass


@router.callback_query(F.data.startswith("srv_players:"))
async def cb_srv_players(call: CallbackQuery) -> None:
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
        lines = []
        for idx, p in enumerate(plist[:32], 1):
            mins = p["duration"] // 60
            lines.append(f"{idx}. <code>{html.escape(p['name'])}</code> — фраги: <b>{p['score']}</b> ({mins} мин)")
        body = "\n".join(lines)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к серверу", callback_data=f"srv_view:{sid}")]]
    )
    await call.message.edit_text(
        f"👥 <b>Игроки на {html.escape(srv['name'])}</b> ({len(plist)}):\n\n{body}",
        reply_markup=kb,
    )
    await call.answer()


# --- Настройки доступов и кнопка «Стереть все пароли» ---

@router.callback_query(F.data.startswith("srv_sec:"))
async def cb_srv_sec(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Задать RCON-пароль", callback_data=f"set_rcon:{sid}")],
            [InlineKeyboardButton(text="📁 Подключить FTP (можно Read-Only)", callback_data=f"set_ftp:{sid}")],
            [InlineKeyboardButton(text="🗄 Подключить MySQL (под автодонат)", callback_data=f"set_mysql:{sid}")],
            [InlineKeyboardButton(text="🧹 Стереть все пароли сервера", callback_data=f"wipe_sec:{sid}")],
            [InlineKeyboardButton(text="🗑 Удалить сервер", callback_data=f"del_srv:{sid}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"srv_view:{sid}")],
        ]
    )
    await call.message.edit_text(
        f"⚙️ <b>Настройки доступов — {html.escape(srv['name'])}</b>\n\n"
        "Все пароли шифруются в базе (Fernet AES) и подключаются строго по твоему желанию.\n"
        "Для авто-чтения краш-логов рекомендуем создавать отдельный FTP-аккаунт <b>Read-Only</b> только на папку <code>logs</code>.",
        reply_markup=kb,
    )
    await call.answer()


@router.callback_query(F.data.startswith("wipe_sec:"))
async def cb_wipe_sec(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    await db.clear_server_secrets(sid, call.from_user.id)
    await call.answer("Все пароли (RCON, FTP, MySQL) удалены из базы!", show_alert=True)
    srv = await db.get_server(sid)
    if srv:
        await call.message.edit_text("🧹 Доступы очищены.", reply_markup=server_card_kb(srv))


@router.callback_query(F.data.startswith("del_srv:"))
async def cb_del_srv(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    await db.delete_server(sid, call.from_user.id)
    await call.answer("Сервер удалён.", show_alert=True)
    text, kb = await render_servers_list(call.from_user.id)
    await call.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("set_rcon:"))
async def cb_set_rcon(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_rcon)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        "🔑 Отправь <b>RCON-пароль</b> сервера (сообщение будет сразу удалено из чата, а пароль зашифрован):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.set_rcon)
async def fsm_set_rcon(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    sid = data["sid"]
    raw_pass = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    await state.clear()
    await db.update_server_field(sid, rcon_password=vault.encrypt(raw_pass))
    srv = await db.get_server(sid)
    await message.answer("✅ RCON-пароль зашифрован и сохранён.", reply_markup=server_card_kb(srv))


@router.callback_query(F.data.startswith("set_ftp:"))
async def cb_set_ftp(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_ftp)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        "📁 Отправь данные FTP одной строкой через пробел:\n"
        "<code>HOST PORT USER PASSWORD /cstrike</code>\n\n"
        "Пример: <code>ftp.myarena.ru 21 user123 mypass /cstrike</code>\n"
        "<i>Сообщение удалится автоматически после сохранения.</i>",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.set_ftp)
async def fsm_set_ftp(message: Message, state: FSMContext) -> None:
    parts = (message.text or "").strip().split()
    try:
        await message.delete()
    except Exception:
        pass
    if len(parts) < 4:
        await message.answer("Нужно минимум 4 параметра: <code>HOST PORT USER PASSWORD</code>. Попробуй снова:")
        return

    data = await state.get_data()
    sid = data["sid"]
    ftp_host = parts[0]
    ftp_port = int(parts[1]) if parts[1].isdigit() else 21
    ftp_user = parts[2]
    ftp_pass = vault.encrypt(parts[3])
    ftp_root = parts[4] if len(parts) >= 5 else "/cstrike"

    await state.clear()
    await db.update_server_field(
        sid,
        ftp_host=ftp_host,
        ftp_port=ftp_port,
        ftp_user=ftp_user,
        ftp_pass=ftp_pass,
        ftp_root=ftp_root,
    )
    srv = await db.get_server(sid)
    await message.answer("✅ FTP-доступ зашифрован и сохранён.", reply_markup=server_card_kb(srv))


@router.callback_query(F.data.startswith("set_mysql:"))
async def cb_set_mysql(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    await state.set_state(BotStates.set_mysql)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        "🗄 Отправь данные MySQL одной строкой через пробел:\n"
        "<code>HOST PORT USER PASSWORD DB_NAME</code>\n\n"
        "<i>Рекомендуем создать отдельного MySQL-юзера с правами только на таблицу amx_amxadmins.</i>",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.set_mysql)
async def fsm_set_mysql(message: Message, state: FSMContext) -> None:
    parts = (message.text or "").strip().split()
    try:
        await message.delete()
    except Exception:
        pass
    if len(parts) < 5:
        await message.answer("Нужно 5 параметров: <code>HOST PORT USER PASSWORD DB_NAME</code>.")
        return

    data = await state.get_data()
    sid = data["sid"]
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
    await message.answer("✅ MySQL-доступ зашифрован и сохранён.", reply_markup=server_card_kb(srv))


# --- RCON-консоль ---

@router.callback_query(F.data.startswith("srv_rcon:"))
async def cb_srv_rcon(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if not srv.get("rcon_password"):
        await call.answer("Сначала задай RCON-пароль в «⚙️ Доступы / Пароли».", show_alert=True)
        return

    await state.set_state(BotStates.send_rcon_cmd)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        f"⌨️ <b>RCON-консоль — {html.escape(srv['name'])}</b>\n\n"
        "Введи команду для отправки на сервер (например: <code>status</code>, <code>changelevel de_dust2</code>, <code>amx_plugins</code>):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.send_rcon_cmd)
async def fsm_send_rcon_cmd(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    sid = data["sid"]
    cmd = (message.text or "").strip()
    await state.clear()

    srv = await db.get_server(sid)
    if not srv:
        return
    ok, output = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
    prefix = "✅ Ответ сервера:" if ok else "❌ Ошибка:"
    await message.answer(
        f"{prefix}\n<pre>{html.escape(output[:3500])}</pre>",
        reply_markup=server_card_kb(srv),
    )


# ==============================================================================
# 2. ДОКТОР КРАШЕЙ (РУЧНОЙ ФАЙЛ/ТЕКСТ + FTP + КНОПКА ОТКЛЮЧЕНИЯ ПЛАГИНА)
# ==============================================================================

@router.message(F.text == "🩺 Доктор крашей")
async def menu_crash_doctor(message: Message, state: FSMContext) -> None:
    await state.set_state(BotStates.wait_crash_log)
    is_pro = await db.is_pro(message.from_user.id)
    mode_str = "🤖 <b>PRO:</b> безлимит + глубокий ИИ-разбор" if is_pro else f"🆓 <b>Free:</b> до {config.FREE_LOG_WEEKLY_LIMIT} разборов в неделю по базе ошибок"
    await message.answer(
        "🩺 <b>Доктор крашей и логов CS 1.6</b>\n\n"
        "Отправь мне файл <code>error_*.log</code> (или просто вставь текст ошибки сообщением).\n"
        "Я определю виновный плагин, объясню причину и скажу, как починить.\n\n"
        f"{mode_str}",
        reply_markup=cancel_kb(),
    )


@router.message(BotStates.wait_crash_log)
async def fsm_process_crash_log(message: Message, state: FSMContext, bot: Bot) -> None:
    user_id = message.from_user.id
    is_pro = await db.is_pro(user_id)

    if not is_pro:
        used = await db.count_usage_since(user_id, "log_check", hours=168)
        if used >= config.FREE_LOG_WEEKLY_LIMIT:
            await state.clear()
            await message.answer(
                f"⏳ Лимит Free-тарифа ({config.FREE_LOG_WEEKLY_LIMIT} разборов в неделю) исчерпан.\n"
                "Подключи ⚡ <b>PRO</b> для безлимитных ИИ-разборов."
            )
            return

    log_text = ""
    if message.document:
        if message.document.file_size and message.document.file_size > 5 * 1024 * 1024:
            await message.answer("Файл лога слишком большой (максимум 5 МБ).")
            return
        file_obj = await bot.get_file(message.document.file_id)
        buf = await bot.download_file(file_obj.file_path)
        log_text = buf.read().decode("utf-8", errors="replace")
    elif message.text:
        log_text = message.text
    else:
        await message.answer("Пришли текстовый файл <code>.log</code> / <code>.txt</code> или вставь текст ошибки.")
        return

    wait_msg = await message.answer("🔎 Анализирую лог...")
    result = await analyze_crash_log(log_text, use_ai=is_pro)
    await db.log_usage(user_id, "log_check")
    await state.clear()

    badge = "🤖 ИИ-разбор" if result["used_ai"] else "📘 База ошибок AMXX"
    await wait_msg.edit_text(
        f"🩺 <b>Результат разбора ({badge})</b>\n\n"
        f"🧩 <b>Плагин:</b> <code>{html.escape(result['plugin_name'] or 'не определён')}</code>\n"
        f"📌 <b>Причина:</b> {html.escape(result['summary'])}\n\n"
        f"🛠 <b>Рекомендация:</b>\n{html.escape(result['advice'])}"
    )


@router.callback_query(F.data.startswith("srv_ftplog:"))
async def cb_srv_ftplog(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return
    if not srv.get("ftp_host"):
        await call.answer("FTP не настроен. Подключи Read-Only FTP в «⚙️ Доступы / Пароли» или пришли лог вручную в «🩺 Доктор крашей».", show_alert=True)
        return

    await call.answer("Читаю свежий error-лог по FTP...")
    ok, filename, content = await fetch_latest_error_log_ftp(srv)
    if not ok:
        await call.message.answer(f"❌ {html.escape(content)}")
        return
    if not content.strip():
        await call.message.answer(f"✅ На сервере <b>{html.escape(srv['name'])}</b> файлов <code>error_*.log</code> не найдено — всё чисто!")
        return

    is_pro = await db.is_pro(call.from_user.id)
    res = await analyze_crash_log(content, use_ai=is_pro)
    plugin = res["plugin_name"]

    kb = None
    if plugin:
        safe_plg = plugin[:40]
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(
                    text=f"🛑 Отключить {safe_plg} и перезапустить",
                    callback_data=f"displg:{sid}:{safe_plg}",
                )
            ]]
        )

    await call.message.answer(
        f"🩺 <b>Свежий лог {html.escape(filename)}</b> ({html.escape(srv['name'])})\n"
        f"🧩 Плагин: <code>{html.escape(plugin or 'не определён')}</code>\n"
        f"📌 Причина: {html.escape(res['summary'])}\n\n"
        f"🛠 {html.escape(res['advice'])}",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("displg:"))
async def cb_disable_plugin(call: CallbackQuery) -> None:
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
        extra = "\n🔄 Команда перезапуска (restart) отправлена по RCON." if r_ok else "\n⚠️ RCON не ответил — перезапусти сервер вручную."
    await call.message.answer(f"{'✅' if ok else '❌'} {html.escape(msg)}{extra}")


# ==============================================================================
# 3. ОПТИМИЗАТОР FASTDL (.BZ2, .WAV, .MDL, .ZIP + .RES)
# ==============================================================================

@router.message(F.text == "📦 FastDL Оптимизатор")
async def menu_fastdl(message: Message, state: FSMContext) -> None:
    await state.set_state(BotStates.wait_fastdl_file)
    is_pro = await db.is_pro(message.from_user.id)
    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    zip_hint = "или целый <code>.zip</code> архив (пакетно + авто-генерация <code>.res</code>)" if is_pro else "(пакетный <code>.zip</code> доступен в ⚡ PRO)"
    await message.answer(
        "📦 <b>Оптимизатор FastDL для CS 1.6</b>\n\n"
        f"Пришли файл (<code>.mdl</code>, <code>.wav</code>, <code>.mp3</code>, <code>.bsp</code>, <code>.spr</code>, <code>.wad</code>) {zip_hint}.\n"
        f"Максимальный размер: <b>{max_mb} МБ</b>.\n\n"
        "• <code>.wav</code> автоматически перегоняется в <code>22050 Hz / 16-bit / mono</code>\n"
        "• <code>.mdl</code> проверяется на вес и нагрузку на FPS\n"
        "• Всё сжимается в <code>.bz2</code> (максимальное сжатие)",
        reply_markup=cancel_kb(),
    )


@router.message(BotStates.wait_fastdl_file)
async def fsm_process_fastdl(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.document:
        await message.answer("Отправь файл как документ (без сжатия Telegram).")
        return

    user_id = message.from_user.id
    is_pro = await db.is_pro(user_id)
    doc = message.document
    filename = doc.file_name or "file.bin"
    ext = os.path.splitext(filename)[1].lower()

    if ext == ".zip" and not is_pro:
        await message.answer("🔒 Пакетная обработка <code>.zip</code> архивов с генерацией <code>.res</code> доступна в тарифе ⚡ <b>PRO</b>. На Free отправляй файлы поштучно.")
        return

    if not is_pro:
        used_today = await db.count_usage_since(user_id, "fastdl", hours=24)
        if used_today >= config.FREE_FASTDL_DAILY_LIMIT:
            await state.clear()
            await message.answer(
                f"⏳ Лимит Free-тарифа ({config.FREE_FASTDL_DAILY_LIMIT} файлов в сутки) исчерпан. Подключи ⚡ <b>PRO</b> для безлимита."
            )
            return

    max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
    if doc.file_size and doc.file_size > max_mb * 1024 * 1024:
        await message.answer(f"Файл слишком большой! Твой лимит: {max_mb} МБ.")
        return

    wait_msg = await message.answer("⚙️ Обрабатываю и сжимаю для FastDL (очередь защищена от перегрузки)...")
    try:
        file_obj = await bot.get_file(doc.file_id)
        buf = await bot.download_file(file_obj.file_path)
        raw_bytes = buf.read()

        result = await optimize_fastdl_file(filename, raw_bytes)
        await db.log_usage(user_id, "fastdl")
        await state.clear()

        out_doc = BufferedInputFile(result["out_bytes"], filename=result["out_filename"])
        await message.answer_document(
            document=out_doc,
            caption=f"✅ <b>Готово для FastDL!</b>\n\n{html.escape(result['report'])}",
        )
        await wait_msg.delete()
    except Exception as e:
        logger.exception("FastDL error: %s", e)
        await wait_msg.edit_text(f"❌ Не удалось обработать файл: {html.escape(str(e))}")


# ==============================================================================
# 4. ТРЕКЕР РАСКРУТОК (БУСТЫ / VIP / TOP)
# ==============================================================================

@router.message(F.text == "🚀 Раскрутки")
async def menu_boosts(message: Message, state: FSMContext) -> None:
    await state.clear()
    servers = await db.get_user_servers(message.from_user.id)
    if not servers:
        await message.answer("Сначала добавь хотя бы один сервер в разделе «🖥 Мои серверы».")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🚀 {s['name']}", callback_data=f"srv_boosts:{s['id']}")]
            for s in servers
        ]
    )
    await message.answer("Выбери сервер для просмотра и добавления раскруток:", reply_markup=kb)


@router.callback_query(F.data.startswith("srv_boosts:"))
async def cb_srv_boosts(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    boosts = await db.get_server_boosts(sid, limit=8)
    lines = [f"🚀 <b>Раскрутки сервера {html.escape(srv['name'])}</b>\n"]
    if not boosts:
        lines.append("Пока нет записей. Нажми кнопку ниже, когда купишь буст/VIP в мониторинге — бот замерит реальный прирост онлайна.")
    else:
        for b in boosts:
            st = "🟢 Активен" if b["is_active"] else "🏁 Завершён"
            gain = max(0, int(b["peak_players"]) - int(b["players_before"]))
            lines.append(
                f"• <b>{html.escape(b['service_name'])}</b> ({b['cost_rub']:.0f} ₽) — {st}\n"
                f"  До: {b['players_before']} → Пик: <b>{b['peak_players']}</b> (+{gain})"
            )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Записать новый буст / VIP", callback_data=f"boost_add:{sid}")],
            [InlineKeyboardButton(text="⬅️ Назад к серверу", callback_data=f"srv_view:{sid}")],
        ]
    )
    await call.message.edit_text("\n".join(lines), reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("boost_add:"))
async def cb_boost_add(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    is_pro = await db.is_pro(call.from_user.id)
    if not is_pro:
        existing = [b for b in await db.get_server_boosts(sid, limit=20) if b["is_active"]]
        if len(existing) >= 1:
            await call.answer("На Free можно отслеживать 1 активный буст. Подключи PRO для безлимита!", show_alert=True)
            return

    await state.set_state(BotStates.boost_service)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        "🚀 <b>Новый буст (Шаг 1/3)</b>\nВведи название мониторинга и услугу (например: <code>Top-MS VIP</code>):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.boost_service)
async def fsm_boost_service(message: Message, state: FSMContext) -> None:
    await state.update_data(service_name=(message.text or "").strip()[:50])
    await state.set_state(BotStates.boost_cost)
    await message.answer("💵 <b>Шаг 2/3:</b> Введи стоимость в рублях (например: <code>500</code>):", reply_markup=cancel_kb())


@router.message(BotStates.boost_cost)
async def fsm_boost_cost(message: Message, state: FSMContext) -> None:
    try:
        cost = float((message.text or "").replace(",", ".").strip())
    except ValueError:
        await message.answer("Введи число (например: <code>500</code>):")
        return
    await state.update_data(cost_rub=cost)
    await state.set_state(BotStates.boost_hours)
    await message.answer("⏳ <b>Шаг 3/3:</b> На сколько <b>часов</b> куплена услуга? (например: <code>24</code> или <code>720</code> для 30 дней):", reply_markup=cancel_kb())


@router.message(BotStates.boost_hours)
async def fsm_boost_hours(message: Message, state: FSMContext) -> None:
    try:
        hours = int((message.text or "").strip())
        if hours <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введи целое число часов (например: <code>24</code>):")
        return

    data = await state.get_data()
    sid = data["sid"]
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
    await message.answer(
        f"✅ <b>Раскрутка зафиксирована!</b>\n"
        f"Сервис: <b>{html.escape(data['service_name'])}</b> ({data['cost_rub']:.0f} ₽, {hours} ч.)\n"
        f"Стартовый онлайн: <b>{players_before}</b>\n\n"
        "Я напомню за 6 часов до окончания и пришлю полный отчёт по приросту и цене за игрока.",
        reply_markup=server_card_kb(srv),
    )


# ==============================================================================
# 5. КАРМАННЫЙ ПАТРУЛЬ (СКАЧИВАНИЕ .SMA, ГОТОВЫЙ AMXX.CFG, КНОПКИ БАНА/КИКА)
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


@router.callback_query(F.data.startswith("srv_patrol:"))
async def cb_srv_patrol(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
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

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 Скачать плагин tg_patrol_bridge.sma", callback_data=f"dl_sma:{sid}")],
            [InlineKeyboardButton(text="⬅️ Назад к серверу", callback_data=f"srv_view:{sid}")],
        ]
    )
    await call.message.edit_text(
        f"🛡 <b>Карманный патруль — {html.escape(srv['name'])}</b>\n\n"
        f"💬 <b>Чат админов:</b> {chat_info}\n\n"
        "<b>Как установить на сервер CS 1.6 (ReHLDS / AMXX):</b>\n"
        "1. Нажми кнопку ниже и скачай открытый исходник <code>tg_patrol_bridge.sma</code>.\n"
        "2. Убедись, что на сервере установлен модуль <b>gRIP</b> (<code>grip_amxx</code>), и скомпилируй плагин.\n"
        "3. Пропиши <code>tg_patrol_bridge.amxx</code> в <code>plugins.ini</code>.\n"
        "4. Вставь готовые строки в конец <code>cstrike/addons/amxmodx/configs/amxx.cfg</code>:\n\n"
        f"<pre>{html.escape(cfg_block)}</pre>",
        reply_markup=kb,
    )
    await call.answer()


@router.callback_query(F.data.startswith("dl_sma:"))
async def cb_download_sma(call: CallbackQuery) -> None:
    sid = int(call.data.split(":")[1])
    srv = await db.get_server(sid)
    if not srv or srv["owner_id"] != call.from_user.id:
        await call.answer("Сервер не найден.", show_alert=True)
        return

    candidates = [config.PATROL_SMA_PATH, "tg_patrol_bridge.sma"]
    found_path = next((p for p in candidates if os.path.exists(p)), None)
    if not found_path:
        await call.answer("Файл tg_patrol_bridge.sma ещё не загружен владельцем бота на сервер.", show_alert=True)
        return

    cfg_block = _build_amxx_cfg_block(srv)
    await call.answer("Отправляю исходник плагина...")
    await call.message.answer_document(
        document=FSInputFile(found_path, filename="tg_patrol_bridge.sma"),
        caption=(
            f"📥 <b>Открытый плагин для {html.escape(srv['name'])}</b>\n\n"
            "Скомпилируй его (требуется модуль <b>gRIP</b>) и добавь в <code>amxx.cfg</code>:\n"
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
        f"✅ Этот чат (<code>{message.chat.id}</code>) привязан как админ-чат для <b>{html.escape(srv['name'])}</b>!\n\n"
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
        await call.answer("Нет прав на управление этим сервером.", show_alert=True)
        return

    if not srv.get("rcon_password"):
        await call.answer("Для удалённого бана/кика кнопкой нужно задать RCON в настройках сервера.", show_alert=True)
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
            f"🛡 Админ <b>{html.escape(call.from_user.full_name)}</b> выполнил <code>{action}</code> для <code>{html.escape(target)}</code>."
        )
    else:
        await call.answer(f"Ошибка RCON: {resp[:150]}", show_alert=True)


# ==============================================================================
# 6. АВТОДОНАТ VIP (НАСТРОЙКА ВЛАДЕЛЬЦЕМ + ПОКУПКА ИГРОКАМИ ЧЕРЕЗ STARS)
# ==============================================================================

@router.message(F.text == "💎 Автодонат VIP")
async def menu_vip_owner(message: Message, state: FSMContext) -> None:
    await state.clear()
    servers = await db.get_user_servers(message.from_user.id)
    if not servers:
        await message.answer("Сначала добавь сервер в разделе «🖥 Мои серверы».")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"💎 {s['name']}", callback_data=f"srv_vip:{s['id']}")]
            for s in servers
        ]
    )
    await message.answer("Выбери сервер для настройки магазина VIP:", reply_markup=kb)


@router.callback_query(F.data.startswith("srv_vip:"))
async def cb_srv_vip(call: CallbackQuery, bot: Bot) -> None:
    sid = int(call.data.split(":")[1])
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
        "<i>Размести её в чате сервера, MOTD или группе ВК. За 48 часов до конца VIP бот сам напишет игроку с предложением продлить.</i>\n",
    ]
    rows = []
    if not products:
        lines.append("Товаров пока нет.")
    else:
        lines.append("<b>Активные привилегии:</b>")
        for p in products:
            lines.append(f"• <b>{html.escape(p['title'])}</b> — флаги <code>{p['flags']}</code>, {p['days']} дн., <b>{p['price_stars']} ⭐</b>")
            rows.append([
                InlineKeyboardButton(text=f"🗑 Удалить «{p['title']}»", callback_data=f"vip_del:{sid}:{p['id']}")
            ])

    rows.append([InlineKeyboardButton(text="➕ Добавить привилегию", callback_data=f"vip_add:{sid}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к серверу", callback_data=f"srv_view:{sid}")])

    await call.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.startswith("vip_del:"))
async def cb_vip_del(call: CallbackQuery, bot: Bot) -> None:
    _, sid_str, pid_str = call.data.split(":")
    await db.delete_vip_product(int(pid_str), int(sid_str))
    await call.answer("Привилегия удалена.")
    call.data = f"srv_vip:{sid_str}"
    await cb_srv_vip(call, bot)


@router.callback_query(F.data.startswith("vip_add:"))
async def cb_vip_add(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    if not await db.is_pro(call.from_user.id):
        await call.answer("Модуль автодоната VIP доступен в тарифе ⚡ PRO!", show_alert=True)
        return
    await state.set_state(BotStates.vip_title)
    await state.update_data(sid=sid)
    await call.message.edit_text(
        "💎 <b>Новая привилегия (Шаг 1/4)</b>\nВведи название (например: <code>VIP Gold</code>):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.vip_title)
async def fsm_vip_title(message: Message, state: FSMContext) -> None:
    await state.update_data(title=(message.text or "").strip()[:40])
    await state.set_state(BotStates.vip_flags)
    await message.answer("🏳️ <b>Шаг 2/4:</b> Введи AMXX-флаги доступа (например: <code>t</code> или <code>bit</code>):", reply_markup=cancel_kb())


@router.message(BotStates.vip_flags)
async def fsm_vip_flags(message: Message, state: FSMContext) -> None:
    flags = re.sub(r"[^a-zA-Z]", "", (message.text or "").strip())
    if not flags:
        await message.answer("Введи латинские буквы флагов (например: <code>t</code>):")
        return
    await state.update_data(flags=flags)
    await state.set_state(BotStates.vip_days)
    await message.answer("📅 <b>Шаг 3/4:</b> На сколько дней выдаётся привилегия? (например: <code>30</code>):", reply_markup=cancel_kb())


@router.message(BotStates.vip_days)
async def fsm_vip_days(message: Message, state: FSMContext) -> None:
    try:
        days = int((message.text or "").strip())
        if days <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введи целое число дней (например: <code>30</code>):")
        return
    await state.update_data(days=days)
    await state.set_state(BotStates.vip_price_stars)
    await message.answer("⭐ <b>Шаг 4/4:</b> Цена в Telegram Stars (например: <code>100</code>):", reply_markup=cancel_kb())


@router.message(BotStates.vip_price_stars)
async def fsm_vip_price_stars(message: Message, state: FSMContext) -> None:
    try:
        stars = int((message.text or "").strip())
        if stars <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введи целое число Stars (например: <code>100</code>):")
        return

    data = await state.get_data()
    sid = data["sid"]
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
    await message.answer(
        f"✅ Привилегия <b>{html.escape(data['title'])}</b> добавлена! Метод автовыдачи: <code>{method.upper()}</code>.",
        reply_markup=server_card_kb(srv),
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
        "Выбери нужный тариф — выдача на сервере происходит автоматически после оплаты:",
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
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.buy_vip_auth)
async def fsm_buy_vip_auth(message: Message, state: FSMContext) -> None:
    auth = (message.text or "").strip().replace('"', "")[:40]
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
            "🔑 Придумай пароль для входа по нику (нужно будет прописать в консоли <code>setinfo _pw ПАРОЛЬ</code>):",
            reply_markup=cancel_kb(),
        )


@router.message(BotStates.buy_vip_pass)
async def fsm_buy_vip_pass(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip().replace('"', "")[:24]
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
# 7. ТАРИФ PRO, БЕЗОПАСНОСТЬ И ОПЛАТЫ (СБП + TELEGRAM STARS + CRYPTOBOT)
# ==============================================================================

@router.message(F.text == "⚡ PRO / Безопасность")
async def menu_pro_security(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = message.from_user.id
    user = await db.get_user(user_id)
    is_pro = await db.is_pro(user_id)

    status_block = "🆓 Текущий тариф: <b>Free</b>"
    if is_pro and user and user.get("pro_until"):
        dt = datetime.fromisoformat(user["pro_until"]).strftime("%d.%m.%Y %H:%M UTC")
        status_block = f"⚡ Текущий тариф: <b>PRO активен до {dt}</b>"

    text = (
        f"{status_block}\n\n"
        "🔒 <b>Как устроена безопасность:</b>\n"
        "• <b>Уровень 0 (по умолчанию):</b> только публичный <code>IP:PORT</code> — взломать сервер невозможно.\n"
        "• <b>Уровень 1:</b> Read-Only FTP только на папку <code>logs</code> и открытый <code>.sma</code> плагин.\n"
        "• <b>Уровень 2 (по желанию):</b> RCON / MySQL шифруются в базе (Fernet AES) и удаляются в 1 клик.\n\n"
        "⚡ <b>Что даёт подписка PRO на 30 дней:</b>\n"
        f"• До {config.PRO_SERVER_LIMIT} серверов и опрос каждые 2 минуты\n"
        "• Тревоги при резком обвале онлайна (−40%)\n"
        "• Авто-чтение FTP-логов и глубокий ИИ-разбор крашей\n"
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
            text=f"⭐ Купить за Telegram Stars ({config.PRO_PRICE_STARS} ⭐)",
            callback_data="buy_pro_stars",
        )
    ])
    if config.CRYPTOBOT_TOKEN:
        rows.append([
            InlineKeyboardButton(
                text=f"🪙 Купить через CryptoBot ({config.PRO_PRICE_USD} USDT)",
                callback_data="buy_pro_crypto",
            )
        ])

    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


# --- Оплата PRO переводом по СБП (с проверкой чека в админке) ---

@router.callback_query(F.data == "buy_pro_sbp")
async def cb_buy_pro_sbp(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BotStates.wait_sbp_receipt)
    await call.message.answer(
        f"💳 <b>Оплата PRO-подписки по СБП ({config.PRO_DAYS} дн.)</b>\n\n"
        f"• Сумма к переводу: <b>{config.PRO_PRICE_RUB} ₽</b>\n"
        f"• Номер телефона (СБП): <code>{html.escape(config.SBP_PHONE)}</code>\n"
        f"• Банк: <b>{html.escape(config.SBP_BANK)}</b>\n"
        f"• Получатель: <b>{html.escape(config.SBP_RECIPIENT)}</b>\n\n"
        "📸 <b>После перевода отправь сюда скриншот чека (или PDF-квитанцию).</b>\n"
        "Администратор проверит перевод и активирует PRO в течение нескольких минут.",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.wait_sbp_receipt)
async def fsm_sbp_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.photo and not message.document:
        await message.answer("Пришли скриншот чека (фотографией) или PDF-файл квитанции.")
        return

    user = message.from_user
    await state.clear()

    admin_kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text=f"✅ Подтвердить (+{config.PRO_DAYS} дн. PRO)",
                callback_data=f"sbp_ok:{user.id}",
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"sbp_no:{user.id}",
            ),
        ]]
    )
    uname = f"@{user.username}" if user.username else "без username"
    caption = (
        f"💳 <b>Новая оплата PRO по СБП ({config.PRO_PRICE_RUB} ₽)</b>\n"
        f"👤 Пользователь: <b>{html.escape(user.full_name)}</b> ({uname})\n"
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

    await message.answer(
        "✅ <b>Чек отправлен на проверку!</b>\n"
        "Как только перевод будет подтверждён, бот пришлёт уведомление об активации ⚡ <b>PRO</b>."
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
        "Если перевод точно ушёл — проверь реквизиты и отправь чек ещё раз через раздел «⚡ PRO / Безопасность».",
    )


# --- Telegram Stars и CryptoBot ---

@router.callback_query(F.data == "buy_pro_stars")
async def cb_buy_pro_stars(call: CallbackQuery) -> None:
    await call.message.answer_invoice(
        title=f"PRO-подписка на {config.PRO_DAYS} дней",
        description="До 10 серверов, ИИ-разбор логов, обвал онлайна, пакетный FastDL и автодонат VIP.",
        payload=f"pro|{call.from_user.id}|{config.PRO_DAYS}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label="PRO-тариф (30 дн.)", amount=config.PRO_PRICE_STARS)],
    )
    await call.answer()


@router.callback_query(F.data == "buy_pro_crypto")
async def cb_buy_pro_crypto(call: CallbackQuery) -> None:
    inv = await create_cryptobot_invoice(
        config.PRO_PRICE_USD,
        f"PRO-подписка CS Helper ({config.PRO_DAYS} дн.)",
        f"pro|{call.from_user.id}",
    )
    if not inv:
        await call.answer("Не удалось создать счёт CryptoBot. Попробуй СБП или Telegram Stars.", show_alert=True)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=inv["bot_invoice_url"])],
            [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"chk_crypto:{inv['invoice_id']}")],
        ]
    )
    await call.message.answer(
        f"🪙 Счёт на <b>{config.PRO_PRICE_USD} USDT</b> создан. После оплаты нажми «Проверить оплату»:",
        reply_markup=kb,
    )
    await call.answer()


@router.callback_query(F.data.startswith("chk_crypto:"))
async def cb_chk_crypto(call: CallbackQuery) -> None:
    invoice_id = int(call.data.split(":")[1])
    status = await check_cryptobot_invoice(invoice_id)
    if status == "paid":
        until = await db.grant_pro(call.from_user.id, config.PRO_DAYS)
        dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")
        await call.message.edit_text(f"🎉 Оплата подтверждена! Тариф ⚡ <b>PRO</b> активирован до <b>{dt}</b>.")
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
        await message.answer(f"🎉 Спасибо за оплату! Тариф ⚡ <b>PRO</b> активирован до <b>{dt}</b>.")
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
                "✅ Оплата прошла успешно! Автовыдача временно недоступна — владелец сервера получил уведомление и выдаст права вручную."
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

def is_bot_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    await state.clear()
    st = await db.get_bot_stats()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💾 Скачать бэкап SQLite (.db)", callback_data="adm_backup")],
            [InlineKeyboardButton(text="⚡ Выдать PRO пользователю", callback_data="adm_grant_pro")],
            [InlineKeyboardButton(text="📢 Рассылка всем", callback_data="adm_broadcast")],
        ]
    )
    await message.answer(
        "🛠 <b>Админ-панель бота</b>\n\n"
        f"👤 Пользователей: <b>{st['users']}</b> (PRO: <b>{st['pro_users']}</b>)\n"
        f"🖥 Серверов: <b>{st['servers']}</b>\n"
        f"🚀 Активных бустов: <b>{st['active_boosts']}</b>\n"
        f"💎 Продаж VIP: <b>{st['vip_sales']}</b>\n"
        f"🩺 Разобрано крашей: <b>{st['crashes']}</b>",
        reply_markup=kb,
    )


@router.callback_query(F.data == "adm_backup")
async def cb_adm_backup(call: CallbackQuery) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    if not os.path.exists(config.DB_PATH):
        await call.answer("Файл базы данных не найден.", show_alert=True)
        return
    await call.answer("Отправляю файл базы...")
    await call.message.answer_document(
        document=FSInputFile(config.DB_PATH),
        caption=f"💾 Ручной бэкап базы <code>{config.DB_PATH}</code> ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
    )


@router.callback_query(F.data == "adm_grant_pro")
async def cb_adm_grant_pro(call: CallbackQuery, state: FSMContext) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_grant_pro)
    await call.message.answer("Введи <code>USER_ID ДНИ</code> через пробел (например: <code>123456789 30</code>):", reply_markup=cancel_kb())
    await call.answer()


@router.message(BotStates.admin_grant_pro)
async def fsm_adm_grant_pro(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("Неверный формат. Введи: <code>USER_ID ДНИ</code>")
        return
    uid, days = int(parts[0]), int(parts[1])
    await state.clear()
    until = await db.grant_pro(uid, days)
    dt = datetime.fromisoformat(until).strftime("%d.%m.%Y")
    await message.answer(f"✅ Пользователю <code>{uid}</code> выдан PRO на {days} дн. (до {dt}).")
    await safe_send_message(bot, uid, f"🎁 Тебе активирована подписка ⚡ <b>PRO</b> до <b>{dt}</b>!")


@router.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    if not is_bot_admin(call.from_user.id):
        return
    await state.set_state(BotStates.admin_broadcast)
    await call.message.answer("📢 Введи текст рассылки (поддерживается HTML-разметка):", reply_markup=cancel_kb())
    await call.answer()


@router.message(BotStates.admin_broadcast)
async def fsm_adm_broadcast(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_bot_admin(message.from_user.id):
        return
    text = message.text or ""
    await state.clear()
    users = await db.get_all_user_ids()
    sent = 0
    for uid in users:
        if await safe_send_message(bot, uid, text):
            sent += 1
    await message.answer(f"📢 Рассылка завершена: доставлено <b>{sent}</b> из <b>{len(users)}</b>.")


# ==============================================================================
# ТОЧКА ВХОДА
# ==============================================================================

async def main() -> None:
    await db.init()

    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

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