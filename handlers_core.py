import html
import logging
import os
import re

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot_shared import (
    BotStates,
    cancel_kb,
    db,
    format_ai_html,
    home_kb,
    is_bot_admin,
    last_menu_msg,
    remove_legacy_reply_kb,
    render_main_menu,
    render_server_card,
    render_servers_list,
    show_public_vip_shop,
    try_delete,
    update_screen,
)
from config import config
from cs_engine import (
    analyze_crash_log,
    disable_plugin_ftp,
    fetch_latest_error_log_ftp,
    optimize_fastdl_file,
    query_server_a2s,
    send_hl1_rcon,
    vault,
)

logger = logging.getLogger("cs_pilot.core")
router = Router()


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


# ==============================================================================
# 1. МОИ СЕРВЕРЫ (БЕСПАРОЛЬНОЕ ДОБАВЛЕНИЕ, СТАТУС, ИГРОКИ)
# ==============================================================================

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
    await update_screen(bot, user_id, f"✅ <b>Сервер добавлен!</b>\n\n{card_text}", kb)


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


# ==============================================================================
# 2. ДОСТУПЫ, ПОДТВЕРЖДЕНИЕ ОПАСНЫХ ДЕЙСТВИЙ И RCON-КОНСОЛЬ
# ==============================================================================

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
    if not srv:
        return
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
    if not srv:
        return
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
    if not srv:
        return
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
# 3. ДОКТОР КРАШЕЙ (ИИ-РАЗБОР ЛОГОВ И .SMA + FTP)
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
        safe_plg = plugin[:40].replace(":", "")
        rows.append([
            InlineKeyboardButton(
                text=f"🛑 Отключить {safe_plg} и restart",
                callback_data=f"displg:{sid}:{safe_plg}",
            )
        ])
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
# 4. ОПТИМИЗАТОР FASTDL (.BZ2, .WAV, .MDL, .ZIP + .RES)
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