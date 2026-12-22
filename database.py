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
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from cryptography.fernet import Fernet, InvalidToken

from config import config

try:
    import audioop
except ImportError:
    audioop = None

logger = logging.getLogger("cs_pilot.core")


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


async def safe_send_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
        return True
    except Exception as e:
        logger.warning("Не удалось отправить сообщение %s: %s", chat_id, e)
        return False


# ==============================================================================
# 1. ШИФРОВАНИЕ ПАРОЛЕЙ (FERNET)
# ==============================================================================

class SecretVault:
    """Шифрует RCON/FTP/MySQL пароли перед сохранением в SQLite."""

    def __init__(self, secret_phrase: str):
        digest = hashlib.sha256(secret_phrase.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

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
        try:
            return self._fernet.decrypt(stored_text[5:].encode("utf-8")).decode("utf-8")
        except InvalidToken:
            return ""


vault = SecretVault(config.ENCRYPTION_KEY)


# ==============================================================================
# 2. ОСНОВНАЯ БАЗА ДАННЫХ (ПОЛЬЗОВАТЕЛИ, СЕРВЕРЫ, БУСТЫ, VIP, СТАТИСТИКА)
# ==============================================================================

ALLOWED_SERVER_FIELDS = {
    "name", "ip", "port", "rcon_password", "ftp_host", "ftp_port", "ftp_user",
    "ftp_pass", "ftp_root", "mysql_host", "mysql_port", "mysql_user",
    "mysql_pass", "mysql_db", "admin_chat_id", "bridge_token", "is_online",
    "last_players", "last_max_players", "last_map", "down_notified",
}


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path, timeout=15.0)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def init(self) -> None:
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
                    created_at TEXT NOT NULL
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
            await conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_online_history_srv
                ON online_history(server_id, created_at)
                """
            )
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
            await conn.commit()
        finally:
            await conn.close()

    # --- Пользователи и PRO ---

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
            cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def is_pro(self, user_id: int) -> bool:
        user = await self.get_user(user_id)
        if not user or not user.get("pro_until"):
            return False
        dt = _parse_iso(user["pro_until"])
        return bool(dt and dt > _now_utc())

    async def grant_pro(self, user_id: int, days: int) -> str:
        now = _now_utc()
        user = await self.get_user(user_id)
        if not user:
            await self.upsert_user(user_id, "", "")
        cur_dt = _parse_iso(user.get("pro_until")) if user else None
        base = cur_dt if (cur_dt and cur_dt > now) else now
        new_until = (base + timedelta(days=days)).isoformat()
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
            cur = await conn.execute("SELECT user_id FROM users")
            return [int(r["user_id"]) for r in await cur.fetchall()]
        finally:
            await conn.close()

    # --- Серверы ---

    async def add_server(self, owner_id: int, name: str, ip: str, port: int) -> int:
        token = secrets.token_hex(16)
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                INSERT INTO servers (owner_id, name, ip, port, bridge_token, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (owner_id, name, ip, port, token, _now_iso()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_user_servers(self, owner_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM servers WHERE owner_id = ? ORDER BY id ASC", (owner_id,))
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def get_all_servers(self) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM servers ORDER BY id ASC")
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def get_server(self, server_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,))
            row = await cur.fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def update_server_field(self, server_id: int, **fields: Any) -> None:
        valid = {k: v for k, v in fields.items() if k in ALLOWED_SERVER_FIELDS}
        if not valid:
            return
        set_clause = ", ".join(f"{k} = ?" for k in valid)
        conn = await self._connect()
        try:
            await conn.execute(f"UPDATE servers SET {set_clause} WHERE id = ?", list(valid.values()) + [server_id])
            await conn.commit()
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
                await conn.execute("DELETE FROM online_history WHERE server_id = ?", (server_id,))
                await conn.execute("DELETE FROM boosts WHERE server_id = ?", (server_id,))
                await conn.execute("DELETE FROM vip_products WHERE server_id = ?", (server_id,))
                await conn.execute("DELETE FROM monitoring_listings WHERE server_id = ?", (server_id,))
                await conn.execute("DELETE FROM server_votes WHERE server_id = ?", (server_id,))
            await conn.commit()
        finally:
            await conn.close()

    # --- История онлайна и лимиты ---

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
            cur = await conn.execute(
                """
                SELECT COALESCE(AVG(players), 0) AS avg_p, COALESCE(MAX(players), 0) AS peak_p
                FROM online_history WHERE server_id = ? AND created_at > ?
                """,
                (server_id, cutoff),
            )
            row = await cur.fetchone()
            return {"avg_players": float(row["avg_p"]), "peak_players": int(row["peak_p"])}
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
            await conn.execute(
                "INSERT INTO usage_logs (user_id, action, created_at) VALUES (?, ?, ?)",
                (user_id, action, _now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def count_usage_since(self, user_id: int, action: str, hours: int) -> int:
        cutoff = (_now_utc() - timedelta(hours=hours)).isoformat()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT COUNT(*) AS c FROM usage_logs WHERE user_id = ? AND action = ? AND created_at > ?",
                (user_id, action, cutoff),
            )
            return int((await cur.fetchone())["c"])
        finally:
            await conn.close()

    # --- Раскрутки (трекер бустов) ---

    async def add_boost(
        self, server_id: int, owner_id: int, service_name: str, cost_rub: float, duration_hours: int, players_before: int
    ) -> int:
        now = _now_utc()
        ends_at = (now + timedelta(hours=duration_hours)).isoformat()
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
                 players_before, players_before, ends_at, now.isoformat()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_server_boosts(self, server_id: int, limit: int = 8) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT * FROM boosts WHERE server_id = ? ORDER BY id DESC LIMIT ?",
                (server_id, limit),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def get_active_boosts(self) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM boosts WHERE is_active = 1")
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def update_boost(self, boost_id: int, peak_players: Optional[int] = None, reminded: Optional[int] = None, is_active: Optional[int] = None) -> None:
        sets, vals = [], []
        if peak_players is not None:
            sets.append("peak_players = ?")
            vals.append(peak_players)
        if reminded is not None:
            sets.append("reminded = ?")
            vals.append(reminded)
        if is_active is not None:
            sets.append("is_active = ?")
            vals.append(is_active)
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
                """
                INSERT INTO vip_products
                    (server_id, title, flags, days, price_rub, price_stars, delivery_method, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (server_id, title, flags, days, price_rub, price_stars, delivery_method),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_server_products(self, server_id: int) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT * FROM vip_products WHERE server_id = ? AND is_active = 1 ORDER BY id ASC",
                (server_id,),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def get_vip_product(self, product_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM vip_products WHERE id = ?", (product_id,))
            row = await cur.fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def delete_vip_product(self, product_id: int, server_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "UPDATE vip_products SET is_active = 0 WHERE id = ? AND server_id = ?",
                (product_id, server_id),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def add_vip_sale(
        self, product_id: int, server_id: int, buyer_tg_id: int, player_auth: str, player_pass: str, flags: str, days: int
    ) -> int:
        now = _now_utc()
        exp = (now + timedelta(days=days)).isoformat()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                INSERT INTO vip_sales
                    (product_id, server_id, buyer_tg_id, player_auth, player_pass, flags, days, expires_at, reminded, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (product_id, server_id, buyer_tg_id, player_auth, player_pass, flags, days, exp, now.isoformat()),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_expiring_vip_sales(self) -> List[Dict[str, Any]]:
        now = _now_utc()
        cutoff = (now + timedelta(hours=48)).isoformat()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT vs.*, s.name AS server_name
                FROM vip_sales vs
                JOIN servers s ON s.id = vs.server_id
                WHERE vs.reminded = 0 AND vs.expires_at > ? AND vs.expires_at <= ?
                """,
                (now.isoformat(), cutoff),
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

    # --- Краши и статистика бота ---

    async def record_crash(self, server_id: int, signature: str, plugin_name: str, summary: str) -> bool:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT id FROM crash_logs WHERE server_id = ? AND signature = ? LIMIT 1",
                (server_id, signature),
            )
            if await cur.fetchone():
                return False
            await conn.execute(
                "INSERT INTO crash_logs (server_id, signature, plugin_name, summary, created_at) VALUES (?, ?, ?, ?, ?)",
                (server_id, signature, plugin_name, summary[:250], _now_iso()),
            )
            await conn.commit()
            return True
        finally:
            await conn.close()

    async def get_bot_stats(self) -> Dict[str, int]:
        now = _now_iso()
        conn = await self._connect()
        try:
            u = int((await (await conn.execute("SELECT COUNT(*) AS c FROM users")).fetchone())["c"])
            pu = int((await (await conn.execute("SELECT COUNT(*) AS c FROM users WHERE pro_until > ?", (now,))).fetchone())["c"])
            s = int((await (await conn.execute("SELECT COUNT(*) AS c FROM servers")).fetchone())["c"])
            b = int((await (await conn.execute("SELECT COUNT(*) AS c FROM boosts WHERE is_active = 1")).fetchone())["c"])
            v = int((await (await conn.execute("SELECT COUNT(*) AS c FROM vip_sales")).fetchone())["c"])
            c = int((await (await conn.execute("SELECT COUNT(*) AS c FROM crash_logs")).fetchone())["c"])
            return {"users": u, "pro_users": pu, "servers": s, "active_boosts": b, "vip_sales": v, "crashes": c}
        finally:
            await conn.close()


# ==============================================================================
# 3. БАЗА ПУБЛИЧНОГО МОНИТОРИНГА (ТОП, БУСТ ПО КРУГУ, VIP, ГОЛОСА, ЗАКАЗЫ)
# ==============================================================================

class MonitoringDB:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self, immediate: bool = False) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(
            self.db_path, timeout=15.0, isolation_level=None if immediate else ""
        )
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
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS server_votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_server_votes_lookup
                ON server_votes(server_id, user_id, created_at)
                """
            )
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
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS boost_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS top_waitlist (
                    user_id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monitoring_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            await conn.commit()
        finally:
            await conn.close()

    async def _ensure_listing_tx(self, conn: aiosqlite.Connection, server_id: int, default_public: int = 0) -> None:
        cur = await conn.execute("SELECT server_id FROM monitoring_listings WHERE server_id = ?", (server_id,))
        if not await cur.fetchone():
            await conn.execute(
                "INSERT INTO monitoring_listings (server_id, is_public, updated_at) VALUES (?, ?, ?)",
                (server_id, default_public, _now_iso()),
            )

    async def _log_history_tx(self, conn: aiosqlite.Connection, server_id: int, event_type: str, note: str) -> None:
        await conn.execute(
            "INSERT INTO boost_history (server_id, event_type, note, created_at) VALUES (?, ?, ?, ?)",
            (server_id, event_type, note[:250], _now_iso()),
        )

    async def _next_wait_seq_tx(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("SELECT COALESCE(MAX(boost_wait_seq), 0) AS m FROM monitoring_listings")
        return int((await cur.fetchone())["m"]) + 1

    async def _reindex_boost_tx(self, conn: aiosqlite.Connection) -> None:
        cur = await conn.execute(
            """
            SELECT server_id FROM monitoring_listings
            WHERE boost_pos IS NOT NULL AND boost_rounds > 0 AND is_banned = 0
            ORDER BY boost_pos ASC, server_id ASC
            """
        )
        for idx, r in enumerate(await cur.fetchall(), start=1):
            await conn.execute("UPDATE monitoring_listings SET boost_pos = ? WHERE server_id = ?", (idx, int(r["server_id"])))

    async def _get_server_meta_tx(self, conn: aiosqlite.Connection, server_id: int) -> Dict[str, Any]:
        cur = await conn.execute("SELECT id, owner_id, name, ip, port FROM servers WHERE id = ?", (server_id,))
        row = await cur.fetchone()
        return dict(row) if row else {}

    async def set_listing_public(self, server_id: int, is_public: bool) -> Tuple[bool, str]:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK")
                return False, "Сервер не найден."
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            row = await (await conn.execute("SELECT is_banned FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            if is_public and row and int(row["is_banned"]):
                await conn.execute("ROLLBACK")
                return False, "Сервер скрыт модератором."
            await conn.execute(
                "UPDATE monitoring_listings SET is_public = ?, updated_at = ? WHERE server_id = ?",
                (1 if is_public else 0, _now_iso(), server_id),
            )
            await conn.execute("COMMIT")
            return True, "Сервер опубликован в мониторинге." if is_public else "Сервер скрыт из мониторинга."
        except Exception as e:
            await conn.execute("ROLLBACK")
            return False, f"Ошибка БД: {e}"
        finally:
            await conn.close()

    async def set_listing_mod(self, server_id: int, mod_type: str) -> None:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            await conn.execute(
                "UPDATE monitoring_listings SET mod_type = ?, updated_at = ? WHERE server_id = ?",
                (mod_type[:30], _now_iso(), server_id),
            )
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK")
            raise
        finally:
            await conn.close()

    async def set_listing_description(self, server_id: int, description: str) -> None:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            await conn.execute(
                "UPDATE monitoring_listings SET description = ?, updated_at = ? WHERE server_id = ?",
                (description.strip()[:250], _now_iso(), server_id),
            )
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK")
            raise
        finally:
            await conn.close()

    async def get_catalog_page(
        self, tab: str = "all", mod_filter: str = "", search_query: str = "", page: int = 1, page_size: int = 6
    ) -> Dict[str, Any]:
        now = _now_iso()
        conditions = ["m.is_public = 1", "m.is_banned = 0"]
        qparams: Dict[str, Any] = {"now": now}

        if tab == "top":
            conditions.append("m.top_slot IS NOT NULL AND m.top_until > :now")
        elif tab == "boost":
            conditions.append("m.boost_pos IS NOT NULL AND m.boost_rounds > 0")
        elif tab == "vip":
            conditions.append("m.vip_until IS NOT NULL AND m.vip_until > :now")

        if mod_filter:
            conditions.append("m.mod_type = :mod")
            qparams["mod"] = mod_filter

        if search_query.strip():
            conditions.append("(s.name LIKE :q ESCAPE '\\' OR s.ip LIKE :q ESCAPE '\\' OR m.description LIKE :q ESCAPE '\\')")
            qparams["q"] = f"%{_like_escape(search_query.strip())}%"

        where_sql = " AND ".join(conditions)
        conn = await self._connect()
        try:
            cnt_cur = await conn.execute(
                f"SELECT COUNT(*) AS c FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE {where_sql}",
                qparams,
            )
            total = int((await cnt_cur.fetchone())["c"])
            total_pages = max(1, math.ceil(total / page_size))
            safe_page = max(1, min(page, total_pages))
            qparams["limit"] = page_size
            qparams["offset"] = (safe_page - 1) * page_size

            cur = await conn.execute(
                f"""
                SELECT
                    s.id, s.owner_id, s.name, s.ip, s.port,
                    s.is_online, s.last_players, s.last_max_players, s.last_map,
                    m.is_public, m.is_banned, m.mod_type, m.description, m.votes_total,
                    m.vip_until, m.top_slot, m.top_until,
                    m.boost_pos, m.boost_rounds, m.boost_wait_seq, m.boost_added_at,
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1 ELSE 0 END AS is_top,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                    CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 1 ELSE 0 END AS is_vip
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE {where_sql}
                ORDER BY
                    CASE
                        WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1
                        WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 2
                        WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 3
                        ELSE 4
                    END ASC,
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN m.top_slot ELSE 9999 END ASC,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN m.boost_pos ELSE 9999 END ASC,
                    s.is_online DESC, m.votes_total DESC, s.last_players DESC, s.id DESC
                LIMIT :limit OFFSET :offset
                """,
                qparams,
            )
            return {"items": [dict(r) for r in await cur.fetchall()], "total": total, "page": safe_page, "total_pages": total_pages}
        finally:
            await conn.close()

    async def get_public_server(self, server_id: int) -> Optional[Dict[str, Any]]:
        now = _now_iso()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT
                    s.id, s.owner_id, s.name, s.ip, s.port,
                    s.is_online, s.last_players, s.last_max_players, s.last_map,
                    COALESCE(m.is_public, 0) AS is_public,
                    COALESCE(m.is_banned, 0) AS is_banned,
                    COALESCE(m.mod_type, 'Public') AS mod_type,
                    COALESCE(m.description, '') AS description,
                    COALESCE(m.votes_total, 0) AS votes_total,
                    m.vip_until, m.top_slot, m.top_until,
                    m.boost_pos, COALESCE(m.boost_rounds, 0) AS boost_rounds,
                    m.boost_wait_seq, m.boost_added_at,
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now THEN 1 ELSE 0 END AS is_top,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                    CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now THEN 1 ELSE 0 END AS is_vip
                FROM servers s
                LEFT JOIN monitoring_listings m ON m.server_id = s.id
                WHERE s.id = :sid
                """,
                {"now": now, "sid": server_id},
            )
            row = await cur.fetchone()
            if not row:
                return None
            data = dict(row)
            reserve_pos = None
            if data["boost_pos"] is None and int(data["boost_rounds"]) > 0 and data["boost_wait_seq"] is not None:
                rcur = await conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM monitoring_listings
                    WHERE boost_pos IS NULL AND boost_rounds > 0 AND is_banned = 0 AND boost_wait_seq <= ?
                    """,
                    (data["boost_wait_seq"],),
                )
                reserve_pos = int((await rcur.fetchone())["c"])
            data["reserve_pos"] = reserve_pos
            return data
        finally:
            await conn.close()

    async def get_monitoring_stats(self) -> Dict[str, Any]:
        now = _now_iso()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT
                    COUNT(CASE WHEN m.is_public = 1 AND m.is_banned = 0 THEN 1 END) AS public_cnt,
                    COUNT(CASE WHEN m.top_slot IS NOT NULL AND m.top_until > :now AND m.is_banned = 0 THEN 1 END) AS top_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS boost_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS reserve_cnt,
                    COUNT(CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > :now AND m.is_banned = 0 THEN 1 END) AS vip_cnt,
                    COUNT(CASE WHEN m.is_banned = 1 THEN 1 END) AS banned_cnt
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                """,
                {"now": now},
            )
            return dict(await cur.fetchone())
        finally:
            await conn.close()

    async def get_top_slots_info(self, max_slots: int) -> Dict[str, Any]:
        now = _now_iso()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT m.top_slot, m.top_until, s.id AS server_id, s.name, s.ip, s.port
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.top_slot IS NOT NULL AND m.top_until > ? AND m.is_banned = 0
                ORDER BY m.top_slot ASC
                """,
                (now,),
            )
            occupied = {int(r["top_slot"]): dict(r) for r in await cur.fetchall()}
            free_slots = [i for i in range(1, max_slots + 1) if i not in occupied]
            earliest = min((v["top_until"] for v in occupied.values()), default=None)
            return {"occupied": occupied, "free_slots": free_slots, "earliest_until": earliest}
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
                "SELECT m.votes_total, m.is_public, m.is_banned FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.server_id = ?",
                (server_id,),
            )).fetchone()
            if not row or not int(row["is_public"]) or int(row["is_banned"]):
                await conn.execute("ROLLBACK")
                return False, "Сервер недоступен для голосования.", 0
            prev = await (await conn.execute(
                "SELECT created_at FROM server_votes WHERE server_id = ? AND user_id = ? AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (server_id, user_id, cutoff),
            )).fetchone()
            if prev:
                prev_dt = _parse_iso(prev["created_at"]) or now
                left_sec = max(60, int((prev_dt + timedelta(hours=24) - now).total_seconds()))
                await conn.execute("ROLLBACK")
                return False, f"Ты уже голосовал. Следующий голос через {left_sec // 3600} ч {(left_sec % 3600) // 60} мин.", int(row["votes_total"])
            await conn.execute("INSERT INTO server_votes (server_id, user_id, created_at) VALUES (?, ?, ?)", (server_id, user_id, now.isoformat()))
            new_total = int(row["votes_total"]) + 1
            await conn.execute("UPDATE monitoring_listings SET votes_total = ?, updated_at = ? WHERE server_id = ?", (new_total, now.isoformat(), server_id))
            await conn.execute("COMMIT")
            return True, "Спасибо! Голос засчитан.", new_total
        except Exception as e:
            await conn.execute("ROLLBACK")
            return False, f"Ошибка голосования: {e}", 0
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
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute(
                "SELECT is_banned, boost_pos, boost_rounds FROM monitoring_listings WHERE server_id = ?", (server_id,)
            )).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            prev_pos = lrow["boost_pos"]
            new_rounds = max(0, int(lrow["boost_rounds"])) + int(add_rounds)
            qcur = await conn.execute(
                """
                SELECT m.server_id, m.boost_rounds, s.owner_id, s.name
                FROM monitoring_listings m JOIN servers s ON s.id = m.server_id
                WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0
                ORDER BY m.boost_pos ASC, m.server_id ASC
                """
            )
            active = [dict(r) for r in await qcur.fetchall() if int(r["server_id"]) != server_id]
            active.insert(0, {"server_id": server_id, "boost_rounds": new_rounds, "owner_id": srv["owner_id"], "name": srv["name"]})

            if len(active) > max_slots:
                tail = active.pop()
                t_sid, t_rounds = int(tail["server_id"]), max(0, int(tail["boost_rounds"]) - 1)
                if t_rounds > 0:
                    wseq = await self._next_wait_seq_tx(conn)
                    await conn.execute(
                        "UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ? WHERE server_id = ?",
                        (t_rounds, wseq, now, t_sid),
                    )
                    await self._log_history_tx(conn, t_sid, "rotate", f"Вытеснен в резерв круга, осталось: {t_rounds}")
                    events.append({"event": "boost_rotated", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": t_rounds})
                else:
                    await conn.execute(
                        "UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?",
                        (now, t_sid),
                    )
                    await self._log_history_tx(conn, t_sid, "evict", "Круги закончились, вытеснен из буста")
                    events.append({"event": "boost_evicted", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": 0})

            for idx, item in enumerate(active, start=1):
                sid = int(item["server_id"])
                if sid == server_id:
                    await conn.execute(
                        "UPDATE monitoring_listings SET is_public = 1, boost_pos = ?, boost_rounds = ?, boost_wait_seq = NULL, boost_added_at = ?, updated_at = ? WHERE server_id = ?",
                        (idx, new_rounds, now, now, sid),
                    )
                else:
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?", (idx, now, sid))

            await self._log_history_tx(conn, server_id, "bump" if prev_pos is not None else "add", f"+{add_rounds} кр., всего: {new_rounds}")
            await conn.execute("COMMIT")
            return {"ok": True, "pos": 1, "rounds": new_rounds, "events": events}
        except Exception as e:
            await conn.execute("ROLLBACK")
            return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def apply_top_purchase(self, server_id: int, days: int, max_slots: int) -> Dict[str, Any]:
        now_dt = _now_utc()
        now = now_dt.isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute(
                "SELECT is_banned, top_slot, top_until FROM monitoring_listings WHERE server_id = ?", (server_id,)
            )).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            cur_slot = lrow["top_slot"]
            cur_dt = _parse_iso(lrow["top_until"])
            if cur_slot is not None and cur_dt and cur_dt > now_dt:
                new_until = (cur_dt + timedelta(days=days)).isoformat()
                await conn.execute(
                    "UPDATE monitoring_listings SET is_public = 1, top_until = ?, top_reminded = 0, updated_at = ? WHERE server_id = ?",
                    (new_until, now, server_id),
                )
                await self._log_history_tx(conn, server_id, "top_set", f"Продление ТОП #{cur_slot} +{days} дн.")
                await conn.execute("COMMIT")
                return {"ok": True, "slot": int(cur_slot), "until": new_until, "extended": True}

            occ_cur = await conn.execute(
                "SELECT top_slot FROM monitoring_listings WHERE top_slot IS NOT NULL AND top_until > ? AND is_banned = 0", (now,)
            )
            occupied = {int(r["top_slot"]) for r in await occ_cur.fetchall()}
            chosen = next((i for i in range(1, max_slots + 1) if i not in occupied), None)
            if chosen is None:
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Все места в ТОПе сейчас заняты.", "full": True}

            new_until = (now_dt + timedelta(days=days)).isoformat()
            await conn.execute(
                "UPDATE monitoring_listings SET is_public = 1, top_slot = ?, top_until = ?, top_reminded = 0, updated_at = ? WHERE server_id = ?",
                (chosen, new_until, now, server_id),
            )
            await self._log_history_tx(conn, server_id, "top_set", f"ТОП #{chosen} на {days} дн.")
            await conn.execute("COMMIT")
            return {"ok": True, "slot": chosen, "until": new_until, "extended": False}
        except Exception as e:
            await conn.execute("ROLLBACK")
            return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def apply_vip_purchase(self, server_id: int, days: int) -> Dict[str, Any]:
        now_dt = _now_utc()
        now = now_dt.isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            if not await self._get_server_meta_tx(conn, server_id):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер не найден."}
            await self._ensure_listing_tx(conn, server_id, default_public=1)
            lrow = await (await conn.execute(
                "SELECT is_banned, vip_until FROM monitoring_listings WHERE server_id = ?", (server_id,)
            )).fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            cur_dt = _parse_iso(lrow["vip_until"])
            base = cur_dt if (cur_dt and cur_dt > now_dt) else now_dt
            new_until = (base + timedelta(days=days)).isoformat()
            await conn.execute(
                "UPDATE monitoring_listings SET is_public = 1, vip_until = ?, vip_reminded = 0, updated_at = ? WHERE server_id = ?",
                (new_until, now, server_id),
            )
            await self._log_history_tx(conn, server_id, "vip_set", f"VIP +{days} дн.")
            await conn.execute("COMMIT")
            return {"ok": True, "until": new_until}
        except Exception as e:
            await conn.execute("ROLLBACK")
            return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def create_order(
        self, server_id: int, buyer_id: int, order_type: str, pack_code: str,
        amount_rub: int, amount_stars: int, payment_method: str, external_ref: str = ""
    ) -> int:
        now = _now_iso()
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                INSERT INTO monitoring_orders
                    (server_id, buyer_id, order_type, pack_code, amount_rub, amount_stars,
                     payment_method, status, external_ref, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (server_id, buyer_id, order_type, pack_code, amount_rub, amount_stars, payment_method, external_ref, now, now),
            )
            await conn.commit()
            return int(cur.lastrowid)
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
            cur = await conn.execute(
                "UPDATE monitoring_orders SET status = 'applying', updated_at = ? WHERE id = ? AND status IN ('pending', 'paid')",
                (_now_iso(), order_id),
            )
            ok = cur.rowcount == 1
            await conn.execute("COMMIT")
            return ok
        except Exception:
            await conn.execute("ROLLBACK")
            return False
        finally:
            await conn.close()

    async def update_order_status(self, order_id: int, status: str, details: str = "") -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "UPDATE monitoring_orders SET status = ?, details = ?, updated_at = ? WHERE id = ?",
                (status, details[:300], _now_iso(), order_id),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def admin_toggle_ban(self, server_id: int) -> Tuple[bool, str]:
        now = _now_iso()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            row = await (await conn.execute("SELECT is_banned FROM monitoring_listings WHERE server_id = ?", (server_id,))).fetchone()
            new_ban = 0 if int(row["is_banned"]) else 1
            if new_ban == 1:
                await conn.execute(
                    """
                    UPDATE monitoring_listings
                    SET is_banned = 1, is_public = 0, boost_pos = NULL, boost_rounds = 0,
                        boost_wait_seq = NULL, top_slot = NULL, top_until = NULL, updated_at = ?
                    WHERE server_id = ?
                    """,
                    (now, server_id),
                )
                await self._reindex_boost_tx(conn)
                await self._log_history_tx(conn, server_id, "admin_hide", "Скрыт/заблокирован админом")
                msg = "Сервер скрыт из мониторинга и снят с ТОП/Буст."
            else:
                await conn.execute("UPDATE monitoring_listings SET is_banned = 0, updated_at = ? WHERE server_id = ?", (now, server_id))
                await self._log_history_tx(conn, server_id, "admin_unhide", "Разблокирован админом")
                msg = "Блокировка снята. Владелец снова может опубликовать сервер."
            await conn.execute("COMMIT")
            return True, msg
        except Exception as e:
            await conn.execute("ROLLBACK")
            return False, f"Ошибка БД: {e}"
        finally:
            await conn.close()

    async def get_recent_history(self, limit: int = 12) -> List[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                """
                SELECT h.server_id, h.event_type, h.note, h.created_at, COALESCE(s.name, 'Удалённый сервер') AS name
                FROM boost_history h LEFT JOIN servers s ON s.id = h.server_id
                ORDER BY h.id DESC LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    async def run_housekeeping(
        self, top_max_slots: int, boost_max_slots: int, round_max_days: int, rotate_cooldown_min: int, fresh_protect_min: int
    ) -> List[Dict[str, Any]]:
        now_dt = _now_utc()
        now = now_dt.isoformat()
        remind_cutoff = (now_dt + timedelta(hours=24)).isoformat()
        stagnant_cutoff = (now_dt - timedelta(days=round_max_days)).isoformat()
        notifications: List[Dict[str, Any]] = []
        freed_top = False

        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")

            # Очистка удалённых серверов
            for r in await (await conn.execute("SELECT server_id FROM monitoring_listings WHERE server_id NOT IN (SELECT id FROM servers)")).fetchall():
                osid = int(r["server_id"])
                await conn.execute("DELETE FROM monitoring_listings WHERE server_id = ?", (osid,))
                await conn.execute("DELETE FROM server_votes WHERE server_id = ?", (osid,))

            # Истечение ТОП
            for row in await (await conn.execute(
                "SELECT m.server_id, m.top_slot, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.top_slot IS NOT NULL AND m.top_until <= ?",
                (now,),
            )).fetchall():
                sid, slot = int(row["server_id"]), int(row["top_slot"])
                await conn.execute("UPDATE monitoring_listings SET top_slot = NULL, top_until = NULL, top_reminded = 0, updated_at = ? WHERE server_id = ?", (now, sid))
                await self._log_history_tx(conn, sid, "top_expire", f"ТОП #{slot} истёк")
                notifications.append({"event": "top_expired", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "slot": slot})
                freed_top = True

            # Напоминания ТОП (24ч)
            for row in await (await conn.execute(
                "SELECT m.server_id, m.top_slot, m.top_until, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.top_slot IS NOT NULL AND m.top_reminded = 0 AND m.top_until > ? AND m.top_until <= ?",
                (now, remind_cutoff),
            )).fetchall():
                sid = int(row["server_id"])
                await conn.execute("UPDATE monitoring_listings SET top_reminded = 1 WHERE server_id = ?", (sid,))
                notifications.append({"event": "top_remind", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "slot": int(row["top_slot"]), "until": row["top_until"]})

            # Истечение VIP
            for row in await (await conn.execute(
                "SELECT m.server_id, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.vip_until IS NOT NULL AND m.vip_until <= ?",
                (now,),
            )).fetchall():
                sid = int(row["server_id"])
                await conn.execute("UPDATE monitoring_listings SET vip_until = NULL, vip_reminded = 0, updated_at = ? WHERE server_id = ?", (now, sid))
                await self._log_history_tx(conn, sid, "vip_expire", "VIP-выделение истекло")
                notifications.append({"event": "vip_expired", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"]})

            # Напоминания VIP (24ч)
            for row in await (await conn.execute(
                "SELECT m.server_id, m.vip_until, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.vip_until IS NOT NULL AND m.vip_reminded = 0 AND m.vip_until > ? AND m.vip_until <= ?",
                (now, remind_cutoff),
            )).fetchall():
                sid = int(row["server_id"])
                await conn.execute("UPDATE monitoring_listings SET vip_reminded = 1 WHERE server_id = ?", (sid,))
                notifications.append({"event": "vip_remind", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "until": row["vip_until"]})

            # Защита от застоя буста
            for row in await (await conn.execute(
                "SELECT m.server_id, m.boost_rounds, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.boost_added_at <= ?",
                (stagnant_cutoff,),
            )).fetchall():
                sid = int(row["server_id"])
                rem = max(0, int(row["boost_rounds"]) - 1)
                if rem == 0:
                    await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?", (now, sid))
                    await self._log_history_tx(conn, sid, "expire_round", f"Застой {round_max_days} дн., буст завершён")
                    notifications.append({"event": "boost_evicted", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "rounds_left": 0})
                else:
                    await conn.execute("UPDATE monitoring_listings SET boost_rounds = ?, boost_added_at = ?, updated_at = ? WHERE server_id = ?", (rem, now, now, sid))
                    await self._log_history_tx(conn, sid, "expire_round", f"Списан круг за {round_max_days} дн., ост.: {rem}")
                    notifications.append({"event": "boost_round_tick", "server_id": sid, "owner_id": row["owner_id"], "name": row["name"], "rounds_left": rem})

            await self._reindex_boost_tx(conn)

            # Ротация из резерва круга
            waiting = await (await conn.execute(
                "SELECT m.server_id, m.boost_rounds, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0 ORDER BY m.boost_wait_seq ASC, m.server_id ASC LIMIT 1"
            )).fetchone()
            if waiting:
                active_list = [dict(r) for r in await (await conn.execute(
                    "SELECT m.server_id, m.boost_rounds, m.boost_added_at, s.owner_id, s.name FROM monitoring_listings m JOIN servers s ON s.id = m.server_id WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 ORDER BY m.boost_pos ASC, m.server_id ASC"
                )).fetchall()]
                can_rotate = len(active_list) < boost_max_slots
                if not can_rotate:
                    st_row = await (await conn.execute("SELECT value FROM monitoring_state WHERE key = 'last_rotation_at'")).fetchone()
                    last_rot = _parse_iso(st_row["value"]) if st_row else None
                    top_added = _parse_iso(active_list[0]["boost_added_at"]) if active_list else None
                    rot_ok = (last_rot is None) or (now_dt - last_rot >= timedelta(minutes=rotate_cooldown_min))
                    fresh_ok = (top_added is None) or (now_dt - top_added >= timedelta(minutes=fresh_protect_min))
                    can_rotate = rot_ok and fresh_ok

                if can_rotate:
                    w_sid = int(waiting["server_id"])
                    active_list.insert(0, {"server_id": w_sid, "boost_rounds": int(waiting["boost_rounds"]), "owner_id": waiting["owner_id"], "name": waiting["name"]})
                    if len(active_list) > boost_max_slots:
                        tail = active_list.pop()
                        t_sid, t_rounds = int(tail["server_id"]), max(0, int(tail["boost_rounds"]) - 1)
                        if t_rounds > 0:
                            wseq = await self._next_wait_seq_tx(conn)
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ? WHERE server_id = ?", (t_rounds, wseq, now, t_sid))
                            notifications.append({"event": "boost_rotated", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": t_rounds})
                        else:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ? WHERE server_id = ?", (now, t_sid))
                            notifications.append({"event": "boost_evicted", "server_id": t_sid, "owner_id": tail["owner_id"], "name": tail["name"], "rounds_left": 0})
                    for idx, item in enumerate(active_list, start=1):
                        sid = int(item["server_id"])
                        if sid == w_sid:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, boost_wait_seq = NULL, boost_added_at = ?, updated_at = ? WHERE server_id = ?", (idx, now, now, sid))
                        else:
                            await conn.execute("UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?", (idx, now, sid))
                    await conn.execute("INSERT OR REPLACE INTO monitoring_state (key, value) VALUES ('last_rotation_at', ?)", (now,))
                    await self._log_history_tx(conn, w_sid, "rotate", "Возвращён из резерва на #1")
                    notifications.append({"event": "boost_returned", "server_id": w_sid, "owner_id": waiting["owner_id"], "name": waiting["name"], "rounds_left": int(waiting["boost_rounds"])})

            if freed_top:
                wl_users = [int(r["user_id"]) for r in await (await conn.execute("SELECT user_id FROM top_waitlist")).fetchall()]
                if wl_users:
                    await conn.execute("DELETE FROM top_waitlist")
                    for uid in wl_users:
                        notifications.append({"event": "top_slot_free", "user_id": uid})

            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK")
            raise
        finally:
            await conn.close()
        return notifications


# ==============================================================================
# 4. ДВИЖОК CS 1.6 (A2S, RCON, FTP, MYSQL, ДОКТОР КРАШЕЙ, FASTDL)
# ==============================================================================

async def query_server_a2s(ip: str, port: int, timeout: float = 3.0, with_players: bool = False) -> Dict[str, Any]:
    address = (ip, int(port))
    try:
        info = await a2s.ainfo(address, timeout=timeout)
        players_list: List[Dict[str, Any]] = []
        if with_players:
            try:
                for p in await a2s.aplayers(address, timeout=timeout):
                    if p.name:
                        players_list.append({"name": p.name, "score": p.score, "duration": int(p.duration)})
            except Exception:
                pass
        bots = getattr(info, "bot_count", 0) or 0
        total = getattr(info, "player_count", 0) or 0
        return {
            "online": True,
            "name": getattr(info, "server_name", "CS 1.6 Server"),
            "map": getattr(info, "map_name", "unknown"),
            "players": total,
            "human_players": max(0, total - bots),
            "bots": bots,
            "max_players": getattr(info, "max_players", 32),
            "player_list": players_list,
        }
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
        match = re.search(r"challenge rcon\s+(\d+)", data.decode("utf-8", errors="replace"))
        if not match:
            return False, "Сервер не выдал RCON challenge."
        payload = f'\xff\xff\xff\xffrcon {match.group(1)} "{password}" {command}\n'.encode("utf-8")
        sock.sendto(payload, addr)
        chunks: List[str] = []
        sock.settimeout(0.7)
        while True:
            try:
                resp, _ = sock.recvfrom(8192)
                resp = resp[5:] if resp.startswith(b"\xff\xff\xff\xffl") else (resp[4:] if resp.startswith(b"\xff\xff\xff\xff") else resp)
                chunks.append(resp.decode("utf-8", errors="replace"))
            except socket.timeout:
                break
        result = "".join(chunks).strip()
        if "Bad rcon_password" in result:
            return False, "Неверный RCON-пароль."
        return True, result or "Команда выполнена (пустой ответ)."
    except socket.timeout:
        return False, "Таймаут RCON."
    except Exception as e:
        return False, f"Ошибка RCON: {e}"
    finally:
        sock.close()


async def send_hl1_rcon(ip: str, port: int, encrypted_password: str, command: str) -> Tuple[bool, str]:
    return await asyncio.to_thread(_sync_hl1_rcon, ip, port, vault.decrypt(encrypted_password), command)


def _ftp_connect(host: str, port: int, user: str, password: str) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(host, int(port or 21), timeout=8)
    ftp.login(user, password)
    ftp.set_pasv(True)
    return ftp


def _sync_fetch_error_log(host: str, port: int, user: str, password: str, ftp_root: str) -> Tuple[bool, str, str]:
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{ftp_root.rstrip('/')}/addons/amxmodx/logs")
        logs = sorted([f for f in ftp.nlst() if os.path.basename(f).startswith("error_") and f.endswith(".log")], reverse=True)
        if not logs:
            return True, "", ""
        latest = os.path.basename(logs[0])
        buf = io.BytesIO()
        ftp.retrbinary(f"RETR {latest}", buf.write)
        return True, latest, buf.getvalue().decode("utf-8", errors="replace")[-4500:]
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
    return await asyncio.to_thread(
        _sync_fetch_error_log, server["ftp_host"], server.get("ftp_port", 21),
        server["ftp_user"], vault.decrypt(server.get("ftp_pass", "")), server.get("ftp_root", "/cstrike"),
    )


def _sync_disable_plugin(host: str, port: int, user: str, password: str, ftp_root: str, plugin_name: str) -> Tuple[bool, str]:
    target = plugin_name.strip().lower()
    if not target.endswith(".amxx"):
        target += ".amxx"
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{ftp_root.rstrip('/')}/addons/amxmodx/configs")
        buf = io.BytesIO()
        ftp.retrbinary("RETR plugins.ini", buf.write)
        lines = buf.getvalue().decode("utf-8", errors="replace").splitlines()
        changed, new_lines = False, []
        for line in lines:
            st = line.strip()
            if st and not st.startswith(";") and st.split()[0].lower() == target:
                new_lines.append(f";[DisabledByBot] {line}")
                changed = True
            else:
                new_lines.append(line)
        if not changed:
            return False, f"Плагин {target} не найден активным в plugins.ini."
        ftp.storbinary("STOR plugins.ini", io.BytesIO(("\n".join(new_lines) + "\n").encode("utf-8")))
        return True, f"Плагин {target} закомментирован в plugins.ini."
    except Exception as e:
        return False, f"Ошибка записи plugins.ini: {e}"
    finally:
        if ftp:
            try:
                ftp.quit()
            except Exception:
                pass


async def disable_plugin_ftp(server: Dict[str, Any], plugin_name: str) -> Tuple[bool, str]:
    if not server.get("ftp_host") or not server.get("ftp_user"):
        return False, "FTP-доступ не настроен."
    return await asyncio.to_thread(
        _sync_disable_plugin, server["ftp_host"], server.get("ftp_port", 21),
        server["ftp_user"], vault.decrypt(server.get("ftp_pass", "")), server.get("ftp_root", "/cstrike"), plugin_name,
    )


def _sync_add_vip_users_ini(
    host: str, port: int, user: str, password: str, ftp_root: str, player_auth: str, player_pass: str, flags: str, comment: str
) -> Tuple[bool, str]:
    acc_flags = "ce" if player_auth.upper().startswith("STEAM_") else "a"
    safe_pass = "" if acc_flags == "ce" else player_pass
    entry = f'"{player_auth}" "{safe_pass}" "{flags}" "{acc_flags}" ; {comment}'
    ftp = None
    try:
        ftp = _ftp_connect(host, port, user, password)
        ftp.cwd(f"{ftp_root.rstrip('/')}/addons/amxmodx/configs")
        buf = io.BytesIO()
        ftp.retrbinary("RETR users.ini", buf.write)
        updated = f"{buf.getvalue().decode('utf-8', errors='replace').rstrip()}\n{entry}\n"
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


async def add_vip_mysql(server: Dict[str, Any], player_auth: str, player_pass: str, flags: str, days: int) -> Tuple[bool, str]:
    acc_flags = "ce" if player_auth.upper().startswith("STEAM_") else "a"
    now_ts = int(time.time())
    try:
        conn = await aiomysql.connect(
            host=server["mysql_host"], port=int(server.get("mysql_port") or 3306),
            user=server["mysql_user"], password=vault.decrypt(server.get("mysql_pass", "")),
            db=server["mysql_db"], connect_timeout=6,
        )
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO amx_amxadmins (username, password, access, flags, steamid, nickname, ashow, created, expired, days)
                    VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s, %s)
                    """,
                    (player_auth, player_pass if acc_flags == "a" else "", flags, acc_flags, player_auth, player_auth, now_ts, now_ts + days * 86400, days),
                )
            await conn.commit()
            return True, "Привилегия записана в MySQL."
        finally:
            conn.close()
    except Exception as e:
        return False, f"Ошибка MySQL: {e}"


async def deliver_vip_to_server(
    server: Dict[str, Any], player_auth: str, player_pass: str, flags: str, days: int, method: str = "ftp"
) -> Tuple[bool, str]:
    if method == "mysql" and server.get("mysql_host"):
        ok, msg = await add_vip_mysql(server, player_auth, player_pass, flags, days)
    else:
        if not server.get("ftp_host") or not server.get("ftp_user"):
            return False, "Не настроен FTP/MySQL для автовыдачи."
        ok, msg = await asyncio.to_thread(
            _sync_add_vip_users_ini, server["ftp_host"], server.get("ftp_port", 21),
            server["ftp_user"], vault.decrypt(server.get("ftp_pass", "")),
            server.get("ftp_root", "/cstrike"), player_auth, player_pass, flags, f"BotVIP {days}d",
        )
    if ok and server.get("rcon_password"):
        await send_hl1_rcon(server["ip"], server["port"], server["rcon_password"], "amx_reloadadmins")
        msg += " (amx_reloadadmins отправлен)."
    return ok, msg


# --- Доктор крашей (ИИ + базовый справочник) ---

KNOWN_CS16_ERRORS: List[Tuple[str, str, str]] = [
    (r"Run time error 4:\s*index out of bounds", "Выход за пределы массива (Run time error 4).", "Проверь размер массивов под 33 слота (32 + 1) или обнови плагин."),
    (r"Run time error 10:\s*native error", "Ошибка вызова натива (Run time error 10).", "Неверный ID игрока/энтити или отключён зависимый модуль/плагин."),
    (r"SZ_GetSpace:\s*overflow", "Переполнение сетевого буфера (SZ_GetSpace overflow).", "Плагин шлёт слишком много HUD/эффектов за тик. Отключи недавно добавленный плагин."),
    (r"PF_precache_model_I|512\s+limit|precaching", "Превышен лимит 512 прекешей GoldSrc.", "Удали часть кастомных моделей/звуков или подключи unprecacher."),
    (r"Invalid player id|Player out of range|Invalid entity", "Обращение к вышедшему игроку или удалённой энтити.", "В коде не хватает проверки is_user_connected(id) или is_valid_ent(ent)."),
    (r"Plugin file open error|bad load", "Плагин не загрузился (bad load).", "Не хватает модуля (ReAPI, HamSandwich, Fakemeta) или несовместимая версия AMXX."),
    (r"MySQL|Can't connect to MySQL|Lost connection to MySQL", "Обрыв связи с MySQL.", "Проверь доступность БД и настройки sql.cfg."),
]


def extract_plugin_name(log_text: str) -> str:
    m = re.findall(r"\[([a-zA-Z0-9_\-\.]+\.amxx)\]", log_text)
    if m:
        return m[-1]
    m2 = re.findall(r"([a-zA-Z0-9_\-\.]+\.amxx)", log_text)
    return m2[-1] if m2 else ""


async def _ask_ai_crash_analysis(log_text: str) -> Tuple[Optional[str], Optional[str]]:
    ai_key = (config.AI_API_KEY or "").strip()
    ai_url = (config.AI_BASE_URL or "").strip()
    if not ai_key or not ai_url:
        return None, "Не заданы AI_API_KEY или AI_BASE_URL."

    is_sma = "#include" in log_text or "public plugin_init" in log_text
    if is_sma:
        prompt = (
            "Ты разработчик плагинов AMX Mod X (Pawn) для CS 1.6 (ReHLDS). "
            "Найди в коде (.sma) ошибки, баги, выходы за пределы массивов и причины крашей. "
            "Ответь структурированно на русском: 1) найденные ошибки и строки; 2) как исправить. "
            "Не используй Markdown (никаких ` и **), пиши обычным текстом.\n\n"
            f"КОД:\n{log_text[:6000]}"
        )
    else:
        prompt = (
            "Ты опытный технарь серверов CS 1.6 (ReHLDS, AMXX). "
            "Кратко (4–6 предложений на русском) разбери лог: 1) какой плагин/модуль виноват; "
            "2) точная причина; 3) что сделать для исправления. "
            "Не используй Markdown (никаких ` и **), пиши обычным текстом.\n\n"
            f"ЛОГ:\n{log_text[-3500:]}"
        )

    headers = {"Authorization": f"Bearer {ai_key}", "Content-Type": "application/json"}
    payload = {"model": config.AI_MODEL, "messages": [{"role": "user", "content": prompt}], "max_tokens": 700, "temperature": 0.2}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
            async with session.post(ai_url, headers=headers, json=payload) as resp:
                raw = await resp.text()
                if resp.status != 200:
                    err = f"ИИ API HTTP {resp.status}: {raw[:220]}"
                    logger.warning(err)
                    return None, err
                data = json.loads(raw)
                choices = data.get("choices") or []
                content = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                if not content:
                    return None, "ИИ вернул пустой ответ."
                return content, None
    except Exception as e:
        logger.warning("Ошибка ИИ API: %s", e)
        return None, f"Ошибка подключения к ИИ: {e}"


async def analyze_crash_log(log_text: str, use_ai: bool = True, show_ai_error: bool = False) -> Dict[str, Any]:
    clean = log_text.strip()
    tail = clean[-3500:]
    sig = hashlib.md5(tail[-500:].encode("utf-8", errors="ignore")).hexdigest()
    plugin = extract_plugin_name(tail)

    matched_summary, matched_advice = "", ""
    for pattern, summary, advice in KNOWN_CS16_ERRORS:
        if re.search(pattern, tail, re.IGNORECASE):
            matched_summary, matched_advice = summary, advice
            break

    ai_text, ai_err = (await _ask_ai_crash_analysis(clean)) if use_ai else (None, None)
    if ai_text:
        return {"plugin_name": plugin, "summary": matched_summary or "Выполнен ИИ-анализ.", "advice": ai_text, "used_ai": True, "ai_error": None, "signature": sig}

    note = f"\n\n⚠️ Примечание ИИ: {ai_err}" if (use_ai and ai_err and show_ai_error) else ""
    if matched_summary:
        return {"plugin_name": plugin, "summary": matched_summary, "advice": matched_advice + note, "used_ai": False, "ai_error": ai_err, "signature": sig}
    return {
        "plugin_name": plugin,
        "summary": "Нестандартная ошибка (нет в базовом справочнике).",
        "advice": f"Последний упомянутый плагин: {plugin or 'не определён'}. Включи debug в plugins.ini для точной строки.{note}",
        "used_ai": False,
        "ai_error": ai_err,
        "signature": sig,
    }


# --- Оптимизатор FastDL ---

_fastdl_semaphore = asyncio.Semaphore(config.FASTDL_CONCURRENCY)


def _convert_wav_to_cs16(raw_bytes: bytes) -> Tuple[bytes, str]:
    if audioop is None:
        return raw_bytes, "WAV оставлен без перекодировки (audioop недоступен)."
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            ch, sw, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if ch == 1 and sw == 2 and rate <= 22050:
            return raw_bytes, f"WAV уже оптимален ({rate} Hz, 16-bit, mono)."
        data = audioop.lin2lin(frames, sw, 2) if sw != 2 else frames
        if ch == 2:
            data = audioop.tomono(data, 2, 0.5, 0.5)
        elif ch > 2:
            return raw_bytes, f"WAV имеет {ch} каналов — пропущен."
        if rate != 22050:
            data, _ = audioop.ratecv(data, 2, 1, rate, 22050, None)
        out = io.BytesIO()
        with wave.open(out, "wb") as ow:
            ow.setnchannels(1)
            ow.setsampwidth(2)
            ow.setframerate(22050)
            ow.writeframes(data)
        return out.getvalue(), f"WAV перекодирован: {rate}Hz/{ch}ch → 22050Hz/16-bit/mono."
    except Exception as e:
        return raw_bytes, f"WAV сжат как есть ({e})."


def _inspect_mdl_cs16(raw_bytes: bytes) -> str:
    kb = len(raw_bytes) / 1024
    if len(raw_bytes) < 76:
        return "Файл слишком мал для модели GoldSrc."
    magic, version = struct.unpack("<4si", raw_bytes[:8])
    if magic != b"IDST" or version != 10:
        return f"Нестандартный заголовок модели ({magic!r}, v{version})."
    if kb > 3500:
        return f"⚠️ Тяжёлая модель ({kb / 1024:.2f} МБ) — будет просаживать FPS!"
    if kb > 1500:
        return f"⚡ Средняя нагрузка ({kb / 1024:.2f} МБ)."
    return f"✅ Лёгкая модель ({kb:.0f} КБ)."


def _sync_fastdl_single(filename: str, data: bytes) -> Dict[str, Any]:
    ext = os.path.splitext(filename)[1].lower()
    notes, processed = [], data
    if ext == ".wav":
        processed, note = _convert_wav_to_cs16(data)
        notes.append(note)
    elif ext == ".mdl":
        notes.append(_inspect_mdl_cs16(data))
    comp = bz2.compress(processed, compresslevel=9)
    ratio = (1 - len(comp) / max(1, len(data))) * 100
    notes.append(f"Сжато в .bz2: {len(data) / 1024:.1f} КБ → {len(comp) / 1024:.1f} КБ (−{ratio:.1f}%).")
    return {"out_filename": f"{filename}.bz2", "out_bytes": comp, "report": "\n".join(notes)}


def _sync_fastdl_zip(zip_bytes: bytes, max_files: int = 80) -> Dict[str, Any]:
    allowed = {".mdl", ".wav", ".mp3", ".spr", ".bsp", ".wad", ".tga", ".txt"}
    res_entries, warns = [], []
    map_name, count, before, after = "server_resources", 0, 0, 0
    out_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin, zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_STORED) as zout:
        for m in [x for x in zin.infolist() if not x.is_dir()][:max_files]:
            rel = m.filename.replace("\\", "/").lstrip("/")
            ext = os.path.splitext(rel)[1].lower()
            if ext not in allowed:
                continue
            raw = zin.read(m.filename)
            before += len(raw)
            if ext == ".bsp":
                map_name = os.path.splitext(os.path.basename(rel))[0]
            else:
                res_entries.append(rel)
            if ext == ".wav":
                raw, note = _convert_wav_to_cs16(raw)
                if "перекодирован" in note:
                    warns.append(f"🔊 {rel}: {note}")
            elif ext == ".mdl":
                mn = _inspect_mdl_cs16(raw)
                if "⚠️" in mn or "Нестандартный" in mn:
                    warns.append(f"{rel}: {mn}")
            comp = bz2.compress(raw, compresslevel=9)
            after += len(comp)
            zout.writestr(f"{rel}.bz2", comp)
            count += 1
        if res_entries:
            zout.writestr(f"maps/{map_name}.res", ("\n".join(sorted(set(res_entries))) + "\n").encode("utf-8"))
    saved = (1 - after / max(1, before)) * 100
    lines = [f"Файлов: {count}", f"Размер: {before / 1048576:.2f} МБ → {after / 1048576:.2f} МБ (−{saved:.1f}%)", f"Создан: maps/{map_name}.res"]
    if warns:
        lines.append("\nЗамечания:\n" + "\n".join(warns[:10]))
    return {"out_filename": f"fastdl_{map_name}.zip", "out_bytes": out_buf.getvalue(), "report": "\n".join(lines), "count": count}


async def optimize_fastdl_file(filename: str, data: bytes) -> Dict[str, Any]:
    async with _fastdl_semaphore:
        if filename.lower().endswith(".zip"):
            return await asyncio.to_thread(_sync_fastdl_zip, data)
        return await asyncio.to_thread(_sync_fastdl_single, filename, data)


# ==============================================================================
# 5. СЕРВИС МОНИТОРИНГА И ФОНОВЫЕ ПЛАНИРОВЩИКИ
# ==============================================================================

def _promo_kb(server_id: int, btn_text: str = "🚀 Продлить / Продвинуть") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=btn_text, callback_data=f"mon_promo:{server_id}")],
        [InlineKeyboardButton(text="🌐 Открыть карточку", callback_data=f"mon_srv:{server_id}")],
    ])


