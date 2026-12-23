import asyncio
import base64
import bz2
import ftplib
import hashlib
import html
import io
import json
import logging
import math
import os
import random
import re
import secrets
import socket
import struct
import time
import wave
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import a2s
import aiohttp
import aiomysql
import aiosqlite
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from cryptography.fernet import Fernet, InvalidToken

from config import config

try:
    import audioop
except ImportError:
    audioop = None

logger = logging.getLogger("cs_pilot.core")

notif_messages: Dict[int, List[int]] = {}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def format_utc_dt(iso_value: Optional[str]) -> str:
    if not iso_value:
        return "—"
    try:
        return datetime.fromisoformat(iso_value).strftime("%d.%m.%Y %H:%M UTC")
    except Exception:
        return str(iso_value)


def is_in_maintenance(srv: Dict[str, Any]) -> bool:
    dt = _parse_iso(srv.get("maint_until"))
    return bool(dt and dt > _now_utc())


def is_quiet_time_now() -> bool:
    local_h = (_now_utc() + timedelta(hours=config.QUIET_TZ_OFFSET_HOURS)).hour
    s, e = config.QUIET_HOURS_START, config.QUIET_HOURS_END
    return (s <= local_h < e) if s < e else (local_h >= s or local_h < e)


async def cleanup_notifications(bot: Bot, chat_id: int) -> None:
    """Удаляет накопившиеся фоновые уведомления при открытии меню."""
    ids = notif_messages.pop(chat_id, [])
    for mid in ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass


async def safe_send_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    track: bool = False,
    closable: bool = False,
) -> bool:
    rm = reply_markup
    if closable and chat_id > 0:
        close_row = [InlineKeyboardButton(text="✖️ Скрыть", callback_data="del_msg")]
        if rm and rm.inline_keyboard:
            rm = InlineKeyboardMarkup(inline_keyboard=list(rm.inline_keyboard) + [close_row])
        else:
            rm = InlineKeyboardMarkup(inline_keyboard=[close_row])
    try:
        sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=rm)
        if track and chat_id > 0:
            bucket = notif_messages.setdefault(chat_id, [])
            bucket.append(sent.message_id)
            if len(bucket) > 30:
                del bucket[:-30]
        return True
    except Exception as e:
        logger.warning("Не удалось отправить сообщение %s: %s", chat_id, e)
        return False


# ==============================================================================
# 1. ШИФРОВАНИЕ ПАРОЛЕЙ (FERNET)
# ==============================================================================

class SecretVault:
    def __init__(self, secret_phrase: str):
        digest = hashlib.sha256(secret_phrase.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, plain_text: str) -> str:
        if not plain_text or plain_text.startswith("enc::"):
            return plain_text or ""
        return "enc::" + self._fernet.encrypt(plain_text.encode("utf-8")).decode("utf-8")

    def decrypt(self, stored_text: str) -> str:
        if not stored_text:
            return ""
        if not stored_text.startswith("enc::"):
            return stored_text
        try:
            return self._fernet.decrypt(stored_text[5:].encode("utf-8")).decode("utf-8")
        except InvalidToken:
            return ""


vault = SecretVault(config.ENCRYPTION_KEY)


# ==============================================================================
# 2. ОСНОВНАЯ БАЗА ДАННЫХ (СЕРВЕРЫ, ПОМОЩНИКИ, АНАЛИТИКА, ВИДЖЕТЫ, АВТОПИЛОТ)
# ==============================================================================

ALLOWED_SERVER_FIELDS = {
    "name", "ip", "port", "rcon_password", "ftp_host", "ftp_port", "ftp_user",
    "ftp_pass", "ftp_root", "mysql_host", "mysql_port", "mysql_user",
    "mysql_pass", "mysql_db", "admin_chat_id", "bridge_token", "is_online",
    "last_players", "last_max_players", "last_map", "down_notified", "maint_until",
    "widget_chat_id", "widget_msg_id",
    "autopilot_enabled", "autopilot_min_players", "autopilot_map", "autopilot_last_at",
    "daily_digest", "daily_digest_last_date",
}


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path, timeout=15.0)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def _ensure_column(self, conn: aiosqlite.Connection, table: str, col: str, ddl: str) -> None:
        cur = await conn.execute(f"PRAGMA table_info({table})")
        cols = {r["name"] for r in await cur.fetchall()}
        if col not in cols:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    async def init(self) -> None:
        db_dir = os.path.dirname(os.path.abspath(self.db_path))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = await self._connect()
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    pro_until TEXT,
                    quiet_hours INTEGER DEFAULT 0,
                    drop_alerts INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    rcon_password TEXT DEFAULT '',
                    ftp_host TEXT DEFAULT '',
                    ftp_port INTEGER DEFAULT 21,
                    ftp_user TEXT DEFAULT '',
                    ftp_pass TEXT DEFAULT '',
                    ftp_root TEXT DEFAULT '/cstrike',
                    mysql_host TEXT DEFAULT '',
                    mysql_port INTEGER DEFAULT 3306,
                    mysql_user TEXT DEFAULT '',
                    mysql_pass TEXT DEFAULT '',
                    mysql_db TEXT DEFAULT '',
                    admin_chat_id INTEGER,
                    bridge_token TEXT NOT NULL,
                    is_online INTEGER DEFAULT 0,
                    last_players INTEGER DEFAULT 0,
                    last_max_players INTEGER DEFAULT 32,
                    last_map TEXT DEFAULT '',
                    down_notified INTEGER DEFAULT 0,
                    maint_until TEXT,
                    widget_chat_id INTEGER,
                    widget_msg_id INTEGER,
                    autopilot_enabled INTEGER DEFAULT 0,
                    autopilot_min_players INTEGER DEFAULT 5,
                    autopilot_map TEXT DEFAULT 'de_dust2',
                    autopilot_last_at TEXT,
                    daily_digest INTEGER DEFAULT 0,
                    daily_digest_last_date TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            await self._ensure_column(conn, "users", "quiet_hours", "INTEGER DEFAULT 0")
            await self._ensure_column(conn, "users", "drop_alerts", "INTEGER DEFAULT 1")
            await self._ensure_column(conn, "servers", "maint_until", "TEXT")
            await self._ensure_column(conn, "servers", "widget_chat_id", "INTEGER")
            await self._ensure_column(conn, "servers", "widget_msg_id", "INTEGER")
            await self._ensure_column(conn, "servers", "autopilot_enabled", "INTEGER DEFAULT 0")
            await self._ensure_column(conn, "servers", "autopilot_min_players", "INTEGER DEFAULT 5")
            await self._ensure_column(conn, "servers", "autopilot_map", "TEXT DEFAULT 'de_dust2'")
            await self._ensure_column(conn, "servers", "autopilot_last_at", "TEXT")
            await self._ensure_column(conn, "servers", "daily_digest", "INTEGER DEFAULT 0")
            await self._ensure_column(conn, "servers", "daily_digest_last_date", "TEXT DEFAULT ''")

            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS server_helpers (
                    server_id INTEGER NOT NULL,
                    helper_id INTEGER NOT NULL,
                    added_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (server_id, helper_id)
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS online_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    players INTEGER NOT NULL,
                    max_players INTEGER NOT NULL,
                    map_name TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_online_history_srv ON online_history(server_id, created_at)")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS boosts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    service_name TEXT NOT NULL,
                    cost_rub REAL NOT NULL,
                    duration_hours INTEGER NOT NULL,
                    players_before INTEGER DEFAULT 0,
                    peak_players INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    reminded INTEGER DEFAULT 0,
                    ends_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vip_products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    flags TEXT NOT NULL,
                    days INTEGER NOT NULL,
                    price_rub INTEGER NOT NULL,
                    price_stars INTEGER NOT NULL,
                    delivery_method TEXT DEFAULT 'ftp',
                    is_active INTEGER DEFAULT 1
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vip_sales (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    server_id INTEGER NOT NULL,
                    buyer_tg_id INTEGER NOT NULL,
                    player_auth TEXT NOT NULL,
                    player_pass TEXT DEFAULT '',
                    flags TEXT NOT NULL,
                    days INTEGER NOT NULL,
                    expires_at TEXT NOT NULL,
                    reminded INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crash_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    signature TEXT NOT NULL,
                    plugin_name TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS favorites (
                    user_id INTEGER NOT NULL,
                    server_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, server_id)
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS radar_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    server_id INTEGER NOT NULL,
                    alert_type TEXT NOT NULL,
                    target_value TEXT NOT NULL,
                    is_active INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS giveaways (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    prize_title TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    is_active INTEGER DEFAULT 1,
                    winner_id INTEGER DEFAULT 0,
                    winner_name TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT DEFAULT '',
                    full_name TEXT DEFAULT '',
                    topic TEXT NOT NULL,
                    message TEXT NOT NULL,
                    status TEXT DEFAULT 'open',
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.commit()
        finally:
            await conn.close()

    async def checkpoint(self) -> None:
        """Сбрасывает данные из WAL-журнала в основной .db файл перед бэкапом."""
        conn = await self._connect()
        try:
            await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await conn.commit()
        finally:
            await conn.close()

    # --- Пользователи, настройки и PRO ---

    async def upsert_user(self, user_id: int, username: Optional[str], full_name: str) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, full_name = excluded.full_name
                """,
                (user_id, username or "", full_name or "", _now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def toggle_user_setting(self, user_id: int, field: str) -> int:
        if field not in {"quiet_hours", "drop_alerts"}:
            return 0
        user = await self.get_user(user_id)
        if not user:
            await self.upsert_user(user_id, "", "")
            user = await self.get_user(user_id)
        new_val = 0 if int(user.get(field) or 0) else 1
        conn = await self._connect()
        try:
            await conn.execute(f"UPDATE users SET {field} = ? WHERE user_id = ?", (new_val, user_id))
            await conn.commit()
            return new_val
        finally:
            await conn.close()

    async def is_pro(self, user_id: int) -> bool:
        user = await self.get_user(user_id)
        dt = _parse_iso(user.get("pro_until")) if user else None
        return bool(dt and dt > _now_utc())

    async def grant_pro(self, user_id: int, days: int) -> str:
        now = _now_utc()
        user = await self.get_user(user_id)
        if not user:
            await self.upsert_user(user_id, "", "")
        cur_dt = _parse_iso(user.get("pro_until")) if user else None
        new_until = ((cur_dt if (cur_dt and cur_dt > now) else now) + timedelta(days=days)).isoformat()
        conn = await self._connect()
        try:
            await conn.execute("UPDATE users SET pro_until = ? WHERE user_id = ?", (new_until, user_id))
            await conn.commit()
            return new_until
        finally:
            await conn.close()

    async def get_all_user_ids(self) -> List[int]:
        conn = await self._connect()
        try:
            return [int(r["user_id"]) for r in await (await conn.execute("SELECT user_id FROM users")).fetchall()]
        finally:
            await conn.close()

    # --- Серверы и техработы ---

    async def add_server(self, owner_id: int, name: str, ip: str, port: int) -> int:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "INSERT INTO servers (owner_id, name, ip, port, bridge_token, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (owner_id, name, ip, port, secrets.token_hex(16), _now_iso()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_user_servers(self, owner_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            return [dict(r) for r in await (await conn.execute("SELECT * FROM servers WHERE owner_id = ? ORDER BY id ASC", (owner_id,))).fetchall()]
        finally:
            await conn.close()

    async def get_all_servers(self) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            return [dict(r) for r in await (await conn.execute("SELECT * FROM servers ORDER BY id ASC")).fetchall()]
        finally:
            await conn.close()

    async def get_server(self, server_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,))).fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def update_server_field(self, server_id: int, **fields: Any) -> None:
        valid = {k: v for k, v in fields.items() if k in ALLOWED_SERVER_FIELDS}
        if not valid:
            return
        conn = await self._connect()
        try:
            await conn.execute(
                f"UPDATE servers SET {', '.join(f'{k} = ?' for k in valid)} WHERE id = ?",
                list(valid.values()) + [server_id],
            )
            await conn.commit()
        finally:
            await conn.close()

    async def set_server_maintenance(self, server_id: int, owner_id: int, hours: int) -> Optional[str]:
        until = (_now_utc() + timedelta(hours=hours)).isoformat() if hours > 0 else None
        conn = await self._connect()
        try:
            await conn.execute("UPDATE servers SET maint_until = ? WHERE id = ? AND owner_id = ?", (until, server_id, owner_id))
            await conn.commit()
            return until
        finally:
            await conn.close()

    async def clear_server_secrets(self, server_id: int, owner_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                UPDATE servers
                SET rcon_password = '', ftp_host = '', ftp_port = 21, ftp_user = '', ftp_pass = '',
                    mysql_host = '', mysql_port = 3306, mysql_user = '', mysql_pass = '', mysql_db = ''
                WHERE id = ? AND owner_id = ?
                """,
                (server_id, owner_id),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def delete_server(self, server_id: int, owner_id: int) -> None:
        conn = await self._connect()
        try:
            cur = await conn.execute("DELETE FROM servers WHERE id = ? AND owner_id = ?", (server_id, owner_id))
            if cur.rowcount > 0:
                for tbl in (
                    "online_history", "boosts", "vip_products", "monitoring_listings",
                    "server_votes", "favorites", "radar_alerts", "giveaways", "tickets", "server_helpers",
                ):
                    try:
                        await conn.execute(f"DELETE FROM {tbl} WHERE server_id = ?", (server_id,))
                    except Exception:
                        pass
            await conn.commit()
        finally:
            await conn.close()

    # --- Помощники (зам. главного без паролей) ---

    async def add_server_helper(self, server_id: int, helper_id: int, added_by: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "INSERT OR REPLACE INTO server_helpers (server_id, helper_id, added_by, created_at) VALUES (?, ?, ?, ?)",
                (server_id, helper_id, added_by, _now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def remove_server_helper(self, server_id: int, helper_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("DELETE FROM server_helpers WHERE server_id = ? AND helper_id = ?", (server_id, helper_id))
            await conn.commit()
        finally:
            await conn.close()

    async def get_server_helpers(self, server_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT h.helper_id, h.created_at, COALESCE(u.username, '') AS username, COALESCE(u.full_name, '') AS full_name
                FROM server_helpers h
                LEFT JOIN users u ON u.user_id = h.helper_id
                WHERE h.server_id = ?
                ORDER BY h.created_at ASC
                """,
                (server_id,),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def is_server_helper(self, server_id: int, user_id: int) -> bool:
        conn = await self._connect()
        try:
            row = await (await conn.execute(
                "SELECT 1 FROM server_helpers WHERE server_id = ? AND helper_id = ?", (server_id, user_id)
            )).fetchone()
            return bool(row)
        finally:
            await conn.close()

    async def get_helper_servers(self, user_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT s.* FROM servers s
                JOIN server_helpers h ON h.server_id = s.id
                WHERE h.helper_id = ? AND s.owner_id != ?
                ORDER BY s.id ASC
                """,
                (user_id, user_id),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    # --- История онлайна, мини-график 24ч, аналитика карт и сводка ---

    async def log_online(self, server_id: int, players: int, max_players: int, map_name: str) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "INSERT INTO online_history (server_id, players, max_players, map_name, created_at) VALUES (?, ?, ?, ?, ?)",
                (server_id, players, max_players, map_name, _now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_online_stats_24h(self, server_id: int) -> Dict[str, Any]:
        cutoff = (_now_utc() - timedelta(hours=24)).isoformat()
        conn = await self._connect()
        try:
            row = await (await conn.execute(
                "SELECT COALESCE(AVG(players), 0) AS avg_p, COALESCE(MAX(players), 0) AS peak_p FROM online_history WHERE server_id = ? AND created_at > ?",
                (server_id, cutoff),
            )).fetchone()
            return {"avg_players": float(row["avg_p"]), "peak_players": int(row["peak_p"])}
        finally:
            await conn.close()

    async def get_online_sparkline_24h(self, server_id: int, buckets: int = 12) -> str:
        now = _now_utc()
        start = now - timedelta(hours=24)
        conn = await self._connect()
        try:
            rows = await (await conn.execute(
                "SELECT players, created_at FROM online_history WHERE server_id = ? AND created_at >= ? ORDER BY created_at ASC",
                (server_id, start.isoformat()),
            )).fetchall()
        finally:
            await conn.close()
        if not rows:
            return ""
        slot_sec = 86400.0 / buckets
        sums, cnts = [0.0] * buckets, [0] * buckets
        for r in rows:
            dt = _parse_iso(r["created_at"])
            if not dt:
                continue
            idx = max(0, min(buckets - 1, int((dt - start).total_seconds() / slot_sec)))
            sums[idx] += float(r["players"])
            cnts[idx] += 1
        avgs = [(sums[i] / cnts[i]) if cnts[i] else 0.0 for i in range(buckets)]
        mx = max(avgs)
        if mx <= 0:
            return "▁" * buckets
        chars = "▁▂▃▄▅▆▇█"
        return "".join(chars[min(7, int((v / mx) * 7.99))] if cnts[i] else "·" for i, v in enumerate(avgs))

    async def get_map_analytics(self, server_id: int, days: int = 7) -> Dict[str, Any]:
        """Анализирует смену карт: какие карты роняют онлайн, а какие поднимают."""
        cutoff = (_now_utc() - timedelta(days=days)).isoformat()
        conn = await self._connect()
        try:
            rows = [dict(r) for r in await (await conn.execute(
                "SELECT players, map_name, created_at FROM online_history WHERE server_id = ? AND created_at >= ? ORDER BY created_at ASC",
                (server_id, cutoff),
            )).fetchall()]
        finally:
            await conn.close()

        if not rows:
            return {"total_samples": 0, "killers": [], "boosters": [], "all_maps": []}

        map_samples: Dict[str, List[int]] = {}
        map_deltas: Dict[str, List[int]] = {}
        n = len(rows)

        for i, r in enumerate(rows):
            mp = (r["map_name"] or "").strip()
            if not mp:
                continue
            p = int(r["players"])
            map_samples.setdefault(mp, []).append(p)

            if i > 0:
                prev = rows[i - 1]
                prev_mp = (prev["map_name"] or "").strip()
                if prev_mp and prev_mp != mp:
                    dt_prev = _parse_iso(prev["created_at"])
                    dt_cur = _parse_iso(r["created_at"])
                    if dt_prev and dt_cur and (dt_cur - dt_prev).total_seconds() <= 900:
                        before_p = int(prev["players"])
                        after_p = p
                        for j in range(i + 1, min(n, i + 4)):
                            if (rows[j]["map_name"] or "").strip() == mp:
                                after_p = int(rows[j]["players"])
                            else:
                                break
                        map_deltas.setdefault(mp, []).append(after_p - before_p)

        all_maps = []
        for mp, vals in map_samples.items():
            deltas = map_deltas.get(mp, [])
            avg_d = (sum(deltas) / len(deltas)) if deltas else 0.0
            all_maps.append({
                "map": mp,
                "avg_players": sum(vals) / len(vals),
                "peak_players": max(vals),
                "samples": len(vals),
                "switches": len(deltas),
                "avg_delta": avg_d,
            })

        with_sw = [m for m in all_maps if m["switches"] > 0]
        killers = sorted([m for m in with_sw if m["avg_delta"] < -0.3], key=lambda x: x["avg_delta"])[:5]
        boosters = sorted([m for m in with_sw if m["avg_delta"] > 0.3], key=lambda x: x["avg_delta"], reverse=True)[:5]
        top_avg = sorted(all_maps, key=lambda x: x["avg_players"], reverse=True)[:8]
        return {"total_samples": n, "killers": killers, "boosters": boosters, "all_maps": top_avg}

    async def get_daily_digest_metrics(self, server_id: int) -> Dict[str, Any]:
        cutoff = (_now_utc() - timedelta(hours=24)).isoformat()
        conn = await self._connect()
        try:
            st = await (await conn.execute(
                "SELECT COALESCE(AVG(players), 0) AS avg_p, COALESCE(MAX(players), 0) AS peak_p, COUNT(*) AS cnt FROM online_history WHERE server_id = ? AND created_at >= ?",
                (server_id, cutoff),
            )).fetchone()
            v_cnt = 0
            try:
                v_cnt = int((await (await conn.execute(
                    "SELECT COUNT(*) AS c FROM server_votes WHERE server_id = ? AND created_at >= ?", (server_id, cutoff)
                )).fetchone())["c"])
            except Exception:
                pass
            t_cnt = int((await (await conn.execute(
                "SELECT COUNT(*) AS c FROM tickets WHERE server_id = ? AND created_at >= ?", (server_id, cutoff)
            )).fetchone())["c"])
            return {
                "avg_players": float(st["avg_p"]),
                "peak_players": int(st["peak_p"]),
                "samples": int(st["cnt"]),
                "votes_24h": v_cnt,
                "tickets_24h": t_cnt,
            }
        finally:
            await conn.close()

    async def prune_old_history(self, days: int = 7) -> None:
        cutoff = (_now_utc() - timedelta(days=days)).isoformat()
        conn = await self._connect()
        try:
            await conn.execute("DELETE FROM online_history WHERE created_at < ?", (cutoff,))
            await conn.commit()
        finally:
            await conn.close()

    async def log_usage(self, user_id: int, action: str) -> None:
        conn = await self._connect()
        try:
            await conn.execute("INSERT INTO usage_logs (user_id, action, created_at) VALUES (?, ?, ?)", (user_id, action, _now_iso()))
            await conn.commit()
        finally:
            await conn.close()

    # --- Избранное ---

    async def toggle_favorite(self, user_id: int, server_id: int) -> bool:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT 1 FROM favorites WHERE user_id = ? AND server_id = ?", (user_id, server_id))).fetchone()
            if row:
                await conn.execute("DELETE FROM favorites WHERE user_id = ? AND server_id = ?", (user_id, server_id))
                await conn.commit()
                return False
            await conn.execute("INSERT INTO favorites (user_id, server_id, created_at) VALUES (?, ?, ?)", (user_id, server_id, _now_iso()))
            await conn.commit()
            return True
        finally:
            await conn.close()

    async def is_favorite(self, user_id: int, server_id: int) -> bool:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT 1 FROM favorites WHERE user_id = ? AND server_id = ?", (user_id, server_id))).fetchone()
            return bool(row)
        finally:
            await conn.close()

    async def get_user_favorites(self, user_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT s.id, s.name, s.ip, s.port, s.is_online, s.last_players, s.last_max_players, s.last_map,
                       COALESCE(m.mod_type, 'Public') AS mod_type, COALESCE(m.votes_total, 0) AS votes_total
                FROM favorites f
                JOIN servers s ON s.id = f.server_id
                LEFT JOIN monitoring_listings m ON m.server_id = s.id
                WHERE f.user_id = ? AND COALESCE(m.is_banned, 0) = 0
                ORDER BY s.is_online DESC, s.last_players DESC
                """,
                (user_id,),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    # --- Радар онлайна и карты ---

    async def add_radar_alert(self, user_id: int, server_id: int, alert_type: str, target_value: str) -> int:
        val = target_value.strip().lower() if alert_type == "map" else str(int(target_value))
        conn = await self._connect()
        try:
            await conn.execute(
                "DELETE FROM radar_alerts WHERE user_id = ? AND server_id = ? AND alert_type = ? AND is_active = 1",
                (user_id, server_id, alert_type),
            )
            cur = await conn.execute(
                "INSERT INTO radar_alerts (user_id, server_id, alert_type, target_value, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (user_id, server_id, alert_type, val, _now_iso()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_user_radars(self, user_id: int, server_id: Optional[int] = None) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            if server_id is not None:
                cur = await conn.execute(
                    "SELECT r.*, s.name AS server_name FROM radar_alerts r JOIN servers s ON s.id = r.server_id WHERE r.user_id = ? AND r.server_id = ? AND r.is_active = 1 ORDER BY r.id DESC",
                    (user_id, server_id),
                )
            else:
                cur = await conn.execute(
                    "SELECT r.*, s.name AS server_name FROM radar_alerts r JOIN servers s ON s.id = r.server_id WHERE r.user_id = ? AND r.is_active = 1 ORDER BY r.id DESC",
                    (user_id,),
                )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def delete_radar_alert(self, alert_id: int, user_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("DELETE FROM radar_alerts WHERE id = ? AND user_id = ?", (alert_id, user_id))
            await conn.commit()
        finally:
            await conn.close()

    async def pop_triggered_radars(self, server_id: int, cur_players: int, cur_map: str) -> List[Dict[str, Any]]:
        cmap = (cur_map or "").strip().lower()
        conn = await self._connect()
        try:
            rows = [dict(r) for r in await (await conn.execute(
                "SELECT * FROM radar_alerts WHERE server_id = ? AND is_active = 1", (server_id,)
            )).fetchall()]
            fired = []
            for r in rows:
                if r["alert_type"] == "players" and cur_players >= int(r["target_value"]):
                    fired.append(r)
                elif r["alert_type"] == "map" and cmap and r["target_value"] in cmap:
                    fired.append(r)
            for r in fired:
                await conn.execute("UPDATE radar_alerts SET is_active = 0 WHERE id = ?", (int(r["id"]),))
            if fired:
                await conn.commit()
            return fired
        finally:
            await conn.close()

    # --- Розыгрыши VIP среди голосующих ---

    async def create_giveaway(self, server_id: int, owner_id: int, prize_title: str, days: int) -> int:
        now = _now_utc()
        ends = (now + timedelta(days=days)).isoformat()
        conn = await self._connect()
        try:
            await conn.execute("UPDATE giveaways SET is_active = 0 WHERE server_id = ? AND is_active = 1", (server_id,))
            cur = await conn.execute(
                "INSERT INTO giveaways (server_id, owner_id, prize_title, ends_at, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (server_id, owner_id, prize_title[:80], ends, now.isoformat()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_active_giveaway(self, server_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute(
                "SELECT * FROM giveaways WHERE server_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1", (server_id,)
            )).fetchone()
            if not row:
                return None
            data = dict(row)
            cnt_row = await (await conn.execute(
                "SELECT COUNT(*) AS votes, COUNT(DISTINCT user_id) AS people FROM server_votes WHERE server_id = ? AND created_at >= ?",
                (server_id, data["created_at"]),
            )).fetchone()
            data["votes_cnt"] = int(cnt_row["votes"])
            data["people_cnt"] = int(cnt_row["people"])
            return data
        finally:
            await conn.close()

    async def cancel_giveaway(self, giveaway_id: int, owner_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("UPDATE giveaways SET is_active = 0 WHERE id = ? AND owner_id = ?", (giveaway_id, owner_id))
            await conn.commit()
        finally:
            await conn.close()

    async def finish_due_giveaways(self) -> List[Dict[str, Any]]:
        now = _now_iso()
        results: List[Dict[str, Any]] = []
        conn = await self._connect()
        try:
            due = [dict(r) for r in await (await conn.execute(
                "SELECT g.*, s.name AS server_name FROM giveaways g JOIN servers s ON s.id = g.server_id WHERE g.is_active = 1 AND g.ends_at <= ?",
                (now,),
            )).fetchall()]
            for g in due:
                vrows = await (await conn.execute(
                    "SELECT user_id FROM server_votes WHERE server_id = ? AND created_at >= ?",
                    (g["server_id"], g["created_at"]),
                )).fetchall()
                winner_id, winner_name = 0, ""
                if vrows:
                    winner_id = int(random.choice(vrows)["user_id"])
                    urow = await (await conn.execute("SELECT username, full_name FROM users WHERE user_id = ?", (winner_id,))).fetchone()
                    if urow:
                        uname = f"@{urow['username']}" if urow["username"] else ""
                        winner_name = f"{urow['full_name']} {uname}".strip() or f"ID {winner_id}"
                    else:
                        winner_name = f"ID {winner_id}"
                await conn.execute(
                    "UPDATE giveaways SET is_active = 0, winner_id = ?, winner_name = ? WHERE id = ?",
                    (winner_id, winner_name, int(g["id"])),
                )
                g["winner_id"] = winner_id
                g["winner_name"] = winner_name
                g["total_votes"] = len(vrows)
                results.append(g)
            if due:
                await conn.commit()
            return results
        finally:
            await conn.close()

    # --- Стол заявок (разбан / жалоба / в админы) ---

    async def create_ticket(
        self, server_id: int, user_id: int, username: str, full_name: str, topic: str, text: str
    ) -> int:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "INSERT INTO tickets (server_id, user_id, username, full_name, topic, message, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
                (server_id, user_id, username or "", full_name or "", topic[:40], text[:1000], _now_iso()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_ticket(self, ticket_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute(
                "SELECT t.*, s.owner_id, s.name AS server_name FROM tickets t JOIN servers s ON s.id = t.server_id WHERE t.id = ?",
                (ticket_id,),
            )).fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def close_ticket(self, ticket_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("UPDATE tickets SET status = 'closed' WHERE id = ?", (ticket_id,))
            await conn.commit()
        finally:
            await conn.close()

    # --- Раскрутки (трекер ROI) ---

    async def add_boost(
        self, server_id: int, owner_id: int, service_name: str, cost_rub: float, duration_hours: int, players_before: int
    ) -> int:
        now = _now_utc()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                INSERT INTO boosts
                    (server_id, owner_id, service_name, cost_rub, duration_hours,
                     players_before, peak_players, is_active, reminded, ends_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
                """,
                (server_id, owner_id, service_name, cost_rub, duration_hours,
                 players_before, players_before, (now + timedelta(hours=duration_hours)).isoformat(), now.isoformat()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_server_boosts(self, server_id: int, limit: int = 8) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            return [dict(r) for r in await (await conn.execute("SELECT * FROM boosts WHERE server_id = ? ORDER BY id DESC LIMIT ?", (server_id, limit))).fetchall()]
        finally:
            await conn.close()

    async def get_active_boosts(self) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            return [dict(r) for r in await (await conn.execute("SELECT * FROM boosts WHERE is_active = 1")).fetchall()]
        finally:
            await conn.close()

    async def update_boost(self, boost_id: int, peak_players: Optional[int] = None, reminded: Optional[int] = None, is_active: Optional[int] = None) -> None:
        sets, vals = [], []
        if peak_players is not None:
            sets.append("peak_players = ?"); vals.append(peak_players)
        if reminded is not None:
            sets.append("reminded = ?"); vals.append(reminded)
        if is_active is not None:
            sets.append("is_active = ?"); vals.append(is_active)
        if not sets:
            return
        vals.append(boost_id)
        conn = await self._connect()
        try:
            await conn.execute(f"UPDATE boosts SET {', '.join(sets)} WHERE id = ?", vals)
            await conn.commit()
        finally:
            await conn.close()

    # --- Автодонат VIP ---

    async def add_vip_product(
        self, server_id: int, title: str, flags: str, days: int, price_rub: int, price_stars: int, delivery_method: str
    ) -> int:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "INSERT INTO vip_products (server_id, title, flags, days, price_rub, price_stars, delivery_method, is_active) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (server_id, title, flags, days, price_rub, price_stars, delivery_method),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_server_products(self, server_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            return [dict(r) for r in await (await conn.execute("SELECT * FROM vip_products WHERE server_id = ? AND is_active = 1 ORDER BY id ASC", (server_id,))).fetchall()]
        finally:
            await conn.close()

    async def get_vip_product(self, product_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT * FROM vip_products WHERE id = ?", (product_id,))).fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def delete_vip_product(self, product_id: int, server_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("UPDATE vip_products SET is_active = 0 WHERE id = ? AND server_id = ?", (product_id, server_id))
            await conn.commit()
        finally:
            await conn.close()

    async def add_vip_sale(
        self, product_id: int, server_id: int, buyer_tg_id: int, player_auth: str, player_pass: str, flags: str, days: int
    ) -> int:
        now = _now_utc()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                INSERT INTO vip_sales
                    (product_id, server_id, buyer_tg_id, player_auth, player_pass, flags, days, expires_at, reminded, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (product_id, server_id, buyer_tg_id, player_auth, player_pass, flags, days, (now + timedelta(days=days)).isoformat(), now.isoformat()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_expiring_vip_sales(self) -> List[Dict[str, Any]]:
        now = _now_utc()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT vs.*, s.name AS server_name FROM vip_sales vs JOIN servers s ON s.id = vs.server_id WHERE vs.reminded = 0 AND vs.expires_at > ? AND vs.expires_at <= ?",
                (now.isoformat(), (now + timedelta(hours=48)).isoformat()),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def mark_vip_sale_reminded(self, sale_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("UPDATE vip_sales SET reminded = 1 WHERE id = ?", (sale_id,))
            await conn.commit()
        finally:
            await conn.close()

    async def get_bot_stats(self) -> Dict[str, int]:
        now = _now_iso()
        conn = await self._connect()
        try:
            async def _cnt(sql: str, p: tuple = ()) -> int:
                return int((await (await conn.execute(sql, p)).fetchone())["c"])
            return {
                "users": await _cnt("SELECT COUNT(*) AS c FROM users"),
                "pro_users": await _cnt("SELECT COUNT(*) AS c FROM users WHERE pro_until > ?", (now,)),
                "servers": await _cnt("SELECT COUNT(*) AS c FROM servers"),
                "active_boosts": await _cnt("SELECT COUNT(*) AS c FROM boosts WHERE is_active = 1"),
                "vip_sales": await _cnt("SELECT COUNT(*) AS c FROM vip_sales"),
                "radars": await _cnt("SELECT COUNT(*) AS c FROM radar_alerts WHERE is_active = 1"),
                "giveaways": await _cnt("SELECT COUNT(*) AS c FROM giveaways WHERE is_active = 1"),
            }
        finally:
            await conn.close()


# ==============================================================================
# 3. ПУБЛИЧНЫЙ МОНИТОРИНГ (ТОП, БУСТ ПО КРУГУ, VIP, ГОЛОСА, INLINE, ПОДБОР)
# ==============================================================================

class MonitoringDB:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self, immediate: bool = False) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path, timeout=15.0, isolation_level=None if immediate else "")
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def init(self) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monitoring_listings (
                    server_id INTEGER PRIMARY KEY,
                    is_public INTEGER NOT NULL DEFAULT 1,
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    mod_type TEXT NOT NULL DEFAULT 'Public',
                    description TEXT NOT NULL DEFAULT '',
                    votes_total INTEGER NOT NULL DEFAULT 0,
                    vip_until TEXT,
                    vip_reminded INTEGER NOT NULL DEFAULT 0,
                    top_slot INTEGER,
                    top_until TEXT,
                    top_reminded INTEGER NOT NULL DEFAULT 0,
                    boost_pos INTEGER,
                    boost_rounds INTEGER NOT NULL DEFAULT 0,
                    boost_wait_seq INTEGER,
                    boost_added_at TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            await conn.execute("CREATE TABLE IF NOT EXISTS server_votes (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL, user_id INTEGER NOT NULL, created_at TEXT NOT NULL)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_server_votes_lookup ON server_votes(server_id, user_id, created_at)")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monitoring_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    buyer_id INTEGER NOT NULL,
                    order_type TEXT NOT NULL,
                    pack_code TEXT NOT NULL,
                    amount_rub INTEGER NOT NULL,
                    amount_stars INTEGER NOT NULL,
                    payment_method TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    external_ref TEXT,
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            await conn.execute("CREATE TABLE IF NOT EXISTS boost_history (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL, event_type TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL)")
            await conn.execute("CREATE TABLE IF NOT EXISTS top_waitlist (user_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL)")
            await conn.execute("CREATE TABLE IF NOT EXISTS monitoring_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            await conn.execute(
                """
                INSERT OR IGNORE INTO monitoring_listings (server_id, is_public, is_banned, updated_at)
                SELECT id, 1, 0, ? FROM servers
                """,
                (_now_iso(),),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def _ensure_listing_tx(self, conn: aiosqlite.Connection, server_id: int, default_public: int = 1) -> None:
        if not await (await conn.execute("SELECT server_id FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone():
            await conn.execute("INSERT INTO monitoring_listings (server_id, is_public, updated_at) VALUES (?, ?, ?)", (server_id, default_public, _now_iso()))

    async def _log_history_tx(self, conn: aiosqlite.Connection, server_id: int, event_type: str, note: str) -> None:
        await conn.execute("INSERT INTO boost_history (server_id, event_type, note, created_at) VALUES (?, ?, ?, ?)", (server_id, event_type, note[:250], _now_iso()))

    async def _next_wait_seq_tx(self, conn: aiosqlite.Connection) -> int:
        return int((await (await conn.execute("SELECT COALESCE(MAX(boost_wait_seq), 0) AS m FROM monitoring_listings")).fetchone())["m"]) + 1

    async def _reindex_boost_tx(self, conn: aiosqlite.Connection) -> None:
        rows = await (await conn.execute("SELECT server_id FROM monitoring_listings WHERE boost_pos IS NOT NULL AND boost_rounds > 0 AND is_banned = 0 ORDER BY boost_pos ASC, server_id ASC")).fetchall()
        for idx, r in enumerate(rows, start=1):
            await conn.execute("UPDATE monitoring_listings SET boost_pos = ? WHERE server_id = ?", (idx, int(r["server_id"])))

    async def _get_server_meta_tx(self, conn: aiosqlite.Connection, server_id: int) -> Dict[str, Any]:
        row = await (await conn.execute("SELECT id, owner_id, name, ip, port FROM servers WHERE id = ?", (server_id,))).fetchone()
        return dict(row) if row else {}

    async def set_listing_public(self, server_id: int, is_public: bool) -> Tuple[bool, str]:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK"); return False, "Сервер не найден."
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            row = await (await conn.execute("SELECT is_banned FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if is_public and row and int(row["is_banned"]):
                await conn.execute("ROLLBACK"); return False, "Сервер скрыт модератором."
            await conn.execute("UPDATE monitoring_listings SET is_public = ?, updated_at = ? WHERE server_id = ?", (1 if is_public else 0, _now_iso(), server_id))
            await conn.execute("COMMIT")
            return True, "Сервер опубликован в каталоге!" if is_public else "Сервер скрыт из каталога."
        except Exception as e:
            await conn.execute("ROLLBACK"); return False, f"Ошибка БД: {e}"
        finally:
            await conn.close()

    async def set_listing_mod(self, server_id: int, mod_type: str) -> None:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            await conn.execute("UPDATE monitoring_listings SET mod_type = ?, updated_at = ? WHERE server_id = ?", (mod_type[:30], _now_iso(), server_id))
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK"); raise
        finally:
            await conn.close()

    async def set_listing_description(self, server_id: int, description: str) -> None:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            await conn.execute("UPDATE monitoring_listings SET description = ?, updated_at = ? WHERE server_id = ?", (description.strip()[:250], _now_iso(), server_id))
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK"); raise
        finally:
            await conn.close()

    async def get_catalog_page(
        self, tab: str = "all", mod_filter: str = "", search_query: str = "", page: int = 1, page_size: int = 6
    ) -> Dict[str, Any]:
        now = _now_iso()
        conds = ["m.is_public = 1", "m.is_banned = 0"]
        qp: Dict[str, Any] = {"now": now}
        if tab == "top":
            conds.append("m.top_slot IS NOT NULL AND m.top_until > :now")
        elif tab == "boost":
            conds.append("m.boost_pos IS NOT NULL AND m.boost_rounds > 0")
        elif tab == "vip":
            conds.append("m.vip_until IS NOT NULL AND m.vip_until > :now")
        if mod_filter:
            conds.append("m.mod_type = :mod"); qp["mod"] = mod_filter
        if search_query.strip():
            conds.append("(s.name LIKE :q ESCAPE '\\' OR s.ip LIKE :q ESCAPE '\\' OR m.description LIKE :q ESCAPE '\\')")
            qp["q"] = f"%{_like_escape(search_query.strip())}%"
        where_sql = " AND ".join(conds)
        conn = await self._connect()
        try:
            total = int((await (await conn.execute(f"SELECT COUNT(*) AS c FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE {where_sql}", qp)).fetchone())["c"])
            total_pages = max(1, math.ceil(total / page_size))
            safe_page = max(1, min(page, total_pages))
            qp["limit"], qp["offset"] = page_size, (safe_page - 1) * page_size
            cur = await conn.execute(
                f"""
                SELECT s.id, s.owner_id, s.name, s.ip, s.port, s.is_online, s.last_players, s.last_max_players, s.last_map,
                       m.is_public, m.is_banned, m.mod_type, m.description, m.votes_total,
                       m.vip_until, m.top_slot, m.top_until, m.boost_pos, m.boost_rounds, m.boost_wait_seq, m.boost_added_at,
                       CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1 ELSE 0 END AS is_top,
                       CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                       CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 1 ELSE 0 END AS is_vip
                FROM monitoring_listings m JOIN servers s ON s.id = m.server_id
                WHERE {where_sql}
                ORDER BY
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1
                         WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 2
                         WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 3 ELSE 4 END ASC,
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN m.top_slot ELSE 9999 END ASC,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN m.boost_pos ELSE 9999 END ASC,
                    s.is_online DESC, m.votes_total DESC, s.last_players DESC, s.id DESC
                LIMIT :limit OFFSET :offset
                """,
                qp,
            )
            return {"items": [dict(r) for r in await cur.fetchall()], "total": total, "page": safe_page, "total_pages": total_pages}
        finally:
            await conn.close()

    async def get_random_playable_server(self, mod_filter: str = "") -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            extra = "AND m.mod_type = ?" if mod_filter else ""
            params = (mod_filter,) if mod_filter else ()
            rows = [dict(r) for r in await (await conn.execute(
                f"""
                SELECT s.id, s.last_players, s.last_max_players
                FROM monitoring_listings m JOIN servers s ON s.id = m.server_id
                WHERE m.is_public = 1 AND m.is_banned = 0 AND s.is_online = 1 {extra}
                """,
                params,
            )).fetchall()]
            if not rows:
                return None
            with_slots = [r for r in rows if int(r["last_players"]) < max(1, int(r["last_max_players"]))] or rows
            with_people = [r for r in with_slots if int(r["last_players"]) > 0] or with_slots
            chosen = random.choice(with_people)
            return await self.get_public_server(int(chosen["id"]))
        finally:
            await conn.close()

    async def search_inline_servers(self, query: str = "", limit: int = 12) -> List[Dict[str, Any]]:
        res = await self.get_catalog_page("all", "", query.strip(), 1, limit)
        return res["items"]

    async def get_public_server(self, server_id: int) -> Optional[Dict[str, Any]]:
        now = _now_iso()
        conn = await self._connect()
        try:
            row = await (await conn.execute(
                """
                SELECT s.id, s.owner_id, s.name, s.ip, s.port, s.is_online, s.last_players, s.last_max_players, s.last_map,
                       COALESCE(m.is_public, 0) AS is_public, COALESCE(m.is_banned, 0) AS is_banned,
                       COALESCE(m.mod_type, 'Public') AS mod_type, COALESCE(m.description, '') AS description,
                       COALESCE(m.votes_total, 0) AS votes_total, m.vip_until, m.top_slot, m.top_until,
                       m.boost_pos, COALESCE(m.boost_rounds, 0) AS boost_rounds, m.boost_wait_seq, m.boost_added_at,
                       CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1 ELSE 0 END AS is_top,
                       CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                       CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 1 ELSE 0 END AS is_vip
                FROM servers s LEFT JOIN monitoring_listings m ON m.server_id = s.id WHERE s.id = :sid
                """,
                {"now": now, "sid": server_id},
            )).fetchone()
            if not row:
                return None
            data = dict(row)
            rpos = None
            if data["boost_pos"] is None and int(data["boost_rounds"]) > 0 and data["boost_wait_seq"] is not None:
                rpos = int((await (await conn.execute(
                    "SELECT COUNT(*) AS c FROM monitoring_listings WHERE boost_pos IS NULL AND boost_rounds > 0 AND is_banned = 0 AND boost_wait_seq <= ?",
                    (data["boost_wait_seq"],),
                )).fetchone())["c"])
            data["reserve_pos"] = rpos
            return data
        finally:
            await conn.close()

    async def get_monitoring_stats(self) -> Dict[str, Any]:
        conn = await self._connect()
        try:
            return dict(await (await conn.execute(
                """
                SELECT
                    COUNT(CASE WHEN m.is_public = 1 AND m.is_banned = 0 THEN 1 END) AS public_cnt,
                    COUNT(CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now AND m.is_banned = 0 THEN 1 END) AS top_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS boost_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS reserve_cnt,
                    COUNT(CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now AND m.is_banned = 0 THEN 1 END) AS vip_cnt,
                    COUNT(CASE WHEN m.is_banned = 1 THEN 1 END) AS banned_cnt
                FROM monitoring_listings m JOIN servers s ON s.id = m.server_id
                """,
                {"now": _now_iso()},
            )).fetchone())
        finally:
            await conn.close()

    async def get_top_slots_info(self, max_slots: int) -> Dict[str, Any]:
        conn = await self._connect()
        try:
            rows = await (await conn.execute(
                "SELECT m.top_slot, m.top_until, s.id AS server_id, s.name, s.ip, s.port FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.top_slot IS NOT NULL AND m.top_until > ? AND m.is_banned = 0 ORDER BY m.top_slot ASC",
                (_now_iso(),),
            )).fetchall()
            occ = {int(r["top_slot"]): dict(r) for r in rows}
            return {"occupied": occ, "free_slots": [i for i in range(1, max_slots + 1) if i not in occ], "earliest_until": min((v["top_until"] for v in occ.values()), default=None)}
        finally:
            await conn.close()

    async def subscribe_top_waitlist(self, user_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute("INSERT OR REPLACE INTO top_waitlist (user_id, created_at) VALUES (?, ?)", (user_id, _now_iso()))
            await conn.commit()
        finally:
            await conn.close()

    async def cast_vote(self, server_id: int, user_id: int) -> Tuple[bool, str, int]:
        now = _now_utc()
        cutoff = (now - timedelta(hours=24)).isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute(
                "SELECT m.votes_total, m.is_public, m.is_banned FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.server_id = ?", (server_id,)
            )).fetchone()
            if not row or not int(row["is_public"]) or int(row["is_banned"]):
                await conn.execute("ROLLBACK"); return False, "Сервер недоступен для голосования.", 0
            prev = await (await conn.execute(
                "SELECT created_at FROM server_votes WHERE server_id = ? AND user_id = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (server_id, user_id, cutoff),
            )).fetchone()
            if prev:
                pdt = _parse_iso(prev["created_at"]) or now
                ls = max(60, int((pdt + timedelta(hours=24) - now).total_seconds()))
                await conn.execute("ROLLBACK")
                return False, f"Ты уже голосовал. Следующий голос через {ls // 3600} ч {(ls % 3600) // 60} мин.", int(row["votes_total"])
            await conn.execute("INSERT INTO server_votes (server_id, user_id, created_at) VALUES (?, ?, ?)", (server_id, user_id, now.isoformat()))
            nt = int(row["votes_total"]) + 1
            await conn.execute("UPDATE monitoring_listings SET votes_total = ?, updated_at = ? WHERE server_id = ?", (nt, now.isoformat(), server_id))
            await conn.execute("COMMIT")
            return True, "Спасибо! Голос засчитан (+1 шанс в розыгрыше, если он активен).", nt
        except Exception as e:
            await conn.execute("ROLLBACK"); return False, f"Ошибка голосования: {e}", 0
        finally:
            await conn.close()

    async def apply_boost_purchase(self, server_id: int, add_rounds: int, max_slots: int) -> Dict[str, Any]:
        now = _now_iso()
        events: List[Dict[str, Any]] = []
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            srv = await self._get_server_meta_tx(conn, server_id)
            if not srv:
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute("SELECT is_banned, boost_pos, boost_rounds FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер заблокирован."}
            prev_pos, new_rounds = lrow["boost_pos"], max(0, int(lrow["boost_rounds"])) + int(add_rounds)
            active = [dict(r) for r in await (await conn.execute(
                "SELECT m.server_id, m.boost_rounds, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 ORDER BY m.boost_pos ASC, m.server_id ASC"
            )).fetchall() if int(r["server_id"]) != server_id]
            active.insert(0, {"server_id": server_id, "boost_rounds": new_rounds, "owner_id": srv["owner_id"], "name": srv["name"]})
            if len(active) > max_slots:
                tail = active.pop()
                t_sid, t_r = int(tail["server_id"]), max(0, int(tail["boost_rounds"]) - 1)
                if t_r > 0:
                    wseq = await self._next_wait_seq_tx(conn)
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ? WHERE server_id = ?", (t_r, wseq, now, t_sid))
                    await self._log_history_tx(conn, t_sid, "rotate", f"Вытеснен в резерв, ост.: {t_r}")
                    events.append({"event": "boost_rotated", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": t_r})
                else:
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?", (now, t_sid))
                    await self._log_history_tx(conn, t_sid, "evict", "Круги закончились")
                    events.append({"event": "boost_evicted", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": 0})
            for idx, item in enumerate(active, start=1):
                sid = int(item["server_id"])
                if sid == server_id:
                    await conn.execute("UPDATE monitoring_listings SET is_public = 1, boost_pos = ?, boost_rounds = ?, boost_wait_seq = NULL, boost_added_at = ?, updated_at = ? WHERE server_id = ?", (idx, new_rounds, now, now, sid))
                else:
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?", (idx, now, sid))
            await self._log_history_tx(conn, server_id, "bump" if prev_pos is not None else "add", f"+{add_rounds} кр., всего: {new_rounds}")
            await conn.execute("COMMIT")
            return {"ok": True, "pos": 1, "rounds": new_rounds, "events": events}
        except Exception as e:
            await conn.execute("ROLLBACK"); return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def apply_top_purchase(self, server_id: int, days: int, max_slots: int) -> Dict[str, Any]:
        now_dt = _now_utc(); now = now_dt.isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute("SELECT is_banned, top_slot, top_until FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер заблокирован."}
            cslot, cdt = lrow["top_slot"], _parse_iso(lrow["top_until"])
            if cslot is not None and cdt and cdt > now_dt:
                nu = (cdt + timedelta(days=days)).isoformat()
                await conn.execute("UPDATE monitoring_listings SET is_public = 1, top_until = ?, top_reminded = 0, updated_at = ? WHERE server_id = ?", (nu, now, server_id))
                await self._log_history_tx(conn, server_id, "top_set", f"Продление ТОП #{cslot} +{days} дн.")
                await conn.execute("COMMIT")
                return {"ok": True, "slot": int(cslot), "until": nu, "extended": True}
            occ = {int(r["top_slot"]) for r in await (await conn.execute("SELECT top_slot FROM monitoring_listings WHERE top_slot IS NOT NULL AND top_until > ? AND is_banned = 0", (now,))).fetchall()}
            chosen = next((i for i in range(1, max_slots + 1) if i not in occ), None)
            if chosen is None:
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Все места в ТОПе заняты.", "full": True}
            nu = (now_dt + timedelta(days=days)).isoformat()
            await conn.execute("UPDATE monitoring_listings SET is_public = 1, top_slot = ?, top_until = ?, top_reminded = 0, updated_at = ? WHERE server_id = ?", (chosen, nu, now, server_id))
            await self._log_history_tx(conn, server_id, "top_set", f"ТОП #{chosen} на {days} дн.")
            await conn.execute("COMMIT")
            return {"ok": True, "slot": chosen, "until": nu, "extended": False}
        except Exception as e:
            await conn.execute("ROLLBACK"); return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def apply_vip_purchase(self, server_id: int, days: int) -> Dict[str, Any]:
        now_dt = _now_utc(); now = now_dt.isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute("SELECT is_banned, vip_until FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK"); return {"ok": False, "error": "Сервер заблокирован."}
            cdt = _parse_iso(lrow["vip_until"])
            nu = ((cdt if (cdt and cdt > now_dt) else now_dt) + timedelta(days=days)).isoformat()
            await conn.execute("UPDATE monitoring_listings SET is_public = 1, vip_until = ?, vip_reminded = 0, updated_at = ? WHERE server_id = ?", (nu, now, server_id))
            await self._log_history_tx(conn, server_id, "vip_set", f"VIP +{days} дн.")
            await conn.execute("COMMIT")
            return {"ok": True, "until": nu}
        except Exception as e:
            await conn.execute("ROLLBACK"); return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def create_order(self, server_id: int, buyer_id: int, order_type: str, pack_code: str, amount_rub: int, amount_stars: int, payment_method: str, external_ref: str = "") -> int:
        now = _now_iso()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "INSERT INTO monitoring_orders (server_id, buyer_id, order_type, pack_code, amount_rub, amount_stars, payment_method, status, external_ref, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (server_id, buyer_id, order_type, pack_code, amount_rub, amount_stars, payment_method, external_ref, now, now),
            )
            await conn.commit(); return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            row = await (await conn.execute("SELECT * FROM monitoring_orders WHERE id = ?", (order_id,))).fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def claim_order_for_apply(self, order_id: int) -> bool:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("UPDATE monitoring_orders SET status = 'applying', updated_at = ? WHERE id = ? AND status IN ('pending', 'paid')", (_now_iso(), order_id))
            ok = cur.rowcount == 1
            await conn.execute("COMMIT"); return ok
        except Exception:
            await conn.execute("ROLLBACK"); return False
        finally:
            await conn.close()

    async def update_order_status(self, order_id: int, status: str, details: str = "") -> None:
        conn = await self._connect()
        try:
            await conn.execute("UPDATE monitoring_orders SET status = ?, details = ?, updated_at = ? WHERE id = ?", (status, details[:300], _now_iso(), order_id))
            await conn.commit()
        finally:
            await conn.close()

    async def admin_toggle_ban(self, server_id: int) -> Tuple[bool, str]:
        now = _now_iso()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            row = await (await conn.execute("SELECT is_banned FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if not int(row["is_banned"]):
                await conn.execute("UPDATE monitoring_listings SET is_banned = 1, is_public = 0, boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, top_slot = NULL, top_until = NULL, updated_at = ? WHERE server_id = ?", (now, server_id))
                await self._reindex_boost_tx(conn)
                await self._log_history_tx(conn, server_id, "admin_hide", "Скрыт админом")
                msg = "Сервер скрыт и снят с ТОП/Буст."
            else:
                await conn.execute("UPDATE monitoring_listings SET is_banned = 0, is_public = 1, updated_at = ? WHERE server_id = ?", (now, server_id))
                await self._log_history_tx(conn, server_id, "admin_unhide", "Разблокирован админом")
                msg = "Блокировка снята, сервер снова в каталоге."
            await conn.execute("COMMIT"); return True, msg
        except Exception as e:
            await conn.execute("ROLLBACK"); return False, f"Ошибка БД: {e}"
        finally:
            await conn.close()

    async def get_recent_history(self, limit: int = 12) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT h.server_id, h.event_type, h.note, h.created_at, COALESCE(s.name, 'Удалённый') AS name FROM boost_history h LEFT JOIN servers s ON s.id = h.server_id ORDER BY h.id DESC LIMIT ?", (limit,))
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def run_housekeeping(self, top_max_slots: int, boost_max_slots: int, round_max_days: int, rotate_cooldown_min: int, fresh_protect_min: int) -> List[Dict[str, Any]]:
        now_dt = _now_utc(); now = now_dt.isoformat()
        remind_cut = (now_dt + timedelta(hours=24)).isoformat()
        stag_cut = (now_dt - timedelta(days=round_max_days)).isoformat()
        notes: List[Dict[str, Any]] = []
        freed_top = False
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            for r in await (await conn.execute("SELECT server_id FROM monitoring_listings WHERE server_id NOT IN (SELECT id FROM servers)")).fetchall():
                osid = int(r["server_id"])
                await conn.execute("DELETE FROM monitoring_listings WHERE server_id = ?", (osid,))
                await conn.execute("DELETE FROM server_votes WHERE server_id = ?", (osid,))
            for row in await (await conn.execute("SELECT m.server_id, m.top_slot, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.top_slot IS NOT NULL AND m.top_until <= ?", (now,))).fetchall():
                sid, slot = int(row["server_id"]), int(row["top_slot"])
                await conn.execute("UPDATE monitoring_listings SET top_slot = NULL, top_until = NULL, top_reminded = 0, updated_at = ? WHERE server_id = ?", (now, sid))
                await self._log_history_tx(conn, sid, "top_expire", f"ТОП #{slot} истёк")
                notes.append({"event": "top_expired", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "slot": slot})
                freed_top = True
            for row in await (await conn.execute("SELECT m.server_id, m.top_slot, m.top_until, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.top_slot IS NOT NULL AND m.top_reminded = 0 AND m.top_until > ? AND m.top_until <= ?", (now, remind_cut))).fetchall():
                await conn.execute("UPDATE monitoring_listings SET top_reminded = 1 WHERE server_id = ?", (int(row["server_id"]),))
                notes.append({"event": "top_remind", "server_id": int(row["server_id"]), "owner_id": row["owner_id"], "name": row["name"], "slot": int(row["top_slot"]), "until": row["top_until"]})
            for row in await (await conn.execute("SELECT m.server_id, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.vip_until IS NOT NULL AND m.vip_until <= ?", (now,))).fetchall():
                sid = int(row["server_id"])
                await conn.execute("UPDATE monitoring_listings SET vip_until = NULL, vip_reminded = 0, updated_at = ? WHERE server_id = ?", (now, sid))
                notes.append({"event": "vip_expired", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"]})
            for row in await (await conn.execute("SELECT m.server_id, m.vip_until, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.vip_until IS NOT NULL AND m.vip_reminded = 0 AND m.vip_until > ? AND m.vip_until <= ?", (now, remind_cut))).fetchall():
                await conn.execute("UPDATE monitoring_listings SET vip_reminded = 1 WHERE server_id = ?", (int(row["server_id"]),))
                notes.append({"event": "vip_remind", "server_id": int(row["server_id"]), "owner_id": row["owner_id"], "name": row["name"], "until": row["vip_until"]})
            for row in await (await conn.execute("SELECT m.server_id, m.boost_rounds, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.boost_added_at <= ?", (stag_cut,))).fetchall():
                sid, rem = int(row["server_id"]), max(0, int(row["boost_rounds"]) - 1)
                if rem == 0:
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?", (now, sid))
                    notes.append({"event": "boost_evicted", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "rounds_left": 0})
                else:
                    await conn.execute("UPDATE monitoring_listings SET boost_rounds = ?, boost_added_at = ?, updated_at = ? WHERE server_id = ?", (rem, now, now, sid))
                    notes.append({"event": "boost_round_tick", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "rounds_left": rem})
            await self._reindex_boost_tx(conn)
            waiting = await (await conn.execute("SELECT m.server_id, m.boost_rounds, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0 ORDER BY m.boost_wait_seq ASC, m.server_id ASC LIMIT 1")).fetchone()
            if waiting:
                alist = [dict(r) for r in await (await conn.execute("SELECT m.server_id, m.boost_rounds, m.boost_added_at, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 ORDER BY m.boost_pos ASC, m.server_id ASC")).fetchall()]
                can_rot = len(alist) < boost_max_slots
                if not can_rot:
                    sr = await (await conn.execute("SELECT value FROM monitoring_state WHERE key = 'last_rotation_at'")).fetchone()
                    lrot = _parse_iso(sr["value"]) if sr else None
                    tadd = _parse_iso(alist[0]["boost_added_at"]) if alist else None
                    can_rot = (lrot is None or now_dt - lrot >= timedelta(minutes=rotate_cooldown_min)) and (tadd is None or now_dt - tadd >= timedelta(minutes=fresh_protect_min))
                if can_rot:
                    wsid = int(waiting["server_id"])
                    alist.insert(0, {"server_id": wsid, "boost_rounds": int(waiting["boost_rounds"]), "owner_id": waiting["owner_id"], "name": waiting["name"]})
                    if len(alist) > boost_max_slots:
                        tail = alist.pop()
                        tsid, tr = int(tail["server_id"]), max(0, int(tail["boost_rounds"]) - 1)
                        if tr > 0:
                            wseq = await self._next_wait_seq_tx(conn)
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ? WHERE server_id = ?", (tr, wseq, now, tsid))
                            notes.append({"event": "boost_rotated", "server_id": tsid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": tr})
                        else:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?", (now, tsid))
                            notes.append({"event": "boost_evicted", "server_id": tsid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": 0})
                    for idx, it in enumerate(alist, start=1):
                        sid = int(it["server_id"])
                        if sid == wsid:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, boost_wait_seq = NULL, boost_added_at = ?, updated_at = ? WHERE server_id = ?", (idx, now, now, sid))
                        else:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?", (idx, now, sid))
                    await conn.execute("INSERT OR REPLACE INTO monitoring_state (key, value) VALUES ('last_rotation_at', ?)", (now,))
                    notes.append({"event": "boost_returned", "server_id": wsid, "owner_id": waiting["owner_id"], "name": waiting["name"], "rounds_left": int(waiting["boost_rounds"])})
            if freed_top:
                wlu = [int(r["user_id"]) for r in await (await conn.execute("SELECT user_id FROM top_waitlist")).fetchall()]
                if wlu:
                    await conn.execute("DELETE FROM top_waitlist")
                    for uid in wlu:
                        notes.append({"event": "top_slot_free", "user_id": uid})
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK"); raise
        finally:
            await conn.close()
        return notes


# ==============================================================================
# 4. ДВИЖОК CS 1.6 (A2S, RCON, FTP, MYSQL, ДОКТОР КРАШЕЙ, FASTDL)
# ==============================================================================

async def query_server_a2s(ip: str, port: int, timeout: float = 3.0, with_players: bool = False) -> Dict[str, Any]:
    addr = (ip, int(port))
    try:
        info = await a2s.ainfo(addr, timeout=timeout)
        plist: List[Dict[str, Any]] = []
        if with_players:
            try:
                plist = [{"name": p.name, "score": p.score, "duration": int(p.duration)} for p in await a2s.aplayers(addr, timeout=timeout) if p.name]
            except Exception:
                pass
        bots = getattr(info, "bot_count", 0) or 0
        tot = getattr(info, "player_count", 0) or 0
        return {"online": True, "name": getattr(info, "server_name", "CS 1.6"), "map": getattr(info, "map_name", "unknown"), "players": tot, "human_players": max(0, tot - bots), "bots": bots, "max_players": getattr(info, "max_players", 32), "player_list": plist}
    except Exception as e:
        return {"online": False, "error": str(e), "players": 0, "human_players": 0, "bots": 0, "max_players": 0, "map": "", "name": "", "player_list": []}


def _sync_hl1_rcon(ip: str, port: int, password: str, command: str, timeout: float = 3.0) -> Tuple[bool, str]:
    if not password:
        return False, "RCON-пароль не задан."
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    addr = (ip, int(port))
    try:
        sock.sendto(b"\xff\xff\xff\xffchallenge rcon\n", addr)
        data, _ = sock.recvfrom(4096)
        m = re.search(r"challenge rcon\s+(\d+)", data.decode("utf-8", errors="replace"))
        if not m:
            return False, "Сервер не выдал RCON challenge."

        payload = b"\xff\xff\xff\xff" + f'rcon {m.group(1)} "{password}" {command}\n'.encode("utf-8")
        sock.sendto(payload, addr)

        chunks: List[str] = []
        sock.settimeout(2.0)
        while True:
            try:
                resp, _ = sock.recvfrom(8192)
                sock.settimeout(0.5)
                if resp.startswith(b"\xfe\xff\xff\xff") and len(resp) > 9:
                    resp = resp[9:]
                if resp.startswith(b"\xff\xff\xff\xffl"):
                    resp = resp[5:]
                elif resp.startswith(b"\xff\xff\xff\xff"):
                    resp = resp[4:]
                text_part = resp.rstrip(b"\x00").decode("utf-8", errors="replace")
                if text_part:
                    chunks.append(text_part)
            except socket.timeout:
                break

        res = "".join(chunks).strip()
        if "Bad rcon_password" in res or "No password set" in res:
            return False, "Неверный RCON-пароль или rcon_password не задан на сервере."
        if "You have been banned" in res:
            return False, "IP бота временно забанен сервером за неверный RCON."
        return True, res or "Команда отправлена (сервер не вернул текст)."
    except socket.timeout:
        return False, "Таймаут RCON."
    except Exception as e:
        return False, f"Ошибка RCON: {e}"
    finally:
        sock.close()


async def send_hl1_rcon(ip: str, port: int, enc_pass: str, command: str) -> Tuple[bool, str]:
    return await asyncio.to_thread(_sync_hl1_rcon, ip, port, vault.decrypt(enc_pass), command)


def _ftp_connect(host: str, port: int, user: str, password: str) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(host, int(port or 21), timeout=8)
    ftp.login(user, password)
    ftp.set_pasv(True)
    return ftp


def _sync_fetch_error_log(host: str, port: int, user: str, password: str, root: str) -> Tuple[bool, str, str]:
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{root.rstrip('/')}/addons/amxmodx/logs")
        logs = sorted([f for f in ftp.nlst() if os.path.basename(f).startswith("error_") and f.endswith(".log")], reverse=True)
        if not logs:
            return True, "", ""
        latest, buf = os.path.basename(logs[0]), io.BytesIO()
        ftp.retrbinary(f"RETR {latest}", buf.write)
        return True, latest, buf.getvalue().decode("utf-8", errors="replace")[-4500:]
    except Exception as e:
        return False, "", f"Ошибка FTP: {e}"
    finally:
        if ftp:
            try: ftp.quit()
            except Exception: pass


async def fetch_latest_error_log_ftp(srv: Dict[str, Any]) -> Tuple[bool, str, str]:
    if not srv.get("ftp_host") or not srv.get("ftp_user"):
        return False, "", "FTP-доступ не настроен."
    return await asyncio.to_thread(_sync_fetch_error_log, srv["ftp_host"], srv.get("ftp_port", 21), srv["ftp_user"], vault.decrypt(srv.get("ftp_pass", "")), srv.get("ftp_root", "/cstrike"))


def _sync_disable_plugin(host: str, port: int, user: str, password: str, root: str, plugin: str) -> Tuple[bool, str]:
    tgt = plugin.strip().lower()
    if not tgt.endswith(".amxx"):
        tgt += ".amxx"
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{root.rstrip('/')}/addons/amxmodx/configs")
        buf = io.BytesIO()
        ftp.retrbinary("RETR plugins.ini", buf.write)
        changed, out = False, []
        for ln in buf.getvalue().decode("utf-8", errors="replace").splitlines():
            st = ln.strip()
            if st and not st.startswith(";") and st.split()[0].lower() == tgt:
                out.append(f";[DisabledByBot] {ln}"); changed = True
            else:
                out.append(ln)
        if not changed:
            return False, f"Плагин {tgt} не найден активным в plugins.ini."
        ftp.storbinary("STOR plugins.ini", io.BytesIO(("\n".join(out) + "\n").encode("utf-8")))
        return True, f"Плагин {tgt} отключён в plugins.ini."
    except Exception as e:
        return False, f"Ошибка записи plugins.ini: {e}"
    finally:
        if ftp:
            try: ftp.quit()
            except Exception: pass


async def disable_plugin_ftp(srv: Dict[str, Any], plugin: str) -> Tuple[bool, str]:
    if not srv.get("ftp_host") or not srv.get("ftp_user"):
        return False, "FTP-доступ не настроен."
    return await asyncio.to_thread(_sync_disable_plugin, srv["ftp_host"], srv.get("ftp_port", 21), srv["ftp_user"], vault.decrypt(srv.get("ftp_pass", "")), srv.get("ftp_root", "/cstrike"), plugin)


def _sync_add_vip_users_ini(host: str, port: int, user: str, password: str, root: str, auth: str, pw: str, flags: str, cmt: str) -> Tuple[bool, str]:
    af = "ce" if auth.upper().startswith("STEAM_") else "a"
    entry = f'"{auth}" "{"" if af == "ce" else pw}" "{flags}" "{af}" ; {cmt}'
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{root.rstrip('/')}/addons/amxmodx/configs")
        buf = io.BytesIO()
        ftp.retrbinary("RETR users.ini", buf.write)
        upd = f"{buf.getvalue().decode('utf-8', errors='replace').rstrip()}\n{entry}\n"
        ftp.storbinary("STOR users.ini", io.BytesIO(upd.encode("utf-8")))
        return True, "Привилегия добавлена в users.ini."
    except Exception as e:
        return False, f"Ошибка записи users.ini: {e}"
    finally:
        if ftp:
            try: ftp.quit()
            except Exception: pass


async def add_vip_mysql(srv: Dict[str, Any], auth: str, pw: str, flags: str, days: int) -> Tuple[bool, str]:
    af, ts = ("ce" if auth.upper().startswith("STEAM_") else "a"), int(time.time())
    try:
        conn = await aiomysql.connect(host=srv["mysql_host"], port=int(srv.get("mysql_port") or 3306), user=srv["mysql_user"], password=vault.decrypt(srv.get("mysql_pass", "")), db=srv["mysql_db"], connect_timeout=6)
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO amx_amxadmins (username, password, access, flags, steamid, nickname, ashow, created, expired, days) VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s, %s)",
                    (auth, pw if af == "a" else "", flags, af, auth, auth, ts, ts + days * 86400, days),
                )
            await conn.commit(); return True, "Привилегия записана в MySQL."
        finally:
            conn.close()
    except Exception as e:
        return False, f"Ошибка MySQL: {e}"


async def deliver_vip_to_server(srv: Dict[str, Any], auth: str, pw: str, flags: str, days: int, method: str = "ftp") -> Tuple[bool, str]:
    if method == "mysql" and srv.get("mysql_host"):
        ok, msg = await add_vip_mysql(srv, auth, pw, flags, days)
    else:
        if not srv.get("ftp_host") or not srv.get("ftp_user"):
            return False, "Не настроен FTP/MySQL для автовыдачи."
        ok, msg = await asyncio.to_thread(_sync_add_vip_users_ini, srv["ftp_host"], srv.get("ftp_port", 21), srv["ftp_user"], vault.decrypt(srv.get("ftp_pass", "")), srv.get("ftp_root", "/cstrike"), auth, pw, flags, f"BotVIP {days}d")
    if ok and srv.get("rcon_password"):
        await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "amx_reloadadmins")
        msg += " (amx_reloadadmins отправлен)."
    return ok, msg


KNOWN_CS16_ERRORS: List[Tuple[str, str, str]] = [
    (r"Run time error 4:\s*index out of bounds", "Выход за пределы массива (RTE 4).", "Проверь массивы под 33 слота (32+1) или обнови плагин."),
    (r"Run time error 10:\s*native error", "Ошибка вызова натива (RTE 10).", "Неверный ID игрока/энтити или отключён зависимый модуль."),
    (r"SZ_GetSpace:\s*overflow", "Переполнение буфера (SZ_GetSpace).", "Слишком много HUD/эффектов за тик — отключи недавно добавленный плагин."),
    (r"PF_precache_model_I|512\s+limit|precaching", "Лимит 512 прекешей GoldSrc.", "Убери часть кастомных моделей/звуков или поставь unprecacher."),
    (r"Invalid player id|Player out of range|Invalid entity", "Обращение к вышедшему игроку.", "В коде нет проверки is_user_connected(id) или is_valid_ent(ent)."),
    (r"Plugin file open error|bad load", "Плагин не загрузился (bad load).", "Не хватает модуля (ReAPI, HamSandwich, Fakemeta) или версия AMXX не подходит."),
    (r"MySQL|Can't connect to MySQL", "Обрыв связи с MySQL.", "Проверь доступность БД и sql.cfg."),
]


def extract_plugin_name(log_text: str) -> str:
    m = re.findall(r"\[([a-zA-Z0-9_\-\.]+\.amxx)\]", log_text) or re.findall(r"([a-zA-Z0-9_\-\.]+\.amxx)", log_text)
    return m[-1] if m else ""


async def _ask_ai_crash(log_text: str) -> Tuple[Optional[str], Optional[str]]:
    key, url = (config.AI_API_KEY or "").strip(), (config.AI_BASE_URL or "").strip()
    if not key or not url:
        return None, "Не заданы AI_API_KEY или AI_BASE_URL."
    is_sma = "#include" in log_text or "public plugin_init" in log_text
    prompt = (
        ("Ты разработчик плагинов AMXX (Pawn) для CS 1.6. Найди баги и причины крашей в коде (.sma). "
         "Структурированно на русском: 1) ошибки и строки; 2) как исправить. Без Markdown.\n\nКОД:\n" + log_text[:6000])
        if is_sma else
        ("Ты технарь CS 1.6 (ReHLDS/AMXX). Кратко (4–6 предложений на русском) разбери лог: 1) виновный плагин; "
         "2) причина; 3) как починить. Без Markdown.\n\nЛОГ:\n" + log_text[-3500:])
    )
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as s:
            async with s.post(url, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json={"model": config.AI_MODEL, "messages": [{"role": "user", "content": prompt}], "max_tokens": 700, "temperature": 0.2}) as r:
                raw = await r.text()
                if r.status != 200:
                    return None, f"ИИ HTTP {r.status}: {raw[:180]}"
                ch = (json.loads(raw).get("choices") or [])
                txt = ((ch[0].get("message") or {}).get("content") or "").strip() if ch else ""
                return (txt, None) if txt else (None, "Пустой ответ ИИ.")
    except Exception as e:
        return None, f"Ошибка ИИ: {e}"


async def analyze_crash_log(log_text: str, use_ai: bool = True, show_ai_error: bool = False) -> Dict[str, Any]:
    clean = log_text.strip(); tail = clean[-3500:]
    plg = extract_plugin_name(tail)
    ms, ma = "", ""
    for pat, sm, adv in KNOWN_CS16_ERRORS:
        if re.search(pat, tail, re.IGNORECASE):
            ms, ma = sm, adv; break
    ai_t, ai_e = (await _ask_ai_crash(clean)) if use_ai else (None, None)
    if ai_t:
        return {"plugin_name": plg, "summary": ms or "Выполнен ИИ-анализ.", "advice": ai_t, "used_ai": True}
    note = f"\n\n⚠️ ИИ: {ai_e}" if (use_ai and ai_e and show_ai_error) else ""
    if ms:
        return {"plugin_name": plg, "summary": ms, "advice": ma + note, "used_ai": False}
    return {"plugin_name": plg, "summary": "Нестандартная ошибка.", "advice": f"Упомянутый плагин: {plg or 'не определён'}. Включи debug в plugins.ini.{note}", "used_ai": False}


_fastdl_sem = asyncio.Semaphore(config.FASTDL_CONCURRENCY)


def _convert_wav(raw: bytes) -> Tuple[bytes, str]:
    if audioop is None:
        return raw, "WAV без перекодировки (audioop недоступен)."
    try:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            ch, sw, rate, frames = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.readframes(wf.getnframes())
        if ch == 1 and sw == 2 and rate <= 22050:
            return raw, f"WAV уже оптимален ({rate}Hz, mono)."
        d = audioop.lin2lin(frames, sw, 2) if sw != 2 else frames
        if ch == 2:
            d = audioop.tomono(d, 2, 0.5, 0.5)
        elif ch > 2:
            return raw, f"WAV ({ch}ch) пропущен."
        if rate != 22050:
            d, _ = audioop.ratecv(d, 2, 1, rate, 22050, None)
        out = io.BytesIO()
        with wave.open(out, "wb") as ow:
            ow.setnchannels(1); ow.setsampwidth(2); ow.setframerate(22050); ow.writeframes(d)
        return out.getvalue(), f"WAV → 22050Hz/16-bit/mono (было {rate}Hz/{ch}ch)."
    except Exception as e:
        return raw, f"WAV сжат как есть ({e})."


def _inspect_mdl(raw: bytes) -> str:
    kb = len(raw) / 1024
    if len(raw) < 76:
        return "Слишком мал для модели GoldSrc."
    magic, ver = struct.unpack("<4si", raw[:8])
    if magic != b"IDST" or ver != 10:
        return f"Нестандартный заголовок ({magic!r}, v{ver})."
    return f"⚠️ Тяжёлая модель ({kb / 1024:.2f} МБ) — сажает FPS!" if kb > 3500 else (f"⚡ Средняя модель ({kb / 1024:.2f} МБ)." if kb > 1500 else f"✅ Лёгкая модель ({kb:.0f} КБ).")


def _sync_fastdl(fname: str, data: bytes) -> Dict[str, Any]:
    if fname.lower().endswith(".zip"):
        allowed = {".mdl", ".wav", ".mp3", ".spr", ".bsp", ".wad", ".tga", ".txt"}
        res_e, warns, mname, cnt, bef, aft = [], [], "server_resources", 0, 0, 0
        obuf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data), "r") as zin, zipfile.ZipFile(obuf, "w", compression=zipfile.ZIP_STORED) as zout:
            for m in [x for x in zin.infolist() if not x.is_dir()][:80]:
                rel = m.filename.replace("\\", "/").lstrip("/")
                ext = os.path.splitext(rel)[1].lower()
                if ext not in allowed:
                    continue
                raw = zin.read(m.filename); bef += len(raw)
                if ext == ".bsp":
                    mname = os.path.splitext(os.path.basename(rel))[0]
                else:
                    res_e.append(rel)
                if ext == ".wav":
                    raw, n = _convert_wav(raw)
                    if "→" in n: warns.append(f"🔊 {rel}: {n}")
                elif ext == ".mdl":
                    mn = _inspect_mdl(raw)
                    if "⚠️" in mn or "Нестандартный" in mn: warns.append(f"{rel}: {mn}")
                c = bz2.compress(raw, compresslevel=9); aft += len(c); zout.writestr(f"{rel}.bz2", c); cnt += 1
            if res_e:
                zout.writestr(f"maps/{mname}.res", ("\n".join(sorted(set(res_e))) + "\n").encode("utf-8"))
        lines = [f"Файлов: {cnt}", f"Размер: {bef / 1048576:.2f} → {aft / 1048576:.2f} МБ (−{(1 - aft / max(1, bef)) * 100:.1f}%)", f"Создан: maps/{mname}.res"]
        if warns:
            lines.append("\nЗамечания:\n" + "\n".join(warns[:10]))
        return {"out_filename": f"fastdl_{mname}.zip", "out_bytes": obuf.getvalue(), "report": "\n".join(lines)}
    ext, notes, proc = os.path.splitext(fname)[1].lower(), [], data
    if ext == ".wav":
        proc, n = _convert_wav(data); notes.append(n)
    elif ext == ".mdl":
        notes.append(_inspect_mdl(data))
    c = bz2.compress(proc, compresslevel=9)
    notes.append(f"Сжато в .bz2: {len(data) / 1024:.1f} → {len(c) / 1024:.1f} КБ (−{(1 - len(c) / max(1, len(data))) * 100:.1f}%).")
    return {"out_filename": f"{fname}.bz2", "out_bytes": c, "report": "\n".join(notes)}


async def optimize_fastdl_file(fname: str, data: bytes) -> Dict[str, Any]:
    async with _fastdl_sem:
        return await asyncio.to_thread(_sync_fastdl, fname, data)


# ==============================================================================
# 5. ЖИВОЙ ВИДЖЕТ, СЕРВИС МОНИТОРИНГА И ФОНОВЫЕ ПЛАНИРОВЩИКИ
# ==============================================================================

def build_widget_view(
    srv: Dict[str, Any],
    online: bool,
    players: int,
    max_players: int,
    cur_map: str,
    player_list: List[Dict[str, Any]],
    bot_username: str,
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    now_local = (_now_utc() + timedelta(hours=config.QUIET_TZ_OFFSET_HOURS)).strftime("%H:%M")
    status = "🟢 <b>Онлайн</b>" if online else "🔴 <b>Оффлайн</b>"
    top_pl = ""
    if online and player_list:
        sorted_pl = sorted(player_list, key=lambda x: x["score"], reverse=True)[:5]
        pl_lines = "\n".join(f"  • <code>{html.escape(p['name'][:22])}</code> ({p['score']} фр.)" for p in sorted_pl)
        top_pl = f"\n\n🏆 <b>Сейчас в топе:</b>\n{pl_lines}"
    text = (
        f"📌 <b>{html.escape(srv['name'])}</b> — {status}\n"
        f"🗺 Карта: <code>{html.escape(cur_map or '—')}</code>\n"
        f"👥 Живых игроков: <b>{players}/{max_players}</b>\n"
        f"🔗 Подключиться: <code>connect {srv['ip']}:{srv['port']}</code>"
        f"{top_pl}\n\n"
        f"<i>Обновлено в {now_local} МСК</i>"
    )
    rm = None
    if bot_username:
        rm = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔔 Поставить радар / 👍 Голосовать", url=f"https://t.me/{bot_username}?start=srv_{srv['id']}")
        ]])
    return text, rm


def _promo_kb(sid: int, label: str = "🚀 Продвинуть") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"mon_promo:{sid}")],
        [InlineKeyboardButton(text="🌐 Карточка сервера", callback_data=f"mon_srv:{sid}")],
    ])


async def dispatch_monitoring_events(bot: Bot, events: List[Dict[str, Any]]) -> None:
    for ev in events:
        et, sid, oid = ev.get("event"), ev.get("server_id"), ev.get("owner_id")
        nm = html.escape(str(ev.get("name") or "Сервер"))
        if et == "boost_rotated" and oid and sid:
            await safe_send_message(bot, int(oid), f"🔄 <b>Буст-круг «{nm}»</b>\nСервер в резерве (ост. кругов: <b>{ev.get('rounds_left', 0)}</b>) и вернётся на #1 при ротации.", _promo_kb(int(sid), "🚀 Добавить круги"), closable=True)
        elif et == "boost_evicted" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>Буст «{nm}» завершён</b> — круги закончились.", _promo_kb(int(sid), "🚀 Вернуть в буст"), closable=True)
        elif et == "boost_returned" and oid and sid:
            await safe_send_message(bot, int(oid), f"🚀 <b>«{nm}» снова на #1 в бусте!</b> Осталось кругов: <b>{ev.get('rounds_left', 0)}</b>.", _promo_kb(int(sid)), closable=True)
        elif et == "boost_round_tick" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏳ <b>«{nm}»:</b> планово списан 1 круг буста. Осталось: <b>{ev.get('rounds_left', 0)}</b>.", _promo_kb(int(sid)), closable=True)
        elif et == "top_expired" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>ТОП #{ev.get('slot')} для «{nm}» истёк.</b>", _promo_kb(int(sid), "🥇 Вернуть в ТОП"), closable=True)
        elif et == "top_remind" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏰ <b>Меньше 24 ч до конца ТОП #{ev.get('slot')} — «{nm}»</b> (до {format_utc_dt(ev.get('until'))}).", _promo_kb(int(sid), "🥇 Продлить ТОП"), closable=True)
        elif et == "vip_expired" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>VIP-выделение для «{nm}» закончилось.</b>", _promo_kb(int(sid), "💎 Продлить VIP"), closable=True)
        elif et == "vip_remind" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏰ <b>Меньше 24 ч до конца VIP — «{nm}»</b> (до {format_utc_dt(ev.get('until'))}).", _promo_kb(int(sid), "💎 Продлить VIP"), closable=True)
        elif et == "top_slot_free" and ev.get("user_id"):
            await safe_send_message(bot, int(ev["user_id"]), "🥇 <b>Освободилось место в ТОПе каталога!</b>", InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🥇 Слоты ТОП", callback_data="mon_topinfo")]]), closable=True)


async def fulfill_monitoring_order(bot: Bot, mon_db: MonitoringDB, order_id: int) -> Dict[str, Any]:
    order = await mon_db.get_order(order_id)
    if not order:
        return {"ok": False, "error": f"Заказ #{order_id} не найден."}
    if not await mon_db.claim_order_for_apply(order_id):
        return {"ok": False, "already": True, "error": f"Заказ #{order_id} уже обработан."}
    pack = config.MON_PACKAGES.get(order["pack_code"])
    if not pack:
        await mon_db.update_order_status(order_id, "error", "Неизвестный пакет"); return {"ok": False, "error": "Неизвестный пакет."}
    sid, bid, ot = int(order["server_id"]), int(order["buyer_id"]), order["order_type"]
    srv = await mon_db.get_public_server(sid)
    sn = html.escape(srv["name"]) if srv else f"ID {sid}"
    if ot == "boost":
        res = await mon_db.apply_boost_purchase(sid, int(pack["value"]), config.MON_BOOST_MAX_SLOTS)
        if res.get("ok"):
            note = f"Буст #1, кругов: {res['rounds']}"
            await mon_db.update_order_status(order_id, "completed", note)
            await dispatch_monitoring_events(bot, res.get("events", []))
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 <b>{sn}</b> — позиция <b>#1</b> (кругов: <b>{res['rounds']}</b>)"
            await safe_send_message(bot, bid, msg, _promo_kb(sid), closable=True)
            if srv and int(srv["owner_id"]) != bid:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid), closable=True)
            return {"ok": True, "summary": note}
    elif ot == "top":
        res = await mon_db.apply_top_purchase(sid, int(pack["value"]), config.MON_TOP_MAX_SLOTS)
        if res.get("ok"):
            us = format_utc_dt(res["until"])
            note = f"ТОП #{res['slot']} до {us}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 <b>{sn}</b> — место <b>#{res['slot']}</b> до <b>{us}</b>"
            await safe_send_message(bot, bid, msg, _promo_kb(sid), closable=True)
            if srv and int(srv["owner_id"]) != bid:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid), closable=True)
            return {"ok": True, "summary": note}
    elif ot == "vip":
        res = await mon_db.apply_vip_purchase(sid, int(pack["value"]))
        if res.get("ok"):
            us = format_utc_dt(res["until"])
            note = f"VIP до {us}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 <b>{sn}</b> — VIP до <b>{us}</b>"
            await safe_send_message(bot, bid, msg, _promo_kb(sid), closable=True)
            if srv and int(srv["owner_id"]) != bid:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid), closable=True)
            return {"ok": True, "summary": note}
    else:
        res = {"ok": False, "error": "Неизвестный тип."}
    err = res.get("error", "Ошибка применения.")
    await mon_db.update_order_status(order_id, "manual_review", err)
    await safe_send_message(bot, bid, f"⚠️ Заказ #{order_id} оплачен, но требует проверки админа: {html.escape(err)}", closable=True)
    for aid in config.ADMIN_IDS:
        await safe_send_message(bot, aid, f"⚠️ Заказ #{order_id} ({sn}, {html.escape(pack['title'])}) требует проверки: {html.escape(err)}", closable=True)
    return {"ok": False, "error": err}


class MonitorScheduler:
    """Фоновый A2S-опрос, тревоги, радар, живые виджеты, автопилот карт, утренняя сводка, раскрутки и розыгрыши."""

    def __init__(self, bot: Bot, db: Database, bot_username: str = ""):
        self.bot, self.db, self.bot_username = bot, db, bot_username
        self._task: Optional[asyncio.Task] = None
        self._sem = asyncio.Semaphore(config.A2S_CONCURRENCY)
        self._ticks = 0
        self._fail_counts: Dict[int, int] = {}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            logger.info("MonitorScheduler запущен (интервал %s сек).", config.MONITOR_INTERVAL_SEC)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try: await self._task
            except asyncio.CancelledError: pass

    async def _can_alert_owner(self, owner_id: int, is_drop: bool = False) -> bool:
        user = await self.db.get_user(owner_id)
        if not user:
            return True
        if is_drop and not int(user.get("drop_alerts", 1)):
            return False
        if int(user.get("quiet_hours", 0)) and is_quiet_time_now():
            return False
        return True

    async def _update_widget(self, srv: Dict[str, Any], res: Dict[str, Any]) -> None:
        wchat, wmsg = srv.get("widget_chat_id"), srv.get("widget_msg_id")
        if not wchat or not wmsg:
            return
        text, rm = build_widget_view(
            srv,
            res["online"],
            int(res["human_players"]) if res["online"] else 0,
            int(res["max_players"]) if res["online"] else int(srv.get("last_max_players") or 32),
            res["map"] if res["online"] else (srv.get("last_map") or "—"),
            res.get("player_list", []),
            self.bot_username,
        )
        try:
            await self.bot.edit_message_text(chat_id=int(wchat), message_id=int(wmsg), text=text, reply_markup=rm)
        except TelegramBadRequest as e:
            low = str(e).lower()
            if "message is not modified" in low:
                return
            if "message to edit not found" in low or "chat not found" in low:
                await self.db.update_server_field(int(srv["id"]), widget_chat_id=None, widget_msg_id=None)
        except Exception as e:
            logger.warning("Виджет сервера %s: %s", srv["id"], e)

    async def _check_autopilot(self, srv: Dict[str, Any], cur_p: int, cur_m: str) -> None:
        if not int(srv.get("autopilot_enabled") or 0) or not srv.get("rcon_password"):
            return
        min_p = int(srv.get("autopilot_min_players") or 5)
        tgt_map = (srv.get("autopilot_map") or "de_dust2").strip()
        if not tgt_map or cur_p >= min_p or cur_m.strip().lower() == tgt_map.lower():
            return
        last_dt = _parse_iso(srv.get("autopilot_last_at"))
        if last_dt and (_now_utc() - last_dt) < timedelta(minutes=45):
            return

        ok, resp = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f"changelevel {tgt_map}")
        if not ok:
            return

        low = (resp or "").lower()
        if any(err in low for err in ("failed", "not found", "no such map", "invalid", "can't find", "couldn't find")):
            await self.db.update_server_field(int(srv["id"]), autopilot_last_at=_now_iso())
            if await self._can_alert_owner(int(srv["owner_id"])):
                await safe_send_message(
                    self.bot, int(srv["owner_id"]),
                    f"⚠️ <b>Автопилот «{html.escape(srv['name'])}»</b>\n"
                    f"Не удалось переключить на <code>{html.escape(tgt_map)}</code> — этой карты нет на сервере.\n"
                    f"Ответ консоли: <code>{html.escape(resp[:150])}</code>",
                    track=True, closable=True,
                )
            return

        await self.db.update_server_field(int(srv["id"]), autopilot_last_at=_now_iso())
        if await self._can_alert_owner(int(srv["owner_id"])):
            await safe_send_message(
                self.bot, int(srv["owner_id"]),
                f"🤖 <b>Автопилот «{html.escape(srv['name'])}»</b>\n"
                f"Онлайн упал до <b>{cur_p}</b> на карте <code>{html.escape(cur_m)}</code> → переключил на <code>{html.escape(tgt_map)}</code>.",
                track=True, closable=True,
            )

    async def _check_one(self, srv: Dict[str, Any]) -> None:
        has_widget = bool(srv.get("widget_chat_id") and srv.get("widget_msg_id"))
        async with self._sem:
            res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=has_widget)
        sid, oid = int(srv["id"]), int(srv["owner_id"])
        name, maint = html.escape(srv["name"]), is_in_maintenance(srv)
        was_on, prev_p = bool(srv.get("is_online")), int(srv.get("last_players") or 0)

        if res["online"]:
            self._fail_counts[sid] = 0
            cur_p, cur_m = int(res["human_players"]), res["map"]
            await self.db.update_server_field(sid, is_online=1, last_players=cur_p, last_max_players=res["max_players"], last_map=cur_m, down_notified=0)
            await self.db.log_online(sid, cur_p, res["max_players"], cur_m)

            if not maint:
                if not was_on and srv.get("down_notified") and await self._can_alert_owner(oid):
                    await safe_send_message(
                        self.bot, oid,
                        f"🟢 <b>«{name}» снова онлайн!</b>\n🗺 <code>{html.escape(cur_m)}</code> | 👥 <b>{cur_p}/{res['max_players']}</b>",
                        track=True, closable=True,
                    )
                elif prev_p >= config.ONLINE_DROP_MIN_PLAYERS and (prev_p - cur_p) / prev_p >= config.ONLINE_DROP_THRESHOLD and await self._can_alert_owner(oid, is_drop=True):
                    await safe_send_message(
                        self.bot, oid,
                        f"📉 <b>Резкий обвал онлайна на «{name}»!</b>\nБыло: <b>{prev_p}</b> → Стало: <b>{cur_p}</b> (карта: <code>{html.escape(cur_m)}</code>)",
                        track=True, closable=True,
                    )
                await self._check_autopilot(srv, cur_p, cur_m)

            for r in await self.db.pop_triggered_radars(sid, cur_p, cur_m):
                cond_txt = f"набралось <b>{cur_p}</b> живых игроков!" if r["alert_type"] == "players" else f"включилась карта <code>{html.escape(cur_m)}</code>!"
                rkb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌐 Открыть сервер", callback_data=f"mon_srv:{sid}")]])
                await safe_send_message(
                    self.bot, int(r["user_id"]),
                    f"🔔 <b>Радар сработал — «{name}»!</b>\nСейчас {cond_txt}\n👥 Онлайн: <b>{cur_p}/{res['max_players']}</b> · 🗺 <code>{html.escape(cur_m)}</code>\n\n🔗 <code>connect {srv['ip']}:{srv['port']}</code>",
                    rkb, track=True, closable=True,
                )
        else:
            fails = self._fail_counts.get(sid, 0) + 1
            self._fail_counts[sid] = fails
            if fails >= 2:
                await self.db.update_server_field(sid, is_online=0)
                if not maint and was_on and not srv.get("down_notified") and await self._can_alert_owner(oid):
                    await self.db.update_server_field(sid, down_notified=1)
                    await safe_send_message(
                        self.bot, oid,
                        f"🔴 <b>«{name}» (<code>{srv['ip']}:{srv['port']}</code>) не отвечает!</b>\nПроверь хостинг или пришли лог в «🩺 Починить краш».",
                        track=True, closable=True,
                    )

        if has_widget:
            await self._update_widget(srv, res)

    async def _check_daily_digests(self, srvs: List[Dict[str, Any]]) -> None:
        local_dt = _now_utc() + timedelta(hours=config.QUIET_TZ_OFFSET_HOURS)
        if local_dt.hour < 9:
            return
        today_str = local_dt.strftime("%Y-%m-%d")
        for srv in srvs:
            if not int(srv.get("daily_digest") or 0) or srv.get("daily_digest_last_date") == today_str:
                continue
            sid = int(srv["id"])
            await self.db.update_server_field(sid, daily_digest_last_date=today_str)
            m = await self.db.get_daily_digest_metrics(sid)
            if m["samples"] == 0:
                continue
            ma = await self.db.get_map_analytics(sid, days=1)
            extra = ""
            if ma["boosters"]:
                b = ma["boosters"][0]
                extra += f"\n📈 Топ карта дня: <code>{html.escape(b['map'])}</code> (+{b['avg_delta']:.1f} чел.)"
            if ma["killers"]:
                k = ma["killers"][0]
                extra += f"\n📉 Роняла онлайн: <code>{html.escape(k['map'])}</code> ({k['avg_delta']:.1f} чел.)"
            await safe_send_message(
                self.bot, int(srv["owner_id"]),
                f"☀️ <b>Утренняя сводка — «{html.escape(srv['name'])}» (24 ч)</b>\n\n"
                f"• Средний онлайн: <b>{m['avg_players']:.1f}</b> | Пик: <b>{m['peak_players']}</b>\n"
                f"• Новых голосов: <b>+{m['votes_24h']}</b> | Заявок: <b>{m['tickets_24h']}</b>"
                f"{extra}",
                InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📉 Аналитика карт", callback_data=f"srv_maps:{sid}")]]),
                closable=True,
            )

    async def _check_background_jobs(self, srvs: List[Dict[str, Any]]) -> None:
        now = _now_utc()
        for b in await self.db.get_active_boosts():
            srv = await self.db.get_server(int(b["server_id"]))
            if not srv:
                await self.db.update_boost(int(b["id"]), is_active=0); continue
            peak = max(int(b["peak_players"]), int(srv.get("last_players") or 0))
            if peak > int(b["peak_players"]):
                await self.db.update_boost(int(b["id"]), peak_players=peak)
            edt = _parse_iso(b["ends_at"])
            if not edt:
                continue
            if now >= edt:
                await self.db.update_boost(int(b["id"]), is_active=0, peak_players=peak)
                gain = max(0, peak - int(b["players_before"]))
                cpa = f"{float(b['cost_rub']) / gain:.1f} ₽/игрок" if gain > 0 else "прироста нет"
                await safe_send_message(self.bot, int(b["owner_id"]), f"🏁 <b>Итог раскрутки «{html.escape(b['service_name'])}»</b> ({html.escape(srv['name'])})\nБюджет: <b>{b['cost_rub']:.0f} ₽</b> | До {b['players_before']} → Пик <b>{peak}</b> (+{gain}, {cpa})", closable=True)
            elif not int(b["reminded"]) and (edt - now) <= timedelta(hours=6):
                await self.db.update_boost(int(b["id"]), reminded=1)
                await safe_send_message(self.bot, int(b["owner_id"]), f"⏰ Через 6 часов заканчивается раскрутка <b>{html.escape(b['service_name'])}</b> на «{html.escape(srv['name'])}».", track=True, closable=True)

        for sale in await self.db.get_expiring_vip_sales():
            await self.db.mark_vip_sale_reminded(int(sale["id"]))
            await safe_send_message(self.bot, int(sale["buyer_tg_id"]), f"⏰ <b>Напоминание о VIP на «{html.escape(sale['server_name'])}»</b>\nПривилегия (<code>{html.escape(sale['player_auth'])}</code>) истекает через 48 ч.", closable=True)

        for g in await self.db.finish_due_giveaways():
            sn, pr = html.escape(g["server_name"]), html.escape(g["prize_title"])
            if g["winner_id"]:
                wn = html.escape(g["winner_name"])
                await safe_send_message(self.bot, int(g["owner_id"]), f"🎁 <b>Розыгрыш на «{sn}» завершён!</b>\nПриз: <b>{pr}</b>\nВсего голосов: <b>{g['total_votes']}</b>\n🏆 Победитель: <b>{wn}</b> (<code>{g['winner_id']}</code>)\n\nСвяжись с игроком или выдай приз на сервере.", closable=True)
                await safe_send_message(self.bot, int(g["winner_id"]), f"🎉 <b>Ты выиграл в розыгрыше сервера «{sn}»!</b>\n🏆 Приз: <b>{pr}</b>\n\nНажми «✉️ Написать админу» в карточке сервера и отправь свой SteamID/Ник для получения приза.", InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌐 Карточка сервера", callback_data=f"mon_srv:{g['server_id']}")]]), closable=True)
            else:
                await safe_send_message(self.bot, int(g["owner_id"]), f"🎁 <b>Розыгрыш «{pr}» на «{sn}» завершён</b> — за это время не было ни одного голоса.", closable=True)

        await self._check_daily_digests(srvs)

    async def _loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                srvs = await self.db.get_all_servers()
                if srvs:
                    await asyncio.gather(*(self._check_one(s) for s in srvs), return_exceptions=True)
                await self._check_background_jobs(srvs)
                self._ticks += 1
                if self._ticks % 30 == 0:
                    await self.db.prune_old_history(7)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("Ошибка MonitorScheduler: %s", e)
            await asyncio.sleep(config.MONITOR_INTERVAL_SEC)


class MonitoringHousekeeper:
    def __init__(self, bot: Bot, mon_db: MonitoringDB, interval_sec: int = 300):
        self.bot, self.mon_db, self.interval_sec = bot, mon_db, max(60, int(interval_sec))
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            logger.info("MonitoringHousekeeper запущен (интервал %s сек).", self.interval_sec)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try: await self._task
            except asyncio.CancelledError: pass

    async def _loop(self) -> None:
        await asyncio.sleep(15)
        while True:
            try:
                ev = await self.mon_db.run_housekeeping(
                    config.MON_TOP_MAX_SLOTS, config.MON_BOOST_MAX_SLOTS, config.MON_BOOST_ROUND_MAX_DAYS,
                    config.MON_BOOST_ROTATE_COOLDOWN_MIN, config.MON_BOOST_FRESH_PROTECT_MIN,
                )
                if ev:
                    await dispatch_monitoring_events(self.bot, ev)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("Ошибка MonitoringHousekeeper: %s", e)
            await asyncio.sleep(self.interval_sec)