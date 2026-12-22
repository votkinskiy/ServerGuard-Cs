import asyncio
import base64
import bz2
import ftplib
import hashlib
import io
import json
import logging
import os
import re
import socket
import struct
import time
import wave
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import a2s
import aiohttp
import aiomysql
from cryptography.fernet import Fernet, InvalidToken

from config import config

try:
    import audioop
except ImportError:
    audioop = None

logger = logging.getLogger("cs_pilot.engine")


# ==============================================================================
# 1. ШИФРОВАНИЕ ПАРОЛЕЙ (FERNET)
# ==============================================================================

class SecretVault:
    """Шифрует RCON/FTP/MySQL пароли перед сохранением в SQLite."""

    def __init__(self, secret_phrase: str):
        digest = hashlib.sha256(secret_phrase.encode("utf-8")).digest()
        fernet_key = base64.urlsafe_b64encode(digest)
        self._fernet = Fernet(fernet_key)

    def encrypt(self, plain_text: str) -> str:
        if not plain_text:
            return ""
        if plain_text.startswith("enc::"):
            return plain_text
        token = self._fernet.encrypt(plain_text.encode("utf-8")).decode("utf-8")
        return f"enc::{token}"

    def decrypt(self, stored_text: str) -> str:
        if not stored_text:
            return ""
        if not stored_text.startswith("enc::"):
            return stored_text
        raw_token = stored_text[5:].encode("utf-8")
        try:
            return self._fernet.decrypt(raw_token).decode("utf-8")
        except InvalidToken:
            return ""


vault = SecretVault(config.ENCRYPTION_KEY)


# ==============================================================================
# 2. МОНИТОРИНГ СЕРВЕРА ПО A2S (БЕЗ ПАРОЛЕЙ)
# ==============================================================================

async def query_server_a2s(
    ip: str, port: int, timeout: float = 3.0, with_players: bool = False
) -> Dict[str, Any]:
    address = (ip, int(port))
    try:
        info = await a2s.ainfo(address, timeout=timeout)
        players_list: List[Dict[str, Any]] = []
        if with_players:
            try:
                raw_players = await a2s.aplayers(address, timeout=timeout)
                for p in raw_players:
                    if p.name:
                        players_list.append({
                            "name": p.name,
                            "score": p.score,
                            "duration": int(p.duration),
                        })
            except Exception:
                pass

        bots = getattr(info, "bot_count", 0) or 0
        total_players = getattr(info, "player_count", 0) or 0
        human_players = max(0, total_players - bots)

        return {
            "online": True,
            "name": getattr(info, "server_name", "CS 1.6 Server"),
            "map": getattr(info, "map_name", "unknown"),
            "players": total_players,
            "human_players": human_players,
            "bots": bots,
            "max_players": getattr(info, "max_players", 32),
            "player_list": players_list,
        }
    except Exception as e:
        return {
            "online": False,
            "error": str(e),
            "players": 0,
            "human_players": 0,
            "bots": 0,
            "max_players": 0,
            "map": "",
            "name": "",
            "player_list": [],
        }


# ==============================================================================
# 3. НАТИВНЫЙ HL1 (GOLDSRC) UDP RCON ДЛЯ CS 1.6
# ==============================================================================

def _sync_hl1_rcon(ip: str, port: int, password: str, command: str, timeout: float = 3.0) -> Tuple[bool, str]:
    if not password:
        return False, "RCON-пароль не задан для этого сервера."

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    addr = (ip, int(port))
    try:
        sock.sendto(b"\xff\xff\xff\xffchallenge rcon\n", addr)
        data, _ = sock.recvfrom(4096)
        text = data.decode("utf-8", errors="replace")
        match = re.search(r"challenge rcon\s+(\d+)", text)
        if not match:
            return False, f"Сервер не выдал RCON challenge: {text.strip()}"

        challenge = match.group(1)
        payload = f'\xff\xff\xff\xffrcon {challenge} "{password}" {command}\n'.encode("utf-8")
        sock.sendto(payload, addr)

        chunks: List[str] = []
        sock.settimeout(0.7)
        while True:
            try:
                resp, _ = sock.recvfrom(8192)
                if resp.startswith(b"\xff\xff\xff\xffl"):
                    resp = resp[5:]
                elif resp.startswith(b"\xff\xff\xff\xff"):
                    resp = resp[4:]
                chunks.append(resp.decode("utf-8", errors="replace"))
            except socket.timeout:
                break

        result = "".join(chunks).strip()
        if "Bad rcon_password" in result:
            return False, "Неверный RCON-пароль."
        return True, result or "Команда выполнена (сервер вернул пустой ответ)."
    except socket.timeout:
        return False, "Таймаут подключения к серверу по RCON (проверь IP/порт или файрвол)."
    except Exception as e:
        return False, f"Ошибка RCON: {e}"
    finally:
        sock.close()


async def send_hl1_rcon(ip: str, port: int, encrypted_password: str, command: str) -> Tuple[bool, str]:
    plain_pass = vault.decrypt(encrypted_password)
    return await asyncio.to_thread(_sync_hl1_rcon, ip, port, plain_pass, command)


# ==============================================================================
# 4. FTP-МЕНЕДЖЕР (ЧТЕНИЕ ЛОГОВ, ОТКЛЮЧЕНИЕ ПЛАГИНА, ВЫДАЧА VIP В USERS.INI)
# ==============================================================================

def _ftp_connect(host: str, port: int, user: str, password: str) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(host, int(port or 21), timeout=8)
    ftp.login(user, password)
    ftp.set_pasv(True)
    return ftp


def _sync_fetch_latest_error_log(
    host: str, port: int, user: str, password: str, ftp_root: str
) -> Tuple[bool, str, str]:
    logs_dir = f"{ftp_root.rstrip('/')}/addons/amxmodx/logs"
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(logs_dir)
        files = ftp.nlst()
        error_logs = sorted(
            [f for f in files if os.path.basename(f).startswith("error_") and f.endswith(".log")],
            reverse=True,
        )
        if not error_logs:
            return True, "", ""

        latest = os.path.basename(error_logs[0])
        buf = io.BytesIO()
        ftp.retrbinary(f"RETR {latest}", buf.write)
        content = buf.getvalue().decode("utf-8", errors="replace")
        return True, latest, content[-4500:]
    except Exception as e:
        return False, "", f"Ошибка FTP: {e}"
    finally:
        if ftp:
            try:
                ftp.quit()
            except Exception:
                pass


async def fetch_latest_error_log_ftp(server: Dict[str, Any]) -> Tuple[bool, str, str]:
    if not server.get("ftp_host") or not server.get("ftp_user"):
        return False, "", "FTP-доступ не настроен."
    ftp_pass = vault.decrypt(server.get("ftp_pass", ""))
    return await asyncio.to_thread(
        _sync_fetch_latest_error_log,
        server["ftp_host"],
        server.get("ftp_port", 21),
        server["ftp_user"],
        ftp_pass,
        server.get("ftp_root", "/cstrike"),
    )


def _sync_disable_plugin_ftp(
    host: str, port: int, user: str, password: str, ftp_root: str, plugin_name: str
) -> Tuple[bool, str]:
    configs_dir = f"{ftp_root.rstrip('/')}/addons/amxmodx/configs"
    target = plugin_name.strip().lower()
    if not target.endswith(".amxx"):
        target += ".amxx"

    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(configs_dir)
        buf = io.BytesIO()
        ftp.retrbinary("RETR plugins.ini", buf.write)
        lines = buf.getvalue().decode("utf-8", errors="replace").splitlines()

        changed = False
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith(";"):
                first_token = stripped.split()[0].lower()
                if first_token == target:
                    new_lines.append(f";[DisabledByBot] {line}")
                    changed = True
                    continue
            new_lines.append(line)

        if not changed:
            return False, f"Плагин {target} не найден активным в plugins.ini (возможно, уже отключён или прописан в plugins-*.ini)."

        out = io.BytesIO(("\n".join(new_lines) + "\n").encode("utf-8"))
        ftp.storbinary("STOR plugins.ini", out)
        return True, f"Плагин {target} закомментирован в plugins.ini."
    except Exception as e:
        return False, f"Ошибка записи plugins.ini по FTP: {e}"
    finally:
        if ftp:
            try:
                ftp.quit()
            except Exception:
                pass


async def disable_plugin_ftp(server: Dict[str, Any], plugin_name: str) -> Tuple[bool, str]:
    if not server.get("ftp_host") or not server.get("ftp_user"):
        return False, "FTP-доступ не настроен."
    ftp_pass = vault.decrypt(server.get("ftp_pass", ""))
    return await asyncio.to_thread(
        _sync_disable_plugin_ftp,
        server["ftp_host"],
        server.get("ftp_port", 21),
        server["ftp_user"],
        ftp_pass,
        server.get("ftp_root", "/cstrike"),
        plugin_name,
    )


def _sync_add_vip_users_ini(
    host: str,
    port: int,
    user: str,
    password: str,
    ftp_root: str,
    player_auth: str,
    player_pass: str,
    flags: str,
    comment: str,
) -> Tuple[bool, str]:
    configs_dir = f"{ftp_root.rstrip('/')}/addons/amxmodx/configs"
    acc_flags = "ce" if player_auth.upper().startswith("STEAM_") else "a"
    safe_pass = "" if acc_flags == "ce" else player_pass
    new_entry = f'"{player_auth}" "{safe_pass}" "{flags}" "{acc_flags}" ; {comment}'

    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(configs_dir)
        buf = io.BytesIO()
        ftp.retrbinary("RETR users.ini", buf.write)
        content = buf.getvalue().decode("utf-8", errors="replace").rstrip()
        updated = f"{content}\n{new_entry}\n"
        ftp.storbinary("STOR users.ini", io.BytesIO(updated.encode("utf-8")))
        return True, "Привилегия добавлена в users.ini."
    except Exception as e:
        return False, f"Ошибка записи users.ini: {e}"
    finally:
        if ftp:
            try:
                ftp.quit()
            except Exception:
                pass


async def deliver_vip_to_server(
    server: Dict[str, Any],
    player_auth: str,
    player_pass: str,
    flags: str,
    days: int,
    method: str = "ftp",
) -> Tuple[bool, str]:
    """Выдаёт VIP/админку через FTP (users.ini) или MySQL (amx_amxadmins) + amx_reloadadmins."""
    if method == "mysql" and server.get("mysql_host"):
        ok, msg = await add_vip_mysql(server, player_auth, player_pass, flags, days)
    else:
        if not server.get("ftp_host") or not server.get("ftp_user"):
            return False, "У сервера не настроен FTP/MySQL для автовыдачи."
        ftp_pass = vault.decrypt(server.get("ftp_pass", ""))
        comment = f"BotVIP {days}d"
        ok, msg = await asyncio.to_thread(
            _sync_add_vip_users_ini,
            server["ftp_host"],
            server.get("ftp_port", 21),
            server["ftp_user"],
            ftp_pass,
            server.get("ftp_root", "/cstrike"),
            player_auth,
            player_pass,
            flags,
            comment,
        )

    if ok and server.get("rcon_password"):
        await send_hl1_rcon(server["ip"], server["port"], server["rcon_password"], "amx_reloadadmins")
        msg += " Права обновлены на сервере (amx_reloadadmins)."
    return ok, msg


async def add_vip_mysql(
    server: Dict[str, Any], player_auth: str, player_pass: str, flags: str, days: int
) -> Tuple[bool, str]:
    mysql_pass = vault.decrypt(server.get("mysql_pass", ""))
    acc_flags = "ce" if player_auth.upper().startswith("STEAM_") else "a"
    now_ts = int(time.time())
    exp_ts = now_ts + days * 86400
    try:
        conn = await aiomysql.connect(
            host=server["mysql_host"],
            port=int(server.get("mysql_port") or 3306),
            user=server["mysql_user"],
            password=mysql_pass,
            db=server["mysql_db"],
            connect_timeout=6,
        )
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO amx_amxadmins
                        (username, password, access, flags, steamid, nickname, ashow, created, expired, days)
                    VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s, %s)
                    """,
                    (
                        player_auth,
                        player_pass if acc_flags == "a" else "",
                        flags,
                        acc_flags,
                        player_auth,
                        player_auth,
                        now_ts,
                        exp_ts,
                        days,
                    ),
                )
            await conn.commit()
            return True, "Привилегия записана в MySQL (amx_amxadmins)."
        finally:
            conn.close()
    except Exception as e:
        return False, f"Ошибка MySQL: {e}"


# ==============================================================================
# 5. «ДОКТОР КРАШЕЙ» (ИИ-РАЗБОР ЛОГОВ И .SMA + БАЗОВЫЙ СПРАВОЧНИК AMXX/REHLDS)
# ==============================================================================

KNOWN_CS16_ERRORS: List[Tuple[str, str, str]] = [
    (
        r"Run time error 4:\s*index out of bounds",
        "Выход за пределы массива (Run time error 4).",
        "Плагин обращается к несуществующему индексу игрока или массива. Проверь, хватает ли размера массива под 33 слота (32 игрока + 1) или обнови плагин.",
    ),
    (
        r"Run time error 10:\s*native error",
        "Ошибка вызова натива (Run time error 10).",
        "В функцию передан некорректный ID игрока/энтити или отключён зависимый модуль/плагин. Проверь порядок загрузки в plugins.ini.",
    ),
    (
        r"SZ_GetSpace:\s*overflow",
        "Переполнение сетевого буфера (SZ_GetSpace overflow).",
        "Плагин шлёт слишком много HUD/чат-сообщений или эффектов за один тик. Отключи недавно добавленный плагин с HUD/эффектами.",
    ),
    (
        r"PF_precache_model_I|512\s+limit|precaching",
        "Превышен лимит 512 прекешей движка GoldSrc.",
        "На сервере слишком много кастомных моделей/звуков/спрайтов. Удали часть скинов или используй плагин unprecacher.",
    ),
    (
        r"Invalid player id|Player out of range|Invalid entity",
        "Обращение к отключившемуся игроку или удалённой энтити.",
        "В коде плагина не хватает проверки is_user_connected(id) или is_valid_ent(ent).",
    ),
    (
        r"Plugin file open error|bad load",
        "Плагин не загрузился (bad load).",
        "Не хватает нужного модуля (ReAPI, HamSandwich, Fakemeta) или версия AMXX не совпадает с компилятором плагина.",
    ),
    (
        r"MySQL|Can't connect to MySQL|Lost connection to MySQL",
        "Обрыв связи с базой данных MySQL.",
        "Проверь доступность БД на хостинге, лимиты подключений и правильность данных в sql.cfg.",
    ),
]


def extract_plugin_name(log_text: str) -> str:
    matches = re.findall(r"\[([a-zA-Z0-9_\-\.]+\.amxx)\]", log_text)
    if matches:
        return matches[-1]
    matches2 = re.findall(r"([a-zA-Z0-9_\-\.]+\.amxx)", log_text)
    return matches2[-1] if matches2 else ""


async def _ask_ai_crash_analysis(log_text: str) -> Tuple[Optional[str], Optional[str]]:
    ai_key = (config.AI_API_KEY or "").strip()
    ai_url = (config.AI_BASE_URL or "").strip()
    ai_model = (config.AI_MODEL or "").strip()

    if not ai_key:
        return None, "Не задана переменная AI_API_KEY в настройках бота."
    if not ai_url:
        return None, "Не задана переменная AI_BASE_URL в настройках бота."

    # Определяем, прислали исходный код плагина (.sma) или лог ошибок
    is_sma_code = "#include" in log_text or "public plugin_init" in log_text

    if is_sma_code:
        prompt = (
            "Ты опытный разработчик плагинов AMX Mod X (Pawn) для CS 1.6 (ReHLDS). "
            "Проанализируй этот код плагина (.sma) и найди в нём ошибки, баги, "
            "выходы за пределы массивов, утечки памяти или причины падения сервера. "
            "Ответь структурированно на русском: 1) найденные ошибки и проблемные строки; "
            "2) как именно их исправить (с коротким примером кода). "
            "Не используй Markdown-разметку (никаких символов ` и **), пиши обычным текстом.\n\n"
            f"КОД ПЛАГИНА:\n{log_text[:6000]}"
        )
    else:
        prompt = (
            "Ты опытный технарь серверов CS 1.6 (ReHLDS, AMX Mod X). "
            "Кратко и по делу (4–6 предложений на русском) разбери этот лог сервера: "
            "1) какой именно плагин или модуль виноват; "
            "2) в чём точная техническая причина (если явных ошибок в хвосте лога нет — так и скажи); "
            "3) что конкретно сделать владельцу сервера для исправления. "
            "Не используй Markdown-разметку (никаких символов ` и **), пиши обычным текстом.\n\n"
            f"ЛОГ:\n{log_text[-3500:]}"
        )

    headers = {
        "Authorization": f"Bearer {ai_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": ai_model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 700,
        "temperature": 0.2,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
            async with session.post(ai_url, headers=headers, json=payload) as resp:
                raw_body = await resp.text()
                if resp.status != 200:
                    err_msg = f"Ошибка ИИ API (HTTP {resp.status}): {raw_body[:250]}"
                    logger.warning(err_msg)
                    return None, err_msg
                try:
                    data = json.loads(raw_body)
                except ValueError:
                    err_msg = f"Некорректный JSON-ответ от ИИ API (HTTP {resp.status}): {raw_body[:200]}"
                    logger.warning(err_msg)
                    return None, err_msg

                choices = data.get("choices") or []
                if not choices:
                    err_msg = f"Пустой ответ ИИ API: {str(data)[:250]}"
                    logger.warning(err_msg)
                    return None, err_msg
                msg = choices[0].get("message") or {}
                content = (msg.get("content") or "").strip()
                if not content:
                    err_msg = f"Модель вернула пустой текст: {str(msg)[:200]}"
                    logger.warning(err_msg)
                    return None, err_msg
                return content, None
    except Exception as e:
        err_msg = f"Не удалось подключиться к ИИ API: {e}"
        logger.warning(err_msg)
        return None, err_msg


async def analyze_crash_log(
    log_text: str, use_ai: bool = True, show_ai_error: bool = False
) -> Dict[str, Any]:
    clean_text = log_text.strip()
    clean_tail = clean_text[-3500:]
    signature = hashlib.md5(clean_tail[-500:].encode("utf-8", errors="ignore")).hexdigest()
    plugin_name = extract_plugin_name(clean_tail)

    matched_summary = ""
    matched_advice = ""
    for pattern, summary, advice in KNOWN_CS16_ERRORS:
        if re.search(pattern, clean_tail, re.IGNORECASE):
            matched_summary = summary
            matched_advice = advice
            break

    ai_text = None
    ai_error = None
    if use_ai:
        ai_text, ai_error = await _ask_ai_crash_analysis(clean_text)

    if ai_text:
        return {
            "plugin_name": plugin_name,
            "summary": matched_summary or "Выполнен ИИ-анализ лога / кода плагина.",
            "advice": ai_text,
            "used_ai": True,
            "ai_error": None,
            "signature": signature,
        }

    # Технические детали ошибки API показываем только администратору бота
    fallback_note = f"\n\n⚠️ Примечание ИИ: {ai_error}" if (use_ai and ai_error and show_ai_error) else ""

    if matched_summary:
        return {
            "plugin_name": plugin_name,
            "summary": matched_summary,
            "advice": matched_advice + fallback_note,
            "used_ai": False,
            "ai_error": ai_error,
            "signature": signature,
        }

    return {
        "plugin_name": plugin_name,
        "summary": "Нестандартная ошибка (нет в базовом справочнике).",
        "advice": (
            f"Последний упомянутый плагин: {plugin_name or 'не определён'}. "
            "Включите debug в plugins.ini (допишите слово debug после названия плагина), чтобы увидеть точную строку."
            + fallback_note
        ),
        "used_ai": False,
        "ai_error": ai_error,
        "signature": signature,
    }


# ==============================================================================
# 6. ОПТИМИЗАТОР FASTDL (.BZ2, .WAV -> 22kHz MONO, ПРОВЕРКА .MDL, .ZIP + .RES)
# ==============================================================================

_fastdl_semaphore = asyncio.Semaphore(config.FASTDL_CONCURRENCY)


def _convert_wav_to_cs16(raw_bytes: bytes) -> Tuple[bytes, str]:
    """Перекодирует PCM WAV в стандарт GoldSrc: 22050 Hz, 16-bit, mono."""
    if audioop is None:
        return raw_bytes, "WAV оставлен без перекодировки (модуль audioop недоступен в текущей версии Python)."

    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())

        if nchannels == 1 and sampwidth == 2 and framerate <= 22050:
            return raw_bytes, f"WAV уже оптимален ({framerate} Hz, 16-bit, mono)."

        converted = frames
        if sampwidth != 2:
            converted = audioop.lin2lin(converted, sampwidth, 2)
            sampwidth = 2
        if nchannels == 2:
            converted = audioop.tomono(converted, sampwidth, 0.5, 0.5)
            nchannels = 1
        elif nchannels > 2:
            return raw_bytes, f"WAV имеет {nchannels} каналов — пропущен."

        target_rate = 22050
        if framerate != target_rate:
            converted, _ = audioop.ratecv(converted, sampwidth, nchannels, framerate, target_rate, None)

        out_buf = io.BytesIO()
        with wave.open(out_buf, "wb") as out_wf:
            out_wf.setnchannels(1)
            out_wf.setsampwidth(2)
            out_wf.setframerate(target_rate)
            out_wf.writeframes(converted)

        return out_buf.getvalue(), f"WAV перекодирован: {framerate}Hz/{nchannels}ch -> 22050Hz/16-bit/mono."
    except Exception as e:
        return raw_bytes, f"Не удалось перекодировать WAV ({e}) — сжат как есть."


def _inspect_mdl_cs16(raw_bytes: bytes) -> str:
    size_kb = len(raw_bytes) / 1024
    if len(raw_bytes) < 76:
        return "Файл слишком мал для модели GoldSrc."
    magic, version = struct.unpack("<4si", raw_bytes[:8])
    if magic != b"IDST" or version != 10:
        return f"Внимание: нестандартный заголовок модели ({magic!r}, v{version}) — может не открыться в CS 1.6!"

    if size_kb > 3500:
        return f"⚠️ Тяжёлая модель ({size_kb/1024:.2f} МБ) — будет сильно просаживать FPS игрокам!"
    if size_kb > 1500:
        return f"⚡ Средняя нагрузка ({size_kb/1024:.2f} МБ) — допустимо для VIP-скина, но не для всех игроков."
    return f"✅ Лёгкая модель ({size_kb:.0f} КБ) — отлично подходит для CS 1.6."


def _sync_process_single_fastdl(filename: str, data: bytes) -> Dict[str, Any]:
    ext = os.path.splitext(filename)[1].lower()
    notes: List[str] = []
    processed = data

    if ext == ".wav":
        processed, note = _convert_wav_to_cs16(data)
        notes.append(note)
    elif ext == ".mdl":
        notes.append(_inspect_mdl_cs16(data))

    compressed = bz2.compress(processed, compresslevel=9)
    ratio = (1 - len(compressed) / max(1, len(data))) * 100
    notes.append(f"Сжато в .bz2: {len(data)/1024:.1f} КБ → {len(compressed)/1024:.1f} КБ (экономия {ratio:.1f}%).")

    return {
        "out_filename": f"{filename}.bz2",
        "out_bytes": compressed,
        "report": "\n".join(notes),
    }


def _sync_process_zip_fastdl(zip_bytes: bytes, max_files: int = 80) -> Dict[str, Any]:
    allowed_exts = {".mdl", ".wav", ".mp3", ".spr", ".bsp", ".wad", ".tga", ".txt"}
    res_entries: List[str] = []
    warnings: List[str] = []
    map_name = "server_resources"
    processed_count = 0
    total_before = 0
    total_after = 0

    out_zip_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin, zipfile.ZipFile(
        out_zip_buf, "w", compression=zipfile.ZIP_STORED
    ) as zout:
        members = [m for m in zin.infolist() if not m.is_dir()][:max_files]
        for member in members:
            rel_path = member.filename.replace("\\", "/").lstrip("/")
            ext = os.path.splitext(rel_path)[1].lower()
            if ext not in allowed_exts:
                continue

            raw = zin.read(member.filename)
            total_before += len(raw)

            if ext == ".bsp":
                map_name = os.path.splitext(os.path.basename(rel_path))[0]
            else:
                res_entries.append(rel_path)

            if ext == ".wav":
                raw, note = _convert_wav_to_cs16(raw)
                if "перекодирован" in note:
                    warnings.append(f"🔊 {rel_path}: {note}")
            elif ext == ".mdl":
                mdl_note = _inspect_mdl_cs16(raw)
                if "⚠️" in mdl_note or "Внимание" in mdl_note:
                    warnings.append(f"{rel_path}: {mdl_note}")

            bz2_data = bz2.compress(raw, compresslevel=9)
            total_after += len(bz2_data)
            zout.writestr(f"{rel_path}.bz2", bz2_data)
            processed_count += 1

        if res_entries:
            res_content = "\n".join(sorted(set(res_entries))) + "\n"
            zout.writestr(f"maps/{map_name}.res", res_content.encode("utf-8"))

    saved_pct = (1 - total_after / max(1, total_before)) * 100
    summary_lines = [
        f"Обработано файлов: {processed_count}",
        f"Размер: {total_before/1024/1024:.2f} МБ → {total_after/1024/1024:.2f} МБ (экономия {saved_pct:.1f}%)",
        f"Сгенерирован файл: maps/{map_name}.res",
    ]
    if warnings:
        summary_lines.append("\nЗамечания по файлам:\n" + "\n".join(warnings[:10]))

    return {
        "out_filename": f"fastdl_{map_name}.zip",
        "out_bytes": out_zip_buf.getvalue(),
        "report": "\n".join(summary_lines),
        "count": processed_count,
    }


async def optimize_fastdl_file(filename: str, data: bytes) -> Dict[str, Any]:
    async with _fastdl_semaphore:
        if filename.lower().endswith(".zip"):
            return await asyncio.to_thread(_sync_process_zip_fastdl, data)
        return await asyncio.to_thread(_sync_process_single_fastdl, filename, data)