async def dispatch_monitoring_events(bot: Bot, events: List[Dict[str, Any]]) -> None:
    for ev in events:
        etype, sid, oid = ev.get("event"), ev.get("server_id"), ev.get("owner_id")
        name = html.escape(str(ev.get("name") or "Сервер"))
        if etype == "boost_rotated" and oid and sid:
            await safe_send_message(bot, int(oid), f"🔄 <b>Буст-круг «{name}»</b>\nСервер перешёл в резерв очереди (осталось кругов: <b>{ev.get('rounds_left', 0)}</b>) и вернётся на #1 при ротации.", _promo_kb(int(sid), "🚀 Добавить круги"))
        elif etype == "boost_evicted" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>Буст «{name}» завершён</b>\nКруги закончились, сервер вышел из очереди буста.", _promo_kb(int(sid), "🚀 Вернуть в буст"))
        elif etype == "boost_returned" and oid and sid:
            await safe_send_message(bot, int(oid), f"🚀 <b>«{name}» снова на #1 в бусте!</b>\nОсталось кругов: <b>{ev.get('rounds_left', 0)}</b>.", _promo_kb(int(sid), "🚀 Докупить круги"))
        elif etype == "boost_round_tick" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏳ <b>Списание круга буста — «{name}»</b>\nПрошло {config.MON_BOOST_ROUND_MAX_DAYS} дн., списан 1 круг. Осталось: <b>{ev.get('rounds_left', 0)}</b>.", _promo_kb(int(sid)))
        elif etype == "top_expired" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>Место в ТОПе (#{ev.get('slot')}) для «{name}» истекло.</b>", _promo_kb(int(sid), "🥇 Вернуть в ТОП"))
        elif etype == "top_remind" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏰ <b>Меньше 24 часов до конца ТОП #{ev.get('slot')} — «{name}»</b>\nИстекает: <b>{format_utc_dt(ev.get('until'))}</b>.", _promo_kb(int(sid), "🥇 Продлить ТОП"))
        elif etype == "vip_expired" and oid and sid:
            await safe_send_message(bot, int(oid), f"🏁 <b>VIP-выделение для «{name}» закончилось.</b>", _promo_kb(int(sid), "💎 Продлить VIP"))
        elif etype == "vip_remind" and oid and sid:
            await safe_send_message(bot, int(oid), f"⏰ <b>Меньше 24 часов до конца VIP — «{name}»</b>\nИстекает: <b>{format_utc_dt(ev.get('until'))}</b>.", _promo_kb(int(sid), "💎 Продлить VIP"))
        elif etype == "top_slot_free" and ev.get("user_id"):
            await safe_send_message(
                bot, int(ev["user_id"]), "🥇 <b>Освободилось место в ТОПе мониторинга!</b>",
                InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🥇 Слоты ТОП", callback_data="mon_topinfo")]]),
            )


async def fulfill_monitoring_order(bot: Bot, mon_db: MonitoringDB, order_id: int) -> Dict[str, Any]:
    order = await mon_db.get_order(order_id)
    if not order:
        return {"ok": False, "error": f"Заказ #{order_id} не найден."}
    if not await mon_db.claim_order_for_apply(order_id):
        return {"ok": False, "already": True, "error": f"Заказ #{order_id} уже обработан ({order['status']})."}
    pack = config.MON_PACKAGES.get(order["pack_code"])
    if not pack:
        await mon_db.update_order_status(order_id, "error", "Неизвестный пакет")
        return {"ok": False, "error": "Неизвестный пакет."}

    sid, buyer_id, otype = int(order["server_id"]), int(order["buyer_id"]), order["order_type"]
    srv = await mon_db.get_public_server(sid)
    sname = html.escape(srv["name"]) if srv else f"ID {sid}"

    if otype == "boost":
        res = await mon_db.apply_boost_purchase(sid, int(pack["value"]), config.MON_BOOST_MAX_SLOTS)
        if res.get("ok"):
            note = f"Буст #1, всего кругов: {res['rounds']}"
            await mon_db.update_order_status(order_id, "completed", note)
            await dispatch_monitoring_events(bot, res.get("events", []))
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 Сервер: <b>{sname}</b>\n🚀 Позиция: <b>#1</b> | Кругов: <b>{res['rounds']}</b>"
            await safe_send_message(bot, buyer_id, msg, _promo_kb(sid, "🚀 Продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    elif otype == "top":
        res = await mon_db.apply_top_purchase(sid, int(pack["value"]), config.MON_TOP_MAX_SLOTS)
        if res.get("ok"):
            until_str = format_utc_dt(res["until"])
            note = f"ТОП #{res['slot']} до {until_str}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 Сервер: <b>{sname}</b>\n🥇 Место: <b>#{res['slot']}</b> до <b>{until_str}</b>"
            await safe_send_message(bot, buyer_id, msg, _promo_kb(sid, "🥇 Продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    elif otype == "vip":
        res = await mon_db.apply_vip_purchase(sid, int(pack["value"]))
        if res.get("ok"):
            until_str = format_utc_dt(res["until"])
            note = f"VIP до {until_str}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n🖥 Сервер: <b>{sname}</b>\n💎 VIP до <b>{until_str}</b>"
            await safe_send_message(bot, buyer_id, msg, _promo_kb(sid, "💎 Продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await safe_send_message(bot, int(srv["owner_id"]), f"🎁 Для твоего сервера оплачено продвижение:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    else:
        res = {"ok": False, "error": f"Неизвестный тип: {otype}"}

    err = res.get("error", "Не удалось применить услугу.")
    await mon_db.update_order_status(order_id, "manual_review", err)
    await safe_send_message(bot, buyer_id, f"⚠️ <b>Заказ #{order_id} оплачен, но требует проверки админа.</b>\nПричина: {html.escape(err)}")
    for aid in config.ADMIN_IDS:
        await safe_send_message(bot, aid, f"⚠️ <b>Заказ #{order_id} требует проверки</b>\nСервер: <b>{sname}</b> | Пакет: {html.escape(pack['title'])}\nПокупатель: <code>{buyer_id}</code>\nПричина: {html.escape(err)}")
    return {"ok": False, "error": err}


class MonitorScheduler:
    """Фоновый опрос серверов A2S, алерты падения/обвала, трекер раскруток и напоминания VIP."""

    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self._task: Optional[asyncio.Task] = None
        self._sem = asyncio.Semaphore(config.A2S_CONCURRENCY)
        self._ticks = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            logger.info("MonitorScheduler запущен (интервал %s сек).", config.MONITOR_INTERVAL_SEC)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("MonitorScheduler остановлен.")

    async def _check_one(self, srv: Dict[str, Any]) -> None:
        async with self._sem:
            res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
        sid, oid = int(srv["id"]), int(srv["owner_id"])
        name = html.escape(srv["name"])
        was_online = bool(srv.get("is_online"))
        prev_players = int(srv.get("last_players") or 0)

        if res["online"]:
            cur_p = int(res["human_players"])
            await self.db.update_server_field(
                sid, is_online=1, last_players=cur_p, last_max_players=res["max_players"], last_map=res["map"], down_notified=0
            )
            await self.db.log_online(sid, cur_p, res["max_players"], res["map"])
            if not was_online and srv.get("down_notified"):
                await safe_send_message(self.bot, oid, f"🟢 <b>Сервер «{name}» снова онлайн!</b>\nКарта: <code>{html.escape(res['map'])}</code> | Игроки: <b>{cur_p}/{res['max_players']}</b>")
            elif prev_players >= config.ONLINE_DROP_MIN_PLAYERS and (prev_players - cur_p) / prev_players >= config.ONLINE_DROP_THRESHOLD:
                if await self.db.is_pro(oid):
                    await safe_send_message(self.bot, oid, f"📉 <b>Резкий обвал онлайна на «{name}»!</b>\nБыло: <b>{prev_players}</b> → Стало: <b>{cur_p}</b> (карта: <code>{html.escape(res['map'])}</code>)")
        else:
            await self.db.update_server_field(sid, is_online=0)
            if was_online and not srv.get("down_notified"):
                await self.db.update_server_field(sid, down_notified=1)
                await safe_send_message(self.bot, oid, f"🔴 <b>Сервер «{name}» (<code>{srv['ip']}:{srv['port']}</code>) не отвечает!</b>\nПроверь статус на хостинге или логи крашей.")

    async def _check_boosts_and_vips(self) -> None:
        now = _now_utc()
        for b in await self.db.get_active_boosts():
            srv = await self.db.get_server(int(b["server_id"]))
            if not srv:
                await self.db.update_boost(int(b["id"]), is_active=0)
                continue
            cur_p = int(srv.get("last_players") or 0)
            peak = max(int(b["peak_players"]), cur_p)
            if peak > int(b["peak_players"]):
                await self.db.update_boost(int(b["id"]), peak_players=peak)
            ends_dt = _parse_iso(b["ends_at"])
            if not ends_dt:
                continue
            if now >= ends_dt:
                await self.db.update_boost(int(b["id"]), is_active=0, peak_players=peak)
                gain = max(0, peak - int(b["players_before"]))
                cpa = f"{float(b['cost_rub']) / gain:.1f} ₽/игрок" if gain > 0 else "прироста не зафиксировано"
                await safe_send_message(
                    self.bot, int(b["owner_id"]),
                    f"🏁 <b>Итог раскрутки «{html.escape(b['service_name'])}»</b> ({html.escape(srv['name'])})\n"
                    f"Стоимость: <b>{b['cost_rub']:.0f} ₽</b>\nДо: {b['players_before']} → Пик: <b>{peak}</b> (+{gain}, {cpa})",
                )
            elif not int(b["reminded"]) and (ends_dt - now) <= timedelta(hours=6):
                await self.db.update_boost(int(b["id"]), reminded=1)
                await safe_send_message(
                    self.bot, int(b["owner_id"]),
                    f"⏰ Через 6 часов заканчивается раскрутка <b>{html.escape(b['service_name'])}</b> на сервере <b>{html.escape(srv['name'])}</b>.",
                )

        for sale in await self.db.get_expiring_vip_sales():
            await self.db.mark_vip_sale_reminded(int(sale["id"]))
            await safe_send_message(
                self.bot, int(sale["buyer_tg_id"]),
                f"⏰ <b>Напоминание о VIP на сервере «{html.escape(sale['server_name'])}»</b>\n"
                f"Твоя привилегия (<code>{html.escape(sale['player_auth'])}</code>) истекает через 48 часов.",
            )

    async def _loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                servers = await self.db.get_all_servers()
                if servers:
                    await asyncio.gather(*(self._check_one(s) for s in servers), return_exceptions=True)
                await self._check_boosts_and_vips()
                self._ticks += 1
                if self._ticks % 30 == 0:
                    await self.db.prune_old_history(7)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("Ошибка в MonitorScheduler: %s", e)
            await asyncio.sleep(config.MONITOR_INTERVAL_SEC)


class MonitoringHousekeeper:
    """Фоновая ротация кругов буста, истечение ТОП/VIP и уведомления мониторинга."""

    def __init__(self, bot: Bot, mon_db: MonitoringDB, interval_sec: int = 300):
        self.bot = bot
        self.mon_db = mon_db
        self.interval_sec = max(60, int(interval_sec))
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            logger.info("MonitoringHousekeeper запущен (интервал %s сек).", self.interval_sec)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("MonitoringHousekeeper остановлен.")

    async def _loop(self) -> None:
        await asyncio.sleep(15)
        while True:
            try:
                events = await self.mon_db.run_housekeeping(
                    top_max_slots=config.MON_TOP_MAX_SLOTS,
                    boost_max_slots=config.MON_BOOST_MAX_SLOTS,
                    round_max_days=config.MON_BOOST_ROUND_MAX_DAYS,
                    rotate_cooldown_min=config.MON_BOOST_ROTATE_COOLDOWN_MIN,
                    fresh_protect_min=config.MON_BOOST_FRESH_PROTECT_MIN,
                )
                if events:
                    await dispatch_monitoring_events(self.bot, events)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("Ошибка в MonitoringHousekeeper: %s", e)
            await asyncio.sleep(self.interval_sec)