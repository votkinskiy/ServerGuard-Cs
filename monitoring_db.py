import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

from config import config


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


class MonitoringDB:
    """Хранилище публичного мониторинга (отдельные таблицы в той же SQLite БД)."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self, immediate: bool = False) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(
            self.db_path,
            timeout=15.0,
            isolation_level=None if immediate else "",
        )
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def init(self) -> None:
        conn = await self._connect()
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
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

    # ==========================================================================
    # ВСПОМОГАТЕЛЬНЫЕ ОПЕРАЦИИ ВНУТРИ ТРАНЗАКЦИЙ
    # ==========================================================================

    async def _ensure_listing_tx(self, conn: aiosqlite.Connection, server_id: int, default_public: int = 0) -> None:
        cur = await conn.execute(
            "SELECT server_id FROM monitoring_listings WHERE server_id = ?",
            (server_id,),
        )
        if not await cur.fetchone():
            await conn.execute(
                """
                INSERT INTO monitoring_listings (server_id, is_public, updated_at)
                VALUES (?, ?, ?)
                """,
                (server_id, default_public, _now_iso()),
            )

    async def _log_history_tx(
        self, conn: aiosqlite.Connection, server_id: int, event_type: str, note: str
    ) -> None:
        await conn.execute(
            """
            INSERT INTO boost_history (server_id, event_type, note, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (server_id, event_type, note[:250], _now_iso()),
        )

    async def _next_wait_seq_tx(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("SELECT COALESCE(MAX(boost_wait_seq), 0) AS m FROM monitoring_listings")
        row = await cur.fetchone()
        return int(row["m"]) + 1

    async def _reindex_boost_tx(self, conn: aiosqlite.Connection) -> List[int]:
        cur = await conn.execute(
            """
            SELECT server_id FROM monitoring_listings
            WHERE boost_pos IS NOT NULL AND boost_rounds > 0 AND is_banned = 0
            ORDER BY boost_pos ASC, server_id ASC
            """
        )
        rows = await cur.fetchall()
        sids = [int(r["server_id"]) for r in rows]
        for idx, sid in enumerate(sids, start=1):
            await conn.execute(
                "UPDATE monitoring_listings SET boost_pos = ? WHERE server_id = ?",
                (idx, sid),
            )
        return sids

    async def _get_server_meta_tx(self, conn: aiosqlite.Connection, server_id: int) -> Dict[str, Any]:
        cur = await conn.execute(
            "SELECT id, owner_id, name, ip, port FROM servers WHERE id = ?",
            (server_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else {}

    # ==========================================================================
    # ПУБЛИКАЦИЯ И НАСТРОЙКИ КАРТОЧКИ СЕРВЕРА
    # ==========================================================================

    async def get_listing(self, server_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute(
                "SELECT * FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def set_listing_public(self, server_id: int, is_public: bool) -> Tuple[bool, str]:
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            srv = await self._get_server_meta_tx(conn, server_id)
            if not srv:
                await conn.execute("ROLLBACK")
                return False, "Сервер не найден."
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            cur = await conn.execute(
                "SELECT is_banned FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            row = await cur.fetchone()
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

    # ==========================================================================
    # КАТАЛОГ, ПОИСК, ФИЛЬТРЫ, КАРТОЧКА СЕРВЕРА
    # ==========================================================================

    async def get_catalog_page(
        self,
        tab: str = "all",
        mod_filter: str = "",
        search_query: str = "",
        page: int = 1,
        page_size: int = 6,
    ) -> Dict[str, Any]:
        now = _now_iso()
        conditions = ["m.is_public = 1", "m.is_banned = 0"]
        params: List[Any] = []

        if tab == "top":
            conditions.append("m.top_slot IS NOT NULL AND m.top_until > ?")
            params.append(now)
        elif tab == "boost":
            conditions.append("m.boost_pos IS NOT NULL AND m.boost_rounds > 0")
        elif tab == "vip":
            conditions.append("m.vip_until IS NOT NULL AND m.vip_until > ?")
            params.append(now)

        if mod_filter:
            conditions.append("m.mod_type = ?")
            params.append(mod_filter)

        if search_query.strip():
            like_val = f"%{_like_escape(search_query.strip())}%"
            conditions.append("(s.name LIKE ? ESCAPE '\\' OR s.ip LIKE ? ESCAPE '\\' OR m.description LIKE ? ESCAPE '\\')")
            params.extend([like_val, like_val, like_val])

        where_sql = " AND ".join(conditions)

        conn = await self._connect()
        try:
            cnt_cur = await conn.execute(
                f"""
                SELECT COUNT(*) AS c
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE {where_sql}
                """,
                params,
            )
            total = int((await cnt_cur.fetchone())["c"])
            total_pages = max(1, math.ceil(total / page_size))
            safe_page = max(1, min(page, total_pages))
            offset = (safe_page - 1) * page_size

            tier_sql = """
                CASE
                    WHEN m.top_slot IS NOT NULL AND m.top_until > ? THEN 1
                    WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 2
                    WHEN m.vip_until IS NOT NULL AND m.vip_until > ? THEN 3
                    ELSE 4
                END
            """
            order_sql = f"""
                {tier_sql} ASC,
                CASE WHEN m.top_slot IS NOT NULL AND m.top_until > ? THEN m.top_slot ELSE 9999 END ASC,
                CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN m.boost_pos ELSE 9999 END ASC,
                s.is_online DESC,
                m.votes_total DESC,
                s.last_players DESC,
                s.id DESC
            """
            query_params = params + [now, now, now, now, page_size, offset]
            cur = await conn.execute(
                f"""
                SELECT
                    s.id, s.owner_id, s.name, s.ip, s.port,
                    s.is_online, s.last_players, s.last_max_players, s.last_map,
                    m.is_public, m.is_banned, m.mod_type, m.description, m.votes_total,
                    m.vip_until, m.top_slot, m.top_until,
                    m.boost_pos, m.boost_rounds, m.boost_wait_seq, m.boost_added_at,
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > ? THEN 1 ELSE 0 END AS is_top,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                    CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > ? THEN 1 ELSE 0 END AS is_vip
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [now, now] + query_params,
            )
            items = [dict(r) for r in await cur.fetchall()]
            return {
                "items": items,
                "total": total,
                "page": safe_page,
                "total_pages": total_pages,
            }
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
                    CASE WHEN m.top_slot IS NOT NULL AND m.top_until > ? THEN 1 ELSE 0 END AS is_top,
                    CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 THEN 1 ELSE 0 END AS is_boost,
                    CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > ? THEN 1 ELSE 0 END AS is_vip
                FROM servers s
                LEFT JOIN monitoring_listings m ON m.server_id = s.id
                WHERE s.id = ?
                """,
                (now, now, server_id),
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
                    WHERE boost_pos IS NULL AND boost_rounds > 0 AND is_banned = 0
                      AND boost_wait_seq <= ?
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
                    COUNT(CASE WHEN m.top_slot IS NOT NULL AND m.top_until > ? AND m.is_banned = 0 THEN 1 END) AS top_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS boost_cnt,
                    COUNT(CASE WHEN m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0 THEN 1 END) AS reserve_cnt,
                    COUNT(CASE WHEN m.vip_until IS NOT NULL AND m.vip_until > ? AND m.is_banned = 0 THEN 1 END) AS vip_cnt,
                    COUNT(CASE WHEN m.is_banned = 1 THEN 1 END) AS banned_cnt
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                """,
                (now, now),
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
            earliest_until = None
            if occupied:
                earliest_until = min(v["top_until"] for v in occupied.values())
            return {
                "occupied": occupied,
                "free_slots": free_slots,
                "earliest_until": earliest_until,
            }
        finally:
            await conn.close()

    async def subscribe_top_waitlist(self, user_id: int) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT OR REPLACE INTO top_waitlist (user_id, created_at)
                VALUES (?, ?)
                """,
                (user_id, _now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    # ==========================================================================
    # ГОЛОСОВАНИЕ (1 ГОЛОС В 24 ЧАСА С ОДНОГО TELEGRAM ID)
    # ==========================================================================

    async def cast_vote(self, server_id: int, user_id: int) -> Tuple[bool, str, int]:
        now = _now_utc()
        cutoff = (now - timedelta(hours=24)).isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                """
                SELECT m.votes_total, m.is_public, m.is_banned
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.server_id = ?
                """,
                (server_id,),
            )
            row = await cur.fetchone()
            if not row or not int(row["is_public"]) or int(row["is_banned"]):
                await conn.execute("ROLLBACK")
                return False, "Сервер недоступен для голосования.", 0

            vcur = await conn.execute(
                """
                SELECT created_at FROM server_votes
                WHERE server_id = ? AND user_id = ? AND created_at > ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (server_id, user_id, cutoff),
            )
            prev = await vcur.fetchone()
            if prev:
                prev_dt = _parse_iso(prev["created_at"]) or now
                left_sec = max(60, int((prev_dt + timedelta(hours=24) - now).total_seconds()))
                hours_l = left_sec // 3600
                mins_l = (left_sec % 3600) // 60
                await conn.execute("ROLLBACK")
                return (
                    False,
                    f"Ты уже голосовал. Следующий голос через {hours_l} ч {mins_l} мин.",
                    int(row["votes_total"]),
                )

            await conn.execute(
                "INSERT INTO server_votes (server_id, user_id, created_at) VALUES (?, ?, ?)",
                (server_id, user_id, now.isoformat()),
            )
            new_total = int(row["votes_total"]) + 1
            await conn.execute(
                "UPDATE monitoring_listings SET votes_total = ?, updated_at = ? WHERE server_id = ?",
                (new_total, now.isoformat(), server_id),
            )
            await conn.execute("COMMIT")
            return True, "Спасибо! Голос засчитан.", new_total
        except Exception as e:
            await conn.execute("ROLLBACK")
            return False, f"Ошибка голосования: {e}", 0
        finally:
            await conn.close()

    # ==========================================================================
    # ПРИМЕНЕНИЕ БУСТА (ВЫТЕСНЕНИЕ ПО КРУГУ), ТОПА И VIP
    # ==========================================================================

    async def apply_boost_purchase(
        self, server_id: int, add_rounds: int, max_slots: int
    ) -> Dict[str, Any]:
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
            cur_l = await conn.execute(
                "SELECT is_banned, boost_pos, boost_rounds FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            lrow = await cur_l.fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            prev_pos = lrow["boost_pos"]
            new_rounds = max(0, int(lrow["boost_rounds"])) + int(add_rounds)

            qcur = await conn.execute(
                """
                SELECT m.server_id, m.boost_rounds, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0
                ORDER BY m.boost_pos ASC, m.server_id ASC
                """
            )
            active = [dict(r) for r in await qcur.fetchall() if int(r["server_id"]) != server_id]
            active.insert(0, {
                "server_id": server_id,
                "boost_rounds": new_rounds,
                "owner_id": srv["owner_id"],
                "name": srv["name"],
            })

            if len(active) > max_slots:
                tail = active.pop()
                t_sid = int(tail["server_id"])
                t_rounds = max(0, int(tail["boost_rounds"]) - 1)
                if t_rounds > 0:
                    wseq = await self._next_wait_seq_tx(conn)
                    await conn.execute(
                        """
                        UPDATE monitoring_listings
                        SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ?
                        WHERE server_id = ?
                        """,
                        (t_rounds, wseq, now, t_sid),
                    )
                    await self._log_history_tx(
                        conn, t_sid, "rotate", f"Вытеснен в резерв круга, осталось кругов: {t_rounds}"
                    )
                    events.append({
                        "event": "boost_rotated",
                        "server_id": t_sid,
                        "owner_id": tail["owner_id"],
                        "name": tail["name"],
                        "rounds_left": t_rounds,
                    })
                else:
                    await conn.execute(
                        """
                        UPDATE monitoring_listings
                        SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ?
                        WHERE server_id = ?
                        """,
                        (now, t_sid),
                    )
                    await self._log_history_tx(conn, t_sid, "evict", "Круги закончились, вытеснен из буста")
                    events.append({
                        "event": "boost_evicted",
                        "server_id": t_sid,
                        "owner_id": tail["owner_id"],
                        "name": tail["name"],
                        "rounds_left": 0,
                    })

            for idx, item in enumerate(active, start=1):
                sid = int(item["server_id"])
                if sid == server_id:
                    await conn.execute(
                        """
                        UPDATE monitoring_listings
                        SET is_public = 1, boost_pos = ?, boost_rounds = ?,
                            boost_wait_seq = NULL, boost_added_at = ?, updated_at = ?
                        WHERE server_id = ?
                        """,
                        (idx, new_rounds, now, now, sid),
                    )
                else:
                    await conn.execute(
                        "UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?",
                        (idx, now, sid),
                    )

            ev_name = "bump" if prev_pos is not None else "add"
            await self._log_history_tx(conn, server_id, ev_name, f"+{add_rounds} кр., всего: {new_rounds}")
            await conn.execute("COMMIT")
            return {"ok": True, "pos": 1, "rounds": new_rounds, "events": events}
        except Exception as e:
            await conn.execute("ROLLBACK")
            return {"ok": False, "error": f"Ошибка БД: {e}"}
        finally:
            await conn.close()

    async def apply_top_purchase(
        self, server_id: int, days: int, max_slots: int, preferred_slot: Optional[int] = None
    ) -> Dict[str, Any]:
        now_dt = _now_utc()
        now = now_dt.isoformat()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            srv = await self._get_server_meta_tx(conn, server_id)
            if not srv:
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер не найден."}

            await self._ensure_listing_tx(conn, server_id, default_public=1)
            cur_l = await conn.execute(
                "SELECT is_banned, top_slot, top_until FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            lrow = await cur_l.fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            cur_slot = lrow["top_slot"]
            cur_until_dt = _parse_iso(lrow["top_until"])
            if cur_slot is not None and cur_until_dt and cur_until_dt > now_dt:
                new_until = (cur_until_dt + timedelta(days=days)).isoformat()
                await conn.execute(
                    """
                    UPDATE monitoring_listings
                    SET is_public = 1, top_until = ?, top_reminded = 0, updated_at = ?
                    WHERE server_id = ?
                    """,
                    (new_until, now, server_id),
                )
                await self._log_history_tx(conn, server_id, "top_set", f"Продление ТОП #{cur_slot} +{days} дн.")
                await conn.execute("COMMIT")
                return {"ok": True, "slot": int(cur_slot), "until": new_until, "extended": True}

            occ_cur = await conn.execute(
                """
                SELECT top_slot FROM monitoring_listings
                WHERE top_slot IS NOT NULL AND top_until > ? AND is_banned = 0
                """,
                (now,),
            )
            occupied = {int(r["top_slot"]) for r in await occ_cur.fetchall()}
            chosen = None
            if preferred_slot and 1 <= preferred_slot <= max_slots and preferred_slot not in occupied:
                chosen = preferred_slot
            else:
                for i in range(1, max_slots + 1):
                    if i not in occupied:
                        chosen = i
                        break

            if chosen is None:
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Все места в ТОПе сейчас заняты.", "full": True}

            new_until = (now_dt + timedelta(days=days)).isoformat()
            await conn.execute(
                """
                UPDATE monitoring_listings
                SET is_public = 1, top_slot = ?, top_until = ?, top_reminded = 0, updated_at = ?
                WHERE server_id = ?
                """,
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
            srv = await self._get_server_meta_tx(conn, server_id)
            if not srv:
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер не найден."}

            await self._ensure_listing_tx(conn, server_id, default_public=1)
            cur_l = await conn.execute(
                "SELECT is_banned, vip_until FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            lrow = await cur_l.fetchone()
            if int(lrow["is_banned"]):
                await conn.execute("ROLLBACK")
                return {"ok": False, "error": "Сервер заблокирован модератором."}

            cur_until_dt = _parse_iso(lrow["vip_until"])
            base_dt = cur_until_dt if (cur_until_dt and cur_until_dt > now_dt) else now_dt
            new_until = (base_dt + timedelta(days=days)).isoformat()
            await conn.execute(
                """
                UPDATE monitoring_listings
                SET is_public = 1, vip_until = ?, vip_reminded = 0, updated_at = ?
                WHERE server_id = ?
                """,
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

    # ==========================================================================
    # ЗАКАЗЫ НА ПРОДВИЖЕНИЕ (СБП / STARS / CRYPTOBOT)
    # ==========================================================================

    async def create_order(
        self,
        server_id: int,
        buyer_id: int,
        order_type: str,
        pack_code: str,
        amount_rub: int,
        amount_stars: int,
        payment_method: str,
        external_ref: str = "",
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
                (
                    server_id, buyer_id, order_type, pack_code, amount_rub, amount_stars,
                    payment_method, external_ref, now, now,
                ),
            )
            await conn.commit()
            return int(cur.lastrowid)
        finally:
            await conn.close()

    async def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        conn = await self._connect()
        try:
            cur = await conn.execute("SELECT * FROM monitoring_orders WHERE id = ?", (order_id,))
            row = await cur.fetchone()
            return dict(row) if row else None
        finally:
            await conn.close()

    async def claim_order_for_apply(self, order_id: int) -> bool:
        """Атомарно переводит заказ в 'applying', защищая от двойного начисления."""
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                """
                UPDATE monitoring_orders
                SET status = 'applying', updated_at = ?
                WHERE id = ? AND status IN ('pending', 'paid')
                """,
                (_now_iso(), order_id),
            )
            changed = cur.rowcount == 1
            await conn.execute("COMMIT")
            return changed
        except Exception:
            await conn.execute("ROLLBACK")
            return False
        finally:
            await conn.close()

    async def update_order_status(self, order_id: int, status: str, details: str = "") -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                UPDATE monitoring_orders
                SET status = ?, details = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, details[:300], _now_iso(), order_id),
            )
            await conn.commit()
        finally:
            await conn.close()

    # ==========================================================================
    # МОДЕРАЦИЯ И ЖУРНАЛ
    # ==========================================================================

    async def admin_toggle_ban(self, server_id: int) -> Tuple[bool, str]:
        now = _now_iso()
        conn = await self._connect(immediate=True)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            await self._ensure_listing_tx(conn, server_id, default_public=0)
            cur = await conn.execute(
                "SELECT is_banned FROM monitoring_listings WHERE server_id = ?",
                (server_id,),
            )
            row = await cur.fetchone()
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
                await conn.execute(
                    "UPDATE monitoring_listings SET is_banned = 0, updated_at = ? WHERE server_id = ?",
                    (now, server_id),
                )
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
                SELECT h.server_id, h.event_type, h.note, h.created_at,
                       COALESCE(s.name, 'Удалённый сервер') AS name
                FROM boost_history h
                LEFT JOIN servers s ON s.id = h.server_id
                ORDER BY h.id DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in await cur.fetchall()]
        finally:
            await conn.close()

    # ==========================================================================
    # ФОНОВОЕ ОБСЛУЖИВАНИЕ (РОТАЦИЯ КРУГА, ИСТЕЧЕНИЕ ТОП/VIP, ОЧИСТКА)
    # ==========================================================================

    async def run_housekeeping(
        self,
        top_max_slots: int,
        boost_max_slots: int,
        round_max_days: int,
        rotate_cooldown_min: int,
        fresh_protect_min: int,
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

            # 1. Очистка «сирот» (удалённых из таблицы servers)
            ocur = await conn.execute(
                """
                SELECT server_id FROM monitoring_listings
                WHERE server_id NOT IN (SELECT id FROM servers)
                """
            )
            orphans = [int(r["server_id"]) for r in await ocur.fetchall()]
            for osid in orphans:
                await conn.execute("DELETE FROM monitoring_listings WHERE server_id = ?", (osid,))
                await conn.execute("DELETE FROM server_votes WHERE server_id = ?", (osid,))
                await self._log_history_tx(conn, osid, "orphan_cleanup", "Сервер удалён, снят с мониторинга")

            # 2. Истечение ТОП-слотов
            tcur = await conn.execute(
                """
                SELECT m.server_id, m.top_slot, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.top_slot IS NOT NULL AND m.top_until IS NOT NULL AND m.top_until <= ?
                """,
                (now,),
            )
            for row in await tcur.fetchall():
                sid = int(row["server_id"])
                slot = int(row["top_slot"])
                await conn.execute(
                    """
                    UPDATE monitoring_listings
                    SET top_slot = NULL, top_until = NULL, top_reminded = 0, updated_at = ?
                    WHERE server_id = ?
                    """,
                    (now, sid),
                )
                await self._log_history_tx(conn, sid, "top_expire", f"ТОП #{slot} истёк")
                notifications.append({
                    "event": "top_expired",
                    "server_id": sid,
                    "owner_id": row["owner_id"],
                    "name": row["name"],
                    "slot": slot,
                })
                freed_top = True

            # 3. Напоминание о ТОПе за 24 ч
            trcur = await conn.execute(
                """
                SELECT m.server_id, m.top_slot, m.top_until, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.top_slot IS NOT NULL AND m.top_reminded = 0
                  AND m.top_until > ? AND m.top_until <= ?
                """,
                (now, remind_cutoff),
            )
            for row in await trcur.fetchall():
                sid = int(row["server_id"])
                await conn.execute(
                    "UPDATE monitoring_listings SET top_reminded = 1 WHERE server_id = ?",
                    (sid,),
                )
                notifications.append({
                    "event": "top_remind",
                    "server_id": sid,
                    "owner_id": row["owner_id"],
                    "name": row["name"],
                    "slot": int(row["top_slot"]),
                    "until": row["top_until"],
                })

            # 4. Истечение VIP
            vcur = await conn.execute(
                """
                SELECT m.server_id, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.vip_until IS NOT NULL AND m.vip_until <= ?
                """,
                (now,),
            )
            for row in await vcur.fetchall():
                sid = int(row["server_id"])
                await conn.execute(
                    """
                    UPDATE monitoring_listings
                    SET vip_until = NULL, vip_reminded = 0, updated_at = ?
                    WHERE server_id = ?
                    """,
                    (now, sid),
                )
                await self._log_history_tx(conn, sid, "vip_expire", "VIP-выделение истекло")
                notifications.append({
                    "event": "vip_expired",
                    "server_id": sid,
                    "owner_id": row["owner_id"],
                    "name": row["name"],
                })

            # 5. Напоминание о VIP за 24 ч
            vrcur = await conn.execute(
                """
                SELECT m.server_id, m.vip_until, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.vip_until IS NOT NULL AND m.vip_reminded = 0
                  AND m.vip_until > ? AND m.vip_until <= ?
                """,
                (now, remind_cutoff),
            )
            for row in await vrcur.fetchall():
                sid = int(row["server_id"])
                await conn.execute(
                    "UPDATE monitoring_listings SET vip_reminded = 1 WHERE server_id = ?",
                    (sid,),
                )
                notifications.append({
                    "event": "vip_remind",
                    "server_id": sid,
                    "owner_id": row["owner_id"],
                    "name": row["name"],
                    "until": row["vip_until"],
                })

            # 6. Защита от застоя кругов буста
            scur = await conn.execute(
                """
                SELECT m.server_id, m.boost_rounds, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0
                  AND m.boost_added_at IS NOT NULL AND m.boost_added_at <= ?
                ORDER BY m.boost_added_at ASC
                """,
                (stagnant_cutoff,),
            )
            for row in await scur.fetchall():
                sid = int(row["server_id"])
                rem = max(0, int(row["boost_rounds"]) - 1)
                if rem == 0:
                    await conn.execute(
                        """
                        UPDATE monitoring_listings
                        SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ?
                        WHERE server_id = ?
                        """,
                        (now, sid),
                    )
                    await self._log_history_tx(conn, sid, "expire_round", f"Застой {round_max_days} дн., буст завершён")
                    notifications.append({
                        "event": "boost_evicted",
                        "server_id": sid,
                        "owner_id": row["owner_id"],
                        "name": row["name"],
                        "rounds_left": 0,
                    })
                else:
                    await conn.execute(
                        """
                        UPDATE monitoring_listings
                        SET boost_rounds = ?, boost_added_at = ?, updated_at = ?
                        WHERE server_id = ?
                        """,
                        (rem, now, now, sid),
                    )
                    await self._log_history_tx(conn, sid, "expire_round", f"Списан круг за {round_max_days} дн., ост.: {rem}")
                    notifications.append({
                        "event": "boost_round_tick",
                        "server_id": sid,
                        "owner_id": row["owner_id"],
                        "name": row["name"],
                        "rounds_left": rem,
                    })

            # 7. Переиндексация активного буста
            await self._reindex_boost_tx(conn)

            # 8. Авто-возврат серверов из резерва круга
            res_cur = await conn.execute(
                """
                SELECT m.server_id, m.boost_rounds, s.owner_id, s.name
                FROM monitoring_listings m
                JOIN servers s ON s.id = m.server_id
                WHERE m.boost_pos IS NULL AND m.boost_rounds > 0 AND m.is_banned = 0
                ORDER BY m.boost_wait_seq ASC, m.server_id ASC
                LIMIT 1
                """
            )
            waiting = await res_cur.fetchone()
            if waiting:
                acur = await conn.execute(
                    """
                    SELECT m.server_id, m.boost_rounds, m.boost_added_at, s.owner_id, s.name
                    FROM monitoring_listings m
                    JOIN servers s ON s.id = m.server_id
                    WHERE m.boost_pos IS NOT NULL AND m.boost_rounds > 0 AND m.is_banned = 0
                    ORDER BY m.boost_pos ASC, m.server_id ASC
                    """
                )
                active_list = [dict(r) for r in await acur.fetchall()]

                can_rotate = False
                if len(active_list) < boost_max_slots:
                    can_rotate = True
                else:
                    st_cur = await conn.execute(
                        "SELECT value FROM monitoring_state WHERE key = 'last_rotation_at'"
                    )
                    st_row = await st_cur.fetchone()
                    last_rot = _parse_iso(st_row["value"]) if st_row else None
                    top_added = _parse_iso(active_list[0]["boost_added_at"]) if active_list else None
                    rot_ok = (last_rot is None) or (now_dt - last_rot >= timedelta(minutes=rotate_cooldown_min))
                    fresh_ok = (top_added is None) or (now_dt - top_added >= timedelta(minutes=fresh_protect_min))
                    can_rotate = rot_ok and fresh_ok

                if can_rotate:
                    w_sid = int(waiting["server_id"])
                    active_list.insert(0, {
                        "server_id": w_sid,
                        "boost_rounds": int(waiting["boost_rounds"]),
                        "owner_id": waiting["owner_id"],
                        "name": waiting["name"],
                    })
                    if len(active_list) > boost_max_slots:
                        tail = active_list.pop()
                        t_sid = int(tail["server_id"])
                        t_rounds = max(0, int(tail["boost_rounds"]) - 1)
                        if t_rounds > 0:
                            wseq = await self._next_wait_seq_tx(conn)
                            await conn.execute(
                                """
                                UPDATE monitoring_listings
                                SET boost_pos = NULL, boost_rounds = ?, boost_wait_seq = ?, updated_at = ?
                                WHERE server_id = ?
                                """,
                                (t_rounds, wseq, now, t_sid),
                            )
                            await self._log_history_tx(conn, t_sid, "rotate", f"Ротация в резерв, ост.: {t_rounds}")
                            notifications.append({
                                "event": "boost_rotated",
                                "server_id": t_sid,
                                "owner_id": tail["owner_id"],
                                "name": tail["name"],
                                "rounds_left": t_rounds,
                            })
                        else:
                            await conn.execute(
                                """
                                UPDATE monitoring_listings
                                SET boost_pos = NULL, boost_rounds = 0, boost_wait_seq = NULL, updated_at = ?
                                WHERE server_id = ?
                                """,
                                (now, t_sid),
                            )
                            await self._log_history_tx(conn, t_sid, "evict", "Ротация: круги закончились")
                            notifications.append({
                                "event": "boost_evicted",
                                "server_id": t_sid,
                                "owner_id": tail["owner_id"],
                                "name": tail["name"],
                                "rounds_left": 0,
                            })

                    for idx, item in enumerate(active_list, start=1):
                        sid = int(item["server_id"])
                        if sid == w_sid:
                            await conn.execute(
                                """
                                UPDATE monitoring_listings
                                SET boost_pos = ?, boost_wait_seq = NULL, boost_added_at = ?, updated_at = ?
                                WHERE server_id = ?
                                """,
                                (idx, now, now, sid),
                            )
                        else:
                            await conn.execute(
                                "UPDATE monitoring_listings SET boost_pos = ?, updated_at = ? WHERE server_id = ?",
                                (idx, now, sid),
                            )
                    await conn.execute(
                        "INSERT OR REPLACE INTO monitoring_state (key, value) VALUES ('last_rotation_at', ?)",
                        (now,),
                    )
                    await self._log_history_tx(conn, w_sid, "rotate", "Возвращён из резерва на #1")
                    notifications.append({
                        "event": "boost_returned",
                        "server_id": w_sid,
                        "owner_id": waiting["owner_id"],
                        "name": waiting["name"],
                        "rounds_left": int(waiting["boost_rounds"]),
                    })

            # 9. Уведомление листа ожидания при освобождении ТОПа
            if freed_top:
                wl_cur = await conn.execute("SELECT user_id FROM top_waitlist")
                wl_users = [int(r["user_id"]) for r in await wl_cur.fetchall()]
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