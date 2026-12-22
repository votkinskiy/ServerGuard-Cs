import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import aiosqlite


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self) -> aiosqlite.Connection:
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON;")
        await db.execute("PRAGMA busy_timeout = 5000;")
        return db

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA journal_mode = WAL;")
            await db.execute("PRAGMA synchronous = NORMAL;")
            await db.execute("PRAGMA foreign_keys = ON;")

            # Пользователи (владельцы серверов)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    pro_until TEXT,
                    is_banned INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)

            # Игровые серверы (с game_type под будущий CS2 и bridge_token под .sma плагин)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    game_type TEXT NOT NULL DEFAULT 'cs16',
                    ip TEXT NOT NULL,
                    port INTEGER NOT NULL DEFAULT 27015,
                    bridge_token TEXT DEFAULT '',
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
                    is_online INTEGER DEFAULT 1,
                    last_players INTEGER DEFAULT 0,
                    last_max_players INTEGER DEFAULT 32,
                    last_map TEXT DEFAULT '',
                    last_log_signature TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (owner_id) REFERENCES users(user_id) ON DELETE CASCADE
                )
            """)

            # Безопасная миграция на случай, если база уже создавалась первой версией файла
            try:
                await db.execute("ALTER TABLE servers ADD COLUMN bridge_token TEXT DEFAULT ''")
            except Exception:
                pass

            # Учёт лимитов Free-тарифа (fastdl, log_check)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action_type TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

            # История онлайна для аналитики раскруток и отчётов
            await db.execute("""
                CREATE TABLE IF NOT EXISTS online_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    players INTEGER NOT NULL,
                    max_players INTEGER NOT NULL,
                    map_name TEXT DEFAULT '',
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                )
            """)

            # Учёт раскруток / бустов / VIP в мониторингах
            await db.execute("""
                CREATE TABLE IF NOT EXISTS boosts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    service_name TEXT NOT NULL,
                    cost_rub REAL NOT NULL DEFAULT 0,
                    players_before INTEGER NOT NULL DEFAULT 0,
                    peak_players INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    notified_expiring INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                )
            """)

            # Товары автодоната (VIP, Админки)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS vip_products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    flags TEXT NOT NULL,
                    days INTEGER NOT NULL DEFAULT 30,
                    price_rub INTEGER NOT NULL DEFAULT 150,
                    price_stars INTEGER NOT NULL DEFAULT 100,
                    delivery_method TEXT NOT NULL DEFAULT 'ftp',
                    is_active INTEGER DEFAULT 1,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                )
            """)

            # Проданные привилегии и таймер авто-напоминания за 48 часов
            await db.execute("""
                CREATE TABLE IF NOT EXISTS vip_sales (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    server_id INTEGER NOT NULL,
                    buyer_tg_id INTEGER NOT NULL,
                    player_auth TEXT NOT NULL,
                    player_pass TEXT DEFAULT '',
                    flags TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    reminded_48h INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                )
            """)

            # Журнал крашей и ошибок плагинов
            await db.execute("""
                CREATE TABLE IF NOT EXISTS crash_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER NOT NULL,
                    plugin_name TEXT DEFAULT '',
                    error_summary TEXT NOT NULL,
                    raw_log TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                )
            """)

            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_online_server_time ON online_history(server_id, recorded_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_servers_owner ON servers(owner_id)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_user_action ON usage_logs(user_id, action_type, created_at)"
            )
            await db.commit()

    # ==================== USERS & LIMITS ====================

    async def upsert_user(self, user_id: int, username: Optional[str], full_name: str) -> None:
        db = await self._connect()
        try:
            await db.execute("""
                INSERT INTO users (user_id, username, full_name, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name
            """, (user_id, username, full_name, utc_now_iso()))
            await db.commit()
        finally:
            await db.close()

    async def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None
        finally:
            await db.close()

    async def is_pro(self, user_id: int) -> bool:
        user = await self.get_user(user_id)
        if not user or not user.get("pro_until"):
            return False
        try:
            return datetime.fromisoformat(user["pro_until"]) > utc_now()
        except ValueError:
            return False

    async def grant_pro(self, user_id: int, days: int) -> str:
        user = await self.get_user(user_id)
        now = utc_now()
        base_time = now
        if user and user.get("pro_until"):
            try:
                current_until = datetime.fromisoformat(user["pro_until"])
                if current_until > now:
                    base_time = current_until
            except ValueError:
                pass
        new_until = (base_time + timedelta(days=days)).isoformat()
        db = await self._connect()
        try:
            await db.execute("UPDATE users SET pro_until = ? WHERE user_id = ?", (new_until, user_id))
            await db.commit()
            return new_until
        finally:
            await db.close()

    async def log_usage(self, user_id: int, action_type: str) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "INSERT INTO usage_logs (user_id, action_type, created_at) VALUES (?, ?, ?)",
                (user_id, action_type, utc_now_iso()),
            )
            await db.commit()
        finally:
            await db.close()

    async def count_usage_since(self, user_id: int, action_type: str, hours: int) -> int:
        since = (utc_now() - timedelta(hours=hours)).isoformat()
        db = await self._connect()
        try:
            async with db.execute(
                """
                SELECT COUNT(*) AS c FROM usage_logs
                WHERE user_id = ? AND action_type = ? AND created_at >= ?
                """,
                (user_id, action_type, since),
            ) as cur:
                row = await cur.fetchone()
                return row["c"] if row else 0
        finally:
            await db.close()

    async def get_all_user_ids(self) -> List[int]:
        db = await self._connect()
        try:
            async with db.execute("SELECT user_id FROM users WHERE is_banned = 0") as cur:
                return [r["user_id"] for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_bot_stats(self) -> Dict[str, int]:
        db = await self._connect()
        try:
            stats = {}
            queries = [
                ("users", "SELECT COUNT(*) AS c FROM users", ()),
                ("pro_users", "SELECT COUNT(*) AS c FROM users WHERE pro_until > ?", (utc_now_iso(),)),
                ("servers", "SELECT COUNT(*) AS c FROM servers", ()),
                ("active_boosts", "SELECT COUNT(*) AS c FROM boosts WHERE is_active = 1", ()),
                ("vip_sales", "SELECT COUNT(*) AS c FROM vip_sales", ()),
                ("crashes", "SELECT COUNT(*) AS c FROM crash_events", ()),
            ]
            for key, query, params in queries:
                async with db.execute(query, params) as cur:
                    row = await cur.fetchone()
                    stats[key] = row["c"] if row else 0
            return stats
        finally:
            await db.close()

    # ==================== SERVERS ====================

    async def add_server(
        self,
        owner_id: int,
        name: str,
        ip: str,
        port: int,
        rcon_password: str = "",
        game_type: str = "cs16",
    ) -> int:
        token = secrets.token_hex(12)
        db = await self._connect()
        try:
            cur = await db.execute("""
                INSERT INTO servers (
                    owner_id, name, game_type, ip, port, bridge_token, rcon_password, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (owner_id, name, game_type, ip, port, token, rcon_password, utc_now_iso()))
            await db.commit()
            return cur.lastrowid
        finally:
            await db.close()

    async def get_user_servers(self, owner_id: int) -> List[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute(
                "SELECT * FROM servers WHERE owner_id = ? ORDER BY id ASC", (owner_id,)
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_all_servers_with_pro(self) -> List[Dict[str, Any]]:
        """Возвращает все серверы вместе с флагом PRO владельца для планировщика."""
        now_iso = utc_now_iso()
        db = await self._connect()
        try:
            async with db.execute("""
                SELECT s.*,
                       CASE WHEN u.pro_until IS NOT NULL AND u.pro_until > ? THEN 1 ELSE 0 END AS owner_is_pro
                FROM servers s
                JOIN users u ON u.user_id = s.owner_id
                WHERE u.is_banned = 0
            """, (now_iso,)) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_server(self, server_id: int) -> Optional[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute("SELECT * FROM servers WHERE id = ?", (server_id,)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None
        finally:
            await db.close()

    async def get_server_by_bridge_token(self, token: str) -> Optional[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute("SELECT * FROM servers WHERE bridge_token = ?", (token,)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None
        finally:
            await db.close()

    async def update_server_field(self, server_id: int, **kwargs: Any) -> None:
        allowed = {
            "name", "ip", "port", "bridge_token", "rcon_password",
            "ftp_host", "ftp_port", "ftp_user", "ftp_pass", "ftp_root",
            "mysql_host", "mysql_port", "mysql_user", "mysql_pass", "mysql_db",
            "admin_chat_id", "is_online", "last_players", "last_max_players",
            "last_map", "last_log_signature"
        }
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
        values = list(fields.values()) + [server_id]
        db = await self._connect()
        try:
            await db.execute(f"UPDATE servers SET {set_clause} WHERE id = ?", values)
            await db.commit()
        finally:
            await db.close()

    async def clear_server_secrets(self, server_id: int, owner_id: int) -> None:
        """Кнопка паники: мгновенно стирает RCON, FTP и MySQL пароли сервера."""
        db = await self._connect()
        try:
            await db.execute("""
                UPDATE servers
                SET rcon_password = '',
                    ftp_host = '', ftp_user = '', ftp_pass = '',
                    mysql_host = '', mysql_user = '', mysql_pass = '', mysql_db = ''
                WHERE id = ? AND owner_id = ?
            """, (server_id, owner_id))
            await db.commit()
        finally:
            await db.close()

    async def delete_server(self, server_id: int, owner_id: int) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "DELETE FROM servers WHERE id = ? AND owner_id = ?", (server_id, owner_id)
            )
            await db.commit()
        finally:
            await db.close()

    # ==================== ONLINE HISTORY & CRASHES ====================

    async def log_online_batch(self, records: List[Tuple[int, int, int, str, str]]) -> None:
        """Пакетная запись истории онлайна одним коммитом (защита от database is locked)."""
        if not records:
            return
        db = await self._connect()
        try:
            await db.executemany("""
                INSERT INTO online_history (server_id, players, max_players, map_name, recorded_at)
                VALUES (?, ?, ?, ?, ?)
            """, records)
            await db.commit()
        finally:
            await db.close()

    async def get_online_stats_24h(self, server_id: int) -> Dict[str, Any]:
        since = (utc_now() - timedelta(hours=24)).isoformat()
        db = await self._connect()
        try:
            async with db.execute("""
                SELECT
                    COUNT(*) AS samples,
                    COALESCE(AVG(players), 0) AS avg_players,
                    COALESCE(MAX(players), 0) AS peak_players,
                    COALESCE(MIN(players), 0) AS min_players
                FROM online_history
                WHERE server_id = ? AND recorded_at >= ?
            """, (server_id, since)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else {"samples": 0, "avg_players": 0, "peak_players": 0, "min_players": 0}
        finally:
            await db.close()

    async def get_online_avg_between(self, server_id: int, start_iso: str, end_iso: str) -> float:
        db = await self._connect()
        try:
            async with db.execute("""
                SELECT COALESCE(AVG(players), 0) AS avg_players
                FROM online_history
                WHERE server_id = ? AND recorded_at >= ? AND recorded_at <= ?
            """, (server_id, start_iso, end_iso)) as cur:
                row = await cur.fetchone()
                return float(row["avg_players"]) if row else 0.0
        finally:
            await db.close()

    async def cleanup_old_history(self, keep_days: int = 14) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).isoformat()
        db = await self._connect()
        try:
            await db.execute("DELETE FROM online_history WHERE recorded_at < ?", (cutoff,))
            await db.execute("DELETE FROM usage_logs WHERE created_at < ?", (cutoff,))
            await db.commit()
        finally:
            await db.close()

    async def add_crash_event(
        self, server_id: int, plugin_name: str, error_summary: str, raw_log: str
    ) -> int:
        db = await self._connect()
        try:
            cur = await db.execute("""
                INSERT INTO crash_events (server_id, plugin_name, error_summary, raw_log, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (server_id, plugin_name, error_summary, raw_log[:3000], utc_now_iso()))
            await db.commit()
            return cur.lastrowid
        finally:
            await db.close()

    async def get_server_crashes(self, server_id: int, limit: int = 5) -> List[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute(
                "SELECT * FROM crash_events WHERE server_id = ? ORDER BY id DESC LIMIT ?",
                (server_id, limit),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    # ==================== BOOSTS ====================

    async def add_boost(
        self,
        server_id: int,
        owner_id: int,
        service_name: str,
        cost_rub: float,
        duration_hours: int,
        players_before: int,
    ) -> int:
        now = utc_now()
        expires = now + timedelta(hours=duration_hours)
        db = await self._connect()
        try:
            cur = await db.execute("""
                INSERT INTO boosts (
                    server_id, owner_id, service_name, cost_rub,
                    players_before, peak_players, started_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                server_id, owner_id, service_name, cost_rub,
                players_before, players_before, now.isoformat(), expires.isoformat()
            ))
            await db.commit()
            return cur.lastrowid
        finally:
            await db.close()

    async def get_server_boosts(self, server_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute(
                "SELECT * FROM boosts WHERE server_id = ? ORDER BY id DESC LIMIT ?",
                (server_id, limit)
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_active_boosts(self) -> List[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute("""
                SELECT b.*, s.name AS server_name, s.last_players AS current_players
                FROM boosts b
                JOIN servers s ON s.id = b.server_id
                WHERE b.is_active = 1
            """) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def update_boost(self, boost_id: int, **kwargs: Any) -> None:
        allowed = {"peak_players", "notified_expiring", "is_active"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
        values = list(fields.values()) + [boost_id]
        db = await self._connect()
        try:
            await db.execute(f"UPDATE boosts SET {set_clause} WHERE id = ?", values)
            await db.commit()
        finally:
            await db.close()

    # ==================== VIP AUTODONATE ====================

    async def add_vip_product(
        self,
        server_id: int,
        title: str,
        flags: str,
        days: int,
        price_rub: int,
        price_stars: int,
        delivery_method: str = "ftp",
    ) -> int:
        db = await self._connect()
        try:
            cur = await db.execute("""
                INSERT INTO vip_products (
                    server_id, title, flags, days, price_rub, price_stars, delivery_method
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (server_id, title, flags, days, price_rub, price_stars, delivery_method))
            await db.commit()
            return cur.lastrowid
        finally:
            await db.close()

    async def get_server_products(self, server_id: int) -> List[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute(
                "SELECT * FROM vip_products WHERE server_id = ? AND is_active = 1 ORDER BY id ASC",
                (server_id,)
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_vip_product(self, product_id: int) -> Optional[Dict[str, Any]]:
        db = await self._connect()
        try:
            async with db.execute("SELECT * FROM vip_products WHERE id = ?", (product_id,)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None
        finally:
            await db.close()

    async def delete_vip_product(self, product_id: int, server_id: int) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE vip_products SET is_active = 0 WHERE id = ? AND server_id = ?",
                (product_id, server_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def add_vip_sale(
        self,
        product_id: int,
        server_id: int,
        buyer_tg_id: int,
        player_auth: str,
        player_pass: str,
        flags: str,
        days: int,
    ) -> int:
        now = utc_now()
        expires = now + timedelta(days=days)
        db = await self._connect()
        try:
            cur = await db.execute("""
                INSERT INTO vip_sales (
                    product_id, server_id, buyer_tg_id, player_auth,
                    player_pass, flags, started_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                product_id, server_id, buyer_tg_id, player_auth,
                player_pass, flags, now.isoformat(), expires.isoformat()
            ))
            await db.commit()
            return cur.lastrowid
        finally:
            await db.close()

    async def get_expiring_vips(self, within_hours: int = 48) -> List[Dict[str, Any]]:
        limit_time = (utc_now() + timedelta(hours=within_hours)).isoformat()
        now_time = utc_now_iso()
        db = await self._connect()
        try:
            async with db.execute("""
                SELECT v.*, s.name AS server_name, p.title AS product_title
                FROM vip_sales v
                JOIN servers s ON s.id = v.server_id
                LEFT JOIN vip_products p ON p.id = v.product_id
                WHERE v.is_active = 1
                  AND v.reminded_48h = 0
                  AND v.expires_at <= ?
                  AND v.expires_at > ?
            """, (limit_time, now_time)) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    async def mark_vip_reminded(self, sale_id: int) -> None:
        db = await self._connect()
        try:
            await db.execute("UPDATE vip_sales SET reminded_48h = 1 WHERE id = ?", (sale_id,))
            await db.commit()
        finally:
            await db.close()