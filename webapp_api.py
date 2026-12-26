import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl

import aiohttp
import aiosqlite
from aiohttp import web
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
)

from config import config
from database import (
    Database,
    MonitoringDB,
    analyze_crash_log,
    disable_plugin_ftp,
    dispatch_monitoring_events,
    fetch_latest_error_log_ftp,
    format_utc_dt,
    fulfill_monitoring_order,
    is_in_maintenance,
    optimize_fastdl_file,
    query_server_a2s,
    safe_send_message,
    send_hl1_rcon,
    vault,
)

logger = logging.getLogger("cs_pilot.webapp")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEBAPP_DIR = os.path.join(BASE_DIR, "webapp")

TICKET_TOPICS = {
    "unban": "🔓 Заявка на разбан",
    "rep": "🚨 Жалоба на игрока/админа",
    "adm": "🛡 Заявка в админы",
    "prize": "🎁 Получить приз розыгрыша",
}


def verify_tg_init_data(init_data: str, bot_token: str) -> Optional[Dict[str, Any]]:
    """Проверяет подпись Telegram Mini App (HMAC-SHA256) и возвращает dict пользователя."""
    if not init_data or not bot_token:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None
        user_raw = parsed.get("user")
        return json.loads(user_raw) if user_raw else None
    except Exception as e:
        logger.warning("Ошибка проверки initData: %s", e)
        return None


async def _create_cryptobot_invoice(amount_usd: float, desc: str, payload: str) -> Optional[Dict[str, Any]]:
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
        logger.warning("CryptoBot createInvoice (webapp): %s", e)
        return None


async def _check_cryptobot_invoice(inv_id: int) -> str:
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
        logger.warning("CryptoBot getInvoices (webapp): %s", e)
    return "error"


async def _send_receipt_to_admins(bot: Any, raw: bytes, filename: str, caption: str, kb: InlineKeyboardMarkup) -> None:
    is_img = filename.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
    for aid in config.ADMIN_IDS:
        try:
            doc = BufferedInputFile(raw, filename=filename)
            if is_img:
                await bot.send_photo(aid, doc, caption=caption, reply_markup=kb)
            else:
                await bot.send_document(aid, doc, caption=caption, reply_markup=kb)
        except Exception as e:
            logger.warning("Не удалось отправить чек админу %s: %s", aid, e)


async def _get_online_chart_24h(db_path: str, server_id: int, points: int = 12) -> Dict[str, Any]:
    """Собирает 12 точек среднего онлайна за последние 24 часа для графика Chart.js."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    start = now - timedelta(hours=24)
    conn = await aiosqlite.connect(db_path, timeout=15.0)
    conn.row_factory = aiosqlite.Row
    try:
        rows = await (await conn.execute(
            "SELECT players, created_at FROM online_history WHERE server_id = ? AND created_at >= ? ORDER BY created_at ASC",
            (server_id, start.isoformat()),
        )).fetchall()
    finally:
        await conn.close()

    slot_sec = 86400.0 / points
    sums, cnts = [0.0] * points, [0] * points
    for r in rows:
        try:
            dt = datetime.fromisoformat(r["created_at"])
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:
            continue
        idx = max(0, min(points - 1, int((dt - start).total_seconds() / slot_sec)))
        sums[idx] += float(r["players"])
        cnts[idx] += 1

    tz_shift = timedelta(hours=config.QUIET_TZ_OFFSET_HOURS)
    labels: List[str] = []
    values: List[float] = []
    for i in range(points):
        slot_dt = start + timedelta(seconds=slot_sec * (i + 1)) + tz_shift
        labels.append(slot_dt.strftime("%H:%M"))
        values.append(round(sums[i] / cnts[i], 1) if cnts[i] else 0.0)
    return {"labels": labels, "values": values}


async def _get_open_tickets(db_path: str, server_id: int, limit: int = 20) -> List[Dict[str, Any]]:
    """Возвращает открытые заявки игроков для указанного сервера."""
    conn = await aiosqlite.connect(db_path, timeout=15.0)
    conn.row_factory = aiosqlite.Row
    try:
        cols_rows = await (await conn.execute("PRAGMA table_info(tickets)")).fetchall()
        cols = {r["name"] for r in cols_rows}
        if not cols:
            return []
        where = "server_id = ?"
        if "status" in cols:
            where += " AND status = 'open'"
        elif "is_closed" in cols:
            where += " AND is_closed = 0"
        rows = await (await conn.execute(
            f"SELECT * FROM tickets WHERE {where} ORDER BY id DESC LIMIT ?",
            (server_id, limit),
        )).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            out.append({
                "id": int(d["id"]),
                "user_id": int(d.get("user_id") or 0),
                "username": d.get("username") or "",
                "full_name": d.get("full_name") or f"ID {d.get('user_id', '')}",
                "topic": d.get("topic") or "Обращение",
                "text": d.get("message") or d.get("text") or "",
                "created_at": str(d.get("created_at") or "")[5:16].replace("T", " "),
            })
        return out
    except Exception as e:
        logger.warning("Ошибка чтения tickets: %s", e)
        return []
    finally:
        await conn.close()


def _build_amxx_cfg(srv: Dict[str, Any]) -> str:
    cid = str(srv["admin_chat_id"]) if srv.get("admin_chat_id") else "-100ID_АДМИН_ЧАТА"
    return (
        f'tg_api_url "{config.PATROL_PROXY_URL}"\n'
        f'tg_admin_chat_id "{cid}"\n'
        f'tg_server_id "{srv["id"]}"\n'
        f'tg_bridge_token "{srv["bridge_token"]}"\n'
        'tg_report_cooldown "60"\n'
        'tg_abuse_limit "3"\n'
        'tg_notify_admin_connect "1"'
    )


def _format_boosts(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for b in rows:
        before = int(b.get("players_before") or 0)
        peak = int(b.get("peak_players") or 0)
        gain = max(0, peak - before)
        cost = float(b.get("cost_rub") or 0.0)
        roi = round(cost / gain, 1) if gain > 0 else None
        out.append({
            "id": b.get("id"),
            "service_name": b.get("service_name") or "Раскрутка",
            "cost_rub": round(cost, 1),
            "players_before": before,
            "peak_players": peak,
            "gain": gain,
            "cost_per_player": roi,
            "is_active": bool(b.get("is_active")),
        })
    return out


def _format_giveaway(gw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not gw:
        return None
    return {
        "id": int(gw["id"]),
        "prize_title": gw["prize_title"],
        "ends_at": format_utc_dt(gw["ends_at"]),
        "votes_cnt": int(gw.get("votes_cnt") or 0),
        "people_cnt": int(gw.get("people_cnt") or 0),
    }


@web.middleware
async def no_cache_middleware(request: web.Request, handler):
    resp = await handler(request)
    if request.path == "/" or request.path.startswith("/static/") or request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def create_webapp(db: Database, mon_db: MonitoringDB, bot: Any = None) -> web.Application:
    app = web.Application(
        middlewares=[no_cache_middleware],
        client_max_size=55 * 1024 * 1024,
    )
    claimed_pro_invoices: set = set()
    bot_username_cache: Dict[str, str] = {"val": ""}

    async def _get_bot_username() -> str:
        if bot_username_cache["val"] or bot is None:
            return bot_username_cache["val"]
        try:
            me = await bot.get_me()
            bot_username_cache["val"] = me.username or ""
        except Exception:
            pass
        return bot_username_cache["val"]

    def _get_user(request: web.Request) -> Optional[Dict[str, Any]]:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        return verify_tg_init_data(init_data, config.BOT_TOKEN)

    def _is_admin(user: Optional[Dict[str, Any]]) -> bool:
        return bool(user) and int(user["id"]) in config.ADMIN_IDS

    async def _get_role(sid: int, uid: int) -> str:
        if not uid:
            return ""
        srv = await db.get_server(sid)
        if not srv:
            return ""
        if int(srv["owner_id"]) == uid:
            return "owner"
        if await db.is_server_helper(sid, uid):
            return "helper"
        return ""

    async def _top_free_check(s: Dict[str, Any], pack: Dict[str, Any]) -> Tuple[bool, str]:
        if pack["type"] != "top" or s.get("is_top"):
            return True, ""
        info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
        if info["free_slots"]:
            return True, ""
        return False, f"Все слоты ТОП заняты. Ближайшее освобождение: {format_utc_dt(info.get('earliest_until'))}"

    async def handle_index(request: web.Request) -> web.StreamResponse:
        index_path = os.path.join(WEBAPP_DIR, "index.html")
        if not os.path.exists(index_path):
            return web.Response(text="webapp/index.html не найден", status=404)
        return web.FileResponse(index_path)

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    # --- Каталог ---
    async def handle_catalog(request: web.Request) -> web.Response:
        user = _get_user(request)
        uid = int(user["id"]) if user else 0
        tab = request.query.get("tab", "all")
        mod = request.query.get("mod", "")
        search = request.query.get("search", "")
        page = int(request.query.get("page", "1")) if request.query.get("page", "1").isdigit() else 1

        data = await mon_db.get_catalog_page(tab, mod, search, page, page_size=20)
        stats = await mon_db.get_monitoring_stats()
        fav_ids = {int(s["id"]) for s in await db.get_user_favorites(uid)} if uid else set()

        for item in data["items"]:
            item["is_favorite"] = int(item["id"]) in fav_ids

        return web.json_response({
            "ok": True,
            "items": data["items"],
            "page": data["page"],
            "total_pages": data["total_pages"],
            "total": data["total"],
            "stats": {
                "public_cnt": stats["public_cnt"],
                "top_cnt": stats["top_cnt"],
                "top_max": config.MON_TOP_MAX_SLOTS,
                "boost_cnt": stats["boost_cnt"],
                "boost_max": config.MON_BOOST_MAX_SLOTS,
            },
            "mods": list(config.MON_MODS),
            "user": {"id": uid, "name": user.get("first_name", ""), "is_admin": _is_admin(user)} if user else None,
        })

    # --- Куда зайти? ---
    async def handle_random_server(request: web.Request) -> web.Response:
        mod = request.query.get("mod", "")
        srv = await mon_db.get_random_playable_server(mod)
        if not srv:
            return web.json_response({"ok": False, "error": "Подходящих онлайн-серверов сейчас нет"})
        return web.json_response({"ok": True, "server_id": int(srv["id"]), "name": srv["name"]})

    # --- Избранное ---
    async def handle_favorites_list(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        favs = await db.get_user_favorites(int(user["id"]))
        return web.json_response({"ok": True, "items": favs})

    # --- Радары ---
    async def handle_radars_list(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        sid_raw = request.query.get("server_id", "")
        sid = int(sid_raw) if sid_raw.isdigit() else None
        radars = await db.get_user_radars(int(user["id"]), sid)
        return web.json_response({"ok": True, "items": radars})

    async def handle_radars_add(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        body = await request.json()
        sid = int(body.get("server_id") or 0)
        atype = str(body.get("alert_type") or "").strip()
        val = str(body.get("target_value") or "").strip()

        if sid <= 0 or atype not in {"players", "map"}:
            return web.json_response({"ok": False, "error": "Некорректные параметры радара"}, status=400)

        if atype == "players":
            if not val.isdigit() or not (1 <= int(val) <= 32):
                return web.json_response({"ok": False, "error": "Укажите число игроков от 1 до 32"}, status=400)
        else:
            val = re.sub(r"[^a-z0-9_\-]", "", val.lower())[:32]
            if not val:
                return web.json_response({"ok": False, "error": "Укажите корректное название карты"}, status=400)

        await db.add_radar_alert(int(user["id"]), sid, atype, val)
        radars = await db.get_user_radars(int(user["id"]), sid)
        msg = f"Радар включён: онлайн ≥ {val}" if atype == "players" else f"Радар включён: карта {val}"
        return web.json_response({"ok": True, "message": msg, "items": radars})

    async def handle_radars_delete(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        rid_raw = request.match_info.get("id", "")
        if not rid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        await db.delete_radar_alert(int(rid_raw), int(user["id"]))
        return web.json_response({"ok": True, "message": "Радар удалён"})

    # --- Мои серверы + Добавление / Удаление ---
    async def handle_my_servers(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нужна авторизация в Telegram"}, status=401)
        uid = int(user["id"])
        owned = await db.get_user_servers(uid)
        helped = await db.get_helper_servers(uid)
        lim = config.PRO_SERVER_LIMIT if await db.is_pro(uid) else config.FREE_SERVER_LIMIT

        result = []
        for s in owned:
            result.append({
                "id": s["id"], "name": s["name"], "ip": s["ip"], "port": s["port"],
                "is_online": bool(s["is_online"]), "last_players": s["last_players"],
                "last_max_players": s["last_max_players"], "last_map": s["last_map"] or "—",
                "role": "owner", "has_rcon": bool(s.get("rcon_password")),
                "autopilot_enabled": bool(int(s.get("autopilot_enabled") or 0)),
                "in_maintenance": is_in_maintenance(s),
            })
        for s in helped:
            result.append({
                "id": s["id"], "name": s["name"], "ip": s["ip"], "port": s["port"],
                "is_online": bool(s["is_online"]), "last_players": s["last_players"],
                "last_max_players": s["last_max_players"], "last_map": s["last_map"] or "—",
                "role": "helper", "has_rcon": bool(s.get("rcon_password")),
                "autopilot_enabled": bool(int(s.get("autopilot_enabled") or 0)),
                "in_maintenance": is_in_maintenance(s),
            })
        return web.json_response({"ok": True, "servers": result, "owned_count": len(owned), "limit": lim})

    async def handle_add_server(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нужна авторизация в Telegram"}, status=401)
        uid = int(user["id"])
        await db.upsert_user(uid, user.get("username"), f"{user.get('first_name', '')} {user.get('last_name', '')}".strip())

        lim = config.PRO_SERVER_LIMIT if await db.is_pro(uid) else config.FREE_SERVER_LIMIT
        if len(await db.get_user_servers(uid)) >= lim:
            return web.json_response({"ok": False, "error": f"Достигнут лимит серверов ({lim}). Расширьте в Профиле (PRO)."}, status=400)

        body = await request.json()
        name = str(body.get("name") or "").strip()[:40]
        addr = str(body.get("address") or "").strip()
        if not name:
            return web.json_response({"ok": False, "error": "Укажите название сервера"}, status=400)

        m = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", addr)
        if not m:
            return web.json_response({"ok": False, "error": "Нужен формат IP:PORT (например 46.174.50.10:27015)"}, status=400)

        ip, port = m.group(1), int(m.group(2))
        if not (1 <= port <= 65535):
            return web.json_response({"ok": False, "error": "Некорректный порт"}, status=400)

        sid = await db.add_server(uid, name, ip, port)
        await mon_db.set_listing_public(sid, True)

        res = await query_server_a2s(ip, port, timeout=2.5)
        if res["online"]:
            await db.update_server_field(
                sid, is_online=1, last_players=res["human_players"],
                last_max_players=res["max_players"], last_map=res["map"],
            )
        return web.json_response({"ok": True, "server_id": sid, "message": "Сервер добавлен и опубликован в каталоге!"})

    async def handle_delete_server(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid_raw = request.match_info.get("id", "")
        if not sid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        sid = int(sid_raw)
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Удалить сервер может только владелец"}, status=403)
        await db.delete_server(sid, uid)
        return web.json_response({"ok": True, "message": "Сервер удалён"})

    # --- Карточка сервера ---
    async def handle_server_detail(request: web.Request) -> web.Response:
        sid_raw = request.match_info.get("id", "")
        if not sid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        sid = int(sid_raw)
        user = _get_user(request)
        uid = int(user["id"]) if user else 0

        pub = await mon_db.get_public_server(sid)
        srv = await db.get_server(sid)
        if not pub or not srv:
            return web.json_response({"ok": False, "error": "Сервер не найден"}, status=404)

        role = await _get_role(sid, uid)
        is_admin = _is_admin(user)
        if not role and not is_admin and (not pub["is_public"] or pub["is_banned"]):
            return web.json_response({"ok": False, "error": "Сервер скрыт"}, status=403)

        st24 = await db.get_online_stats_24h(sid)
        chart = await _get_online_chart_24h(config.DB_PATH, sid, points=12)
        analytics = await db.get_map_analytics(sid, days=7)
        is_fav = await db.is_favorite(uid, sid) if uid else False
        radars = await db.get_user_radars(uid, sid) if uid else []
        gw = await db.get_active_giveaway(sid)
        prods = await db.get_server_products(sid)
        helpers = await db.get_server_helpers(sid) if role == "owner" else []
        boosts = _format_boosts(await db.get_server_boosts(sid, 10)) if role == "owner" else []
        open_tickets = await _get_open_tickets(config.DB_PATH, sid) if role in {"owner", "helper"} else []
        bot_uname = await _get_bot_username()

        return web.json_response({
            "ok": True,
            "server": pub,
            "role": role or "player",
            "is_admin": is_admin,
            "bot_username": bot_uname,
            "is_favorite": is_fav,
            "radars": radars,
            "giveaway": _format_giveaway(gw),
            "boosts": boosts,
            "open_tickets": open_tickets,
            "has_rcon": bool(srv.get("rcon_password")),
            "has_ftp": bool(srv.get("ftp_host")),
            "has_mysql": bool(srv.get("mysql_host")),
            "autopilot_enabled": bool(int(srv.get("autopilot_enabled") or 0)),
            "autopilot_min_players": int(srv.get("autopilot_min_players") or 5),
            "autopilot_map": srv.get("autopilot_map") or "de_dust2",
            "daily_digest": bool(int(srv.get("daily_digest") or 0)),
            "maint_until": format_utc_dt(srv["maint_until"]) if is_in_maintenance(srv) else None,
            "patrol": {
                "admin_chat_id": srv.get("admin_chat_id"),
                "amxx_cfg": _build_amxx_cfg(srv),
                "widget_chat_id": srv.get("widget_chat_id"),
                "widget_msg_id": srv.get("widget_msg_id"),
                "widget_code": str(srv.get("bridge_token") or "")[:8],
            } if role == "owner" else None,
            "helpers": helpers,
            "mods": list(config.MON_MODS),
            "promo_packages": [
                {"code": c, "type": p["type"], "title": p["title"]}
                for c, p in config.MON_PACKAGES.items()
            ] if is_admin else [],
            "stats_24h": {
                "avg": round(st24["avg_players"], 1),
                "peak": st24["peak_players"],
            },
            "chart": chart,
            "analytics": {
                "killers": analytics["killers"][:4],
                "boosters": analytics["boosters"][:4],
            },
            "quick_maps": list(config.RCON_QUICK_MAPS),
            "vip_products": [
                {
                    "id": p["id"],
                    "title": p["title"],
                    "flags": p["flags"],
                    "days": p["days"],
                    "price_stars": p["price_stars"],
                    "delivery_method": p.get("delivery_method") or "ftp",
                }
                for p in prods
            ],
        })

    # --- Настройки сервера ---
    async def handle_server_settings(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        srv = await db.get_server(sid)
        body = await request.json()

        if "is_public" in body:
            ok, msg = await mon_db.set_listing_public(sid, bool(body["is_public"]))
            if not ok:
                return web.json_response({"ok": False, "error": msg}, status=400)

        if "mod_type" in body:
            mod = str(body["mod_type"]).strip()
            if mod in config.MON_MODS:
                await mon_db.set_listing_mod(sid, mod)

        if "description" in body:
            desc = str(body["description"] or "").strip()[:250]
            await mon_db.set_listing_description(sid, desc)

        updates: Dict[str, Any] = {}
        if "autopilot_enabled" in body:
            en = bool(body["autopilot_enabled"])
            if en and not srv.get("rcon_password"):
                return web.json_response({"ok": False, "error": "Для автопилота сначала задайте RCON-пароль"}, status=400)
            updates["autopilot_enabled"] = 1 if en else 0

        if "autopilot_min_players" in body:
            val = int(body["autopilot_min_players"])
            updates["autopilot_min_players"] = max(1, min(32, val))

        if "autopilot_map" in body:
            raw_m = str(body["autopilot_map"] or "").strip().lower()
            if raw_m.endswith(".bsp"):
                raw_m = raw_m[:-4]
            clean_m = re.sub(r"[^a-z0-9_\-]", "", raw_m)[:32]
            if not clean_m:
                return web.json_response({"ok": False, "error": "Некорректное название карты"}, status=400)
            updates["autopilot_map"] = clean_m

        if "daily_digest" in body:
            updates["daily_digest"] = 1 if bool(body["daily_digest"]) else 0

        if updates:
            await db.update_server_field(sid, **updates)

        return web.json_response({"ok": True, "message": "Настройки сохранены"})

    # --- Техработы ---
    async def handle_server_maintenance(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        body = await request.json()
        hours = max(0, min(24, int(body.get("hours") or 0)))
        await db.set_server_maintenance(sid, uid, hours)
        srv = await db.get_server(sid)
        until = format_utc_dt(srv["maint_until"]) if (srv and is_in_maintenance(srv)) else None
        msg = f"Техработы включены на {hours} ч" if hours > 0 else "Режим техработ снят"
        return web.json_response({"ok": True, "message": msg, "maint_until": until})

    # --- Пароли RCON / FTP / MySQL ---
    async def handle_server_secrets(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        body = await request.json()
        stype = str(body.get("type") or "").strip()

        if stype == "rcon":
            pw = str(body.get("password") or "").strip()
            if not pw:
                return web.json_response({"ok": False, "error": "Введите RCON-пароль"}, status=400)
            await db.update_server_field(sid, rcon_password=vault.encrypt(pw))
            return web.json_response({"ok": True, "message": "RCON-пароль зашифрован и сохранён"})

        if stype == "ftp":
            host = str(body.get("host") or "").strip()
            port = int(body.get("port") or 21)
            fuser = str(body.get("user") or "").strip()
            fpass = str(body.get("password") or "").strip()
            froot = str(body.get("root") or "/cstrike").strip() or "/cstrike"
            if not (host and fuser and fpass):
                return web.json_response({"ok": False, "error": "Заполните host, логин и пароль FTP"}, status=400)
            await db.update_server_field(
                sid, ftp_host=host, ftp_port=port, ftp_user=fuser,
                ftp_pass=vault.encrypt(fpass), ftp_root=froot,
            )
            return web.json_response({"ok": True, "message": "FTP-доступ зашифрован и сохранён"})

        if stype == "mysql":
            host = str(body.get("host") or "").strip()
            port = int(body.get("port") or 3306)
            muser = str(body.get("user") or "").strip()
            mpass = str(body.get("password") or "").strip()
            mdb = str(body.get("db_name") or "").strip()
            if not (host and muser and mpass and mdb):
                return web.json_response({"ok": False, "error": "Заполните все поля MySQL"}, status=400)
            await db.update_server_field(
                sid, mysql_host=host, mysql_port=port, mysql_user=muser,
                mysql_pass=vault.encrypt(mpass), mysql_db=mdb,
            )
            return web.json_response({"ok": True, "message": "MySQL-доступ зашифрован и сохранён"})

        if stype == "wipe":
            await db.clear_server_secrets(sid, uid)
            return web.json_response({"ok": True, "message": "Все пароли (RCON, FTP, MySQL) стёрты"})

        return web.json_response({"ok": False, "error": "Неизвестный тип доступа"}, status=400)

    # --- Помощники ---
    async def handle_helpers_add(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        body = await request.json()
        raw_hid = str(body.get("helper_id") or "").strip()
        if not raw_hid.isdigit():
            return web.json_response({"ok": False, "error": "Укажите числовой Telegram ID помощника"}, status=400)
        hid = int(raw_hid)
        if hid == uid:
            return web.json_response({"ok": False, "error": "Нельзя добавить самого себя"}, status=400)

        await db.add_server_helper(sid, hid, uid)
        srv = await db.get_server(sid)
        if bot is not None and srv:
            await safe_send_message(
                bot, hid,
                f"🤝 Тебя добавили помощником на сервер <b>«{html.escape(srv['name'])}»</b>!\n"
                "Открой Mini App → вкладка «Серверы» — тебе доступны безопасный RCON, аналитика карт и ответы на заявки.",
            )
        helpers = await db.get_server_helpers(sid)
        return web.json_response({"ok": True, "message": f"Помощник {hid} добавлен", "helpers": helpers})

    async def handle_helpers_del(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        hid = int(request.match_info["hid"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        await db.remove_server_helper(sid, hid)
        helpers = await db.get_server_helpers(sid)
        return web.json_response({"ok": True, "message": "Помощник удалён", "helpers": helpers})

    # --- Трекер раскруток (ROI) ---
    async def handle_boosts_add(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        body = await request.json()
        service_name = str(body.get("service_name") or "").strip()[:50]
        if not service_name:
            return web.json_response({"ok": False, "error": "Укажите сервис раскрутки"}, status=400)
        try:
            cost_rub = float(str(body.get("cost_rub", 0)).replace(",", "."))
            hours = int(body.get("hours", 24))
            if cost_rub < 0 or hours <= 0 or hours > 720:
                raise ValueError
        except ValueError:
            return web.json_response({"ok": False, "error": "Укажите корректную сумму (₽) и срок (1–720 ч)"}, status=400)

        srv = await db.get_server(sid)
        if not srv:
            return web.json_response({"ok": False, "error": "Сервер не найден"}, status=404)

        a2s_r = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)
        pb = int(a2s_r["human_players"]) if a2s_r["online"] else int(srv.get("last_players") or 0)
        await db.add_boost(sid, uid, service_name, cost_rub, hours, pb)
        boosts = _format_boosts(await db.get_server_boosts(sid, 10))
        return web.json_response({"ok": True, "message": f"Раскрутка записана (старт онлайна: {pb})", "boosts": boosts})

    # --- Розыгрыши VIP ---
    async def handle_giveaway_create(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        if await db.get_active_giveaway(sid):
            return web.json_response({"ok": False, "error": "На сервере уже идёт активный розыгрыш"}, status=400)

        body = await request.json()
        prize = str(body.get("prize_title") or "").strip()[:70]
        days = max(1, min(30, int(body.get("days") or 7)))
        if not prize:
            return web.json_response({"ok": False, "error": "Укажите приз розыгрыша"}, status=400)

        await mon_db.set_listing_public(sid, True)
        await db.create_giveaway(sid, uid, prize, days)
        gw = await db.get_active_giveaway(sid)
        return web.json_response({"ok": True, "message": "Розыгрыш запущен!", "giveaway": _format_giveaway(gw)})

    async def handle_giveaway_cancel(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        gid = int(request.match_info["gid"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        await db.cancel_giveaway(gid, uid)
        return web.json_response({"ok": True, "message": "Розыгрыш завершён досрочно"})

    # --- Логи по FTP + Отключение плагина ---
    async def handle_ftp_log(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        srv = await db.get_server(sid)
        if not srv or not srv.get("ftp_host"):
            return web.json_response({"ok": False, "error": "Сначала подключите FTP в блоке «Пароли»"}, status=400)

        ok, fname, content = await fetch_latest_error_log_ftp(srv)
        if not ok:
            return web.json_response({"ok": False, "error": content}, status=400)
        if not content.strip():
            return web.json_response({"ok": True, "empty": True, "filename": fname, "message": "Ошибок error_*.log не найдено!"})

        res = await analyze_crash_log(content, use_ai=True, show_ai_error=_is_admin(user))
        await db.log_usage(uid, "log_check")
        return web.json_response({
            "ok": True,
            "empty": False,
            "filename": fname,
            "plugin_name": res.get("plugin_name") or "",
            "summary": res.get("summary") or "",
            "advice": (res.get("advice") or "")[:3000],
            "used_ai": bool(res.get("used_ai")),
        })

    async def handle_disable_plugin(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        srv = await db.get_server(sid)
        if not srv or not srv.get("ftp_host"):
            return web.json_response({"ok": False, "error": "FTP не подключён"}, status=400)

        body = await request.json()
        plugin_name = str(body.get("plugin_name") or "").strip()[:64]
        if not plugin_name:
            return web.json_response({"ok": False, "error": "Не указано имя плагина"}, status=400)

        ok, msg = await disable_plugin_ftp(srv, plugin_name)
        extra = ""
        if ok and srv.get("rcon_password"):
            r_ok, _ = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "restart")
            extra = " · Отправлен restart по RCON" if r_ok else " · RCON не ответил"
        return web.json_response({"ok": ok, "message": f"{msg}{extra}"})

    # --- ЭТАП 7: Патруль (.sma в чат) и Отвязка живого виджета ---
    async def handle_send_patrol_sma(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user or bot is None:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        uid = int(user["id"])
        if await _get_role(sid, uid) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        srv = await db.get_server(sid)
        if not srv:
            return web.json_response({"ok": False, "error": "Сервер не найден"}, status=404)
        path = next((p for p in (config.PATROL_SMA_PATH, "tg_patrol_bridge.sma") if os.path.exists(p)), None)
        if not path:
            return web.json_response({"ok": False, "error": "Файл tg_patrol_bridge.sma не найден на сервере бота"}, status=404)
        await bot.send_document(
            uid,
            FSInputFile(path, filename="tg_patrol_bridge.sma"),
            caption=f"📥 <b>{html.escape(srv['name'])}</b>\n<pre>{html.escape(_build_amxx_cfg(srv))}</pre>",
        )
        return web.json_response({"ok": True, "message": "Файл tg_patrol_bridge.sma отправлен вам в чат!"})

    async def handle_widget_detach(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        if await _get_role(sid, int(user["id"])) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        await db.update_server_field(sid, widget_chat_id=None, widget_msg_id=None)
        return web.json_response({"ok": True, "message": "Живой виджет отвязан"})

    # --- ЭТАП 7: Ответ и закрытие тикетов (владелец / помощник) ---
    async def handle_ticket_reply(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        tid = int(request.match_info["tid"])
        if await _get_role(sid, int(user["id"])) not in {"owner", "helper"}:
            return web.json_response({"ok": False, "error": "Недостаточно прав"}, status=403)
        t = await db.get_ticket(tid)
        if not t or int(t["server_id"]) != sid:
            return web.json_response({"ok": False, "error": "Заявка не найдена"}, status=404)
        body = await request.json()
        ans = str(body.get("text") or "").strip()[:900]
        if len(ans) < 2:
            return web.json_response({"ok": False, "error": "Введите текст ответа"}, status=400)
        await db.close_ticket(tid)
        if bot is not None:
            await safe_send_message(
                bot,
                int(t["user_id"]),
                f"💬 <b>Ответ от админа «{html.escape(t['server_name'])}»</b> (заявка #{tid}):\n\n{html.escape(ans)}",
            )
        tickets = await _get_open_tickets(config.DB_PATH, sid)
        return web.json_response({"ok": True, "message": f"Ответ по заявке #{tid} отправлен игроку!", "open_tickets": tickets})

    async def handle_ticket_close(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        tid = int(request.match_info["tid"])
        if await _get_role(sid, int(user["id"])) not in {"owner", "helper"}:
            return web.json_response({"ok": False, "error": "Недостаточно прав"}, status=403)
        t = await db.get_ticket(tid)
        if not t or int(t["server_id"]) != sid:
            return web.json_response({"ok": False, "error": "Заявка не найдена"}, status=404)
        await db.close_ticket(tid)
        tickets = await _get_open_tickets(config.DB_PATH, sid)
        return web.json_response({"ok": True, "message": f"Заявка #{tid} закрыта", "open_tickets": tickets})

    # ==========================================================================
    # АВТОНОМНЫЕ УТИЛИТЫ
    # ==========================================================================

    async def handle_tools_meta(request: web.Request) -> web.Response:
        user = _get_user(request)
        uid = int(user["id"]) if user else 0
        is_pro = await db.is_pro(uid) if uid else False
        max_mb = config.PRO_MAX_FILE_MB if is_pro else config.FREE_MAX_FILE_MB
        presets = [{"code": code, "label": lbl, "flags": fl} for code, lbl, fl in config.USERS_INI_PRESETS]
        return web.json_response({"ok": True, "max_fastdl_mb": max_mb, "is_pro": is_pro, "presets": presets})

    async def handle_tool_crash(request: web.Request) -> web.Response:
        user = _get_user(request)
        uid = int(user["id"]) if user else 0
        log_text = ""

        ctype = request.content_type or ""
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                field = await reader.next()
                if field is None:
                    break
                if field.name == "file":
                    raw = await field.read(decode=False)
                    if len(raw) > 5 * 1048576:
                        return web.json_response({"ok": False, "error": "Файл больше 5 МБ"}, status=400)
                    log_text = raw.decode("utf-8", errors="replace")
                elif field.name == "text":
                    txt_val = (await field.read(decode=True)).decode("utf-8", errors="replace").strip()
                    if txt_val and not log_text:
                        log_text = txt_val
        else:
            body = await request.json()
            log_text = str(body.get("text") or "").strip()

        if len(log_text.strip()) < 5:
            return web.json_response({"ok": False, "error": "Вставьте текст ошибки или выберите файл (.log / .sma)"}, status=400)

        res = await analyze_crash_log(log_text, use_ai=True, show_ai_error=_is_admin(user))
        if uid:
            await db.log_usage(uid, "log_check")
        return web.json_response({
            "ok": True,
            "plugin_name": res.get("plugin_name") or "",
            "summary": res.get("summary") or "",
            "advice": (res.get("advice") or "")[:3500],
            "used_ai": bool(res.get("used_ai")),
        })

    async def handle_tool_fastdl(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram, чтобы получить готовый .bz2 в чат"}, status=401)
        if bot is None:
            return web.json_response({"ok": False, "error": "Бот недоступен для отправки файла"}, status=500)

        uid = int(user["id"])
        max_mb = config.PRO_MAX_FILE_MB if await db.is_pro(uid) else config.FREE_MAX_FILE_MB
        if not (request.content_type or "").startswith("multipart/"):
            return web.json_response({"ok": False, "error": "Ожидается загрузка файла"}, status=400)

        fname, raw_bytes = "file.bin", b""
        reader = await request.multipart()
        while True:
            field = await reader.next()
            if field is None:
                break
            if field.name == "file":
                fname = field.filename or "file.bin"
                raw_bytes = await field.read(decode=False)
                break

        if not raw_bytes:
            return web.json_response({"ok": False, "error": "Файл не выбран или пуст"}, status=400)
        if len(raw_bytes) > max_mb * 1048576:
            return web.json_response({"ok": False, "error": f"Файл превышает лимит ({max_mb} МБ)"}, status=400)

        try:
            res = await optimize_fastdl_file(fname, raw_bytes)
            await db.log_usage(uid, "fastdl")
            await bot.send_document(
                chat_id=uid,
                document=BufferedInputFile(res["out_bytes"], filename=res["out_filename"]),
                caption=f"✅ <b>Готово для FastDL!</b>\n\n{html.escape(res['report'])}",
            )
            return web.json_response({
                "ok": True,
                "out_filename": res["out_filename"],
                "report": res["report"],
                "message": f"Файл {res['out_filename']} отправлен вам в чат с ботом!",
            })
        except Exception as e:
            logger.warning("FastDL tool error: %s", e)
            return web.json_response({"ok": False, "error": f"Ошибка обработки: {e}"}, status=400)

    async def handle_tool_check_ip(request: web.Request) -> web.Response:
        body = await request.json()
        raw = str(body.get("address") or "").strip()
        m = re.match(r"^([a-zA-Z0-9\.\-]+):(\d{2,5})$", raw)
        if not m:
            return web.json_response({"ok": False, "error": "Нужен формат IP:PORT (например 46.174.54.125:27015)"}, status=400)

        ip, port = m.group(1), int(m.group(2))
        if not (1 <= port <= 65535):
            return web.json_response({"ok": False, "error": "Некорректный порт"}, status=400)

        res = await query_server_a2s(ip, port, timeout=3.5, with_players=True)
        if not res["online"]:
            return web.json_response({"ok": True, "online": False, "ip": ip, "port": port})

        plist = sorted(res.get("player_list", []), key=lambda x: (-int(x.get("score", 0)), -int(x.get("duration", 0))))
        return web.json_response({
            "ok": True,
            "online": True,
            "ip": ip,
            "port": port,
            "name": res.get("name") or f"{ip}:{port}",
            "map": res.get("map") or "—",
            "human_players": int(res.get("human_players", 0)),
            "bots": int(res.get("bots", 0)),
            "max_players": int(res.get("max_players", 32)),
            "players": plist[:32],
        })

    async def handle_tool_users_ini(request: web.Request) -> web.Response:
        body = await request.json()
        code = str(body.get("preset_code") or "").strip()
        auth = str(body.get("auth") or "").strip().replace('"', "")[:36]
        if not auth:
            return web.json_response({"ok": False, "error": "Укажите SteamID или Ник игрока"}, status=400)

        preset = next((p for p in config.USERS_INI_PRESETS if p[0] == code), None)
        if not preset:
            return web.json_response({"ok": False, "error": "Неизвестный набор прав"}, status=400)

        _, lbl, flags = preset
        if auth.upper().startswith("STEAM_"):
            line = f'"{auth}" "" "{flags}" "ce" ; {lbl}'
            player_cmd = ""
            player_hint = "Привязка по SteamID — пароль не нужен, просто перезайдите на сервер."
        else:
            pw = secrets.token_hex(3)
            line = f'"{auth}" "{pw}" "{flags}" "a" ; {lbl}'
            player_cmd = f"setinfo _pw {pw}"
            player_hint = "Перед заходом на сервер игрок должен ввести в консоль CS 1.6:"

        return web.json_response({"ok": True, "line": line, "player_cmd": player_cmd, "player_hint": player_hint})

    # ==========================================================================
    # ПРОФИЛЬ, PRO, ПРОДВИЖЕНИЕ (ТОП / БУСТ / VIP) И МАГАЗИН VIP
    # ==========================================================================

    async def handle_profile_get(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        uid = int(user["id"])
        await db.upsert_user(uid, user.get("username"), f"{user.get('first_name', '')} {user.get('last_name', '')}".strip())
        u = await db.get_user(uid) or {}
        is_pro = await db.is_pro(uid)
        return web.json_response({
            "ok": True,
            "user_id": uid,
            "is_admin": _is_admin(user),
            "is_pro": is_pro,
            "pro_until": format_utc_dt(u.get("pro_until")) if (is_pro and u.get("pro_until")) else None,
            "quiet_hours": bool(int(u.get("quiet_hours") or 0)),
            "drop_alerts": bool(int(u.get("drop_alerts", 1))),
            "quiet_range": f"{config.QUIET_HOURS_START:02d}:00–{config.QUIET_HOURS_END:02d}:00",
            "limits": {
                "free_servers": config.FREE_SERVER_LIMIT,
                "pro_servers": config.PRO_SERVER_LIMIT,
                "free_mb": config.FREE_MAX_FILE_MB,
                "pro_mb": config.PRO_MAX_FILE_MB,
            },
            "pro": {
                "days": config.PRO_DAYS,
                "rub": config.PRO_PRICE_RUB,
                "stars": config.PRO_PRICE_STARS,
                "usd": config.PRO_PRICE_USD,
            },
            "payments": {
                "sbp_enabled": bool(config.SBP_ENABLED),
                "sbp_phone": config.SBP_PHONE,
                "sbp_bank": config.SBP_BANK,
                "sbp_recipient": config.SBP_RECIPIENT,
                "crypto_enabled": bool(config.CRYPTOBOT_TOKEN),
            },
        })

    async def handle_profile_toggle(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        body = await request.json()
        field = str(body.get("field") or "")
        if field not in {"quiet_hours", "drop_alerts"}:
            return web.json_response({"ok": False, "error": "Неверный параметр"}, status=400)
        val = await db.toggle_user_setting(int(user["id"]), field)
        return web.json_response({"ok": True, "field": field, "value": bool(val), "message": "Включено" if val else "Выключено"})

    async def handle_pro_pay(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        uid = int(user["id"])
        full_name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or f"ID {uid}"

        ctype = request.content_type or ""
        if ctype.startswith("multipart/"):
            if not config.SBP_ENABLED or bot is None:
                return web.json_response({"ok": False, "error": "Оплата СБП недоступна"}, status=400)
            fname, raw = "receipt.jpg", b""
            reader = await request.multipart()
            while True:
                field = await reader.next()
                if field is None:
                    break
                if field.name == "file":
                    fname = field.filename or "receipt.jpg"
                    raw = await field.read(decode=False)
                    break
            if not raw or len(raw) > 10 * 1048576:
                return web.json_response({"ok": False, "error": "Прикрепите чек (до 10 МБ)"}, status=400)

            akb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=f"✅ Подтвердить (+{config.PRO_DAYS} дн.)", callback_data=f"sbp_ok:{uid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"sbp_no:{uid}"),
            ]])
            cap = f"💳 <b>PRO по СБП ({config.PRO_PRICE_RUB} ₽) [Mini App]</b>\n👤 <b>{html.escape(full_name)}</b> (<code>{uid}</code>)"
            await _send_receipt_to_admins(bot, raw, fname, cap, akb)
            return web.json_response({"ok": True, "message": "Чек отправлен админу на проверку!"})

        body = await request.json()
        method = str(body.get("method") or "")

        if method == "stars":
            if bot is None:
                return web.json_response({"ok": False, "error": "Бот недоступен"}, status=500)
            url = await bot.create_invoice_link(
                title=f"PRO на {config.PRO_DAYS} дней",
                description="Расширенные лимиты PRO (серверы и FastDL).",
                payload=f"pro|{uid}|{config.PRO_DAYS}",
                currency="XTR",
                provider_token="",
                prices=[LabeledPrice(label=f"PRO ({config.PRO_DAYS} дн.)", amount=int(config.PRO_PRICE_STARS))],
            )
            return web.json_response({"ok": True, "invoice_url": url})

        if method == "crypto":
            inv = await _create_cryptobot_invoice(float(config.PRO_PRICE_USD), f"PRO ({config.PRO_DAYS} дн.)", f"pro|{uid}")
            if not inv:
                return web.json_response({"ok": False, "error": "Ошибка создания счёта CryptoBot"}, status=400)
            return web.json_response({"ok": True, "pay_url": inv["bot_invoice_url"], "invoice_id": inv["invoice_id"]})

        return web.json_response({"ok": False, "error": "Неизвестный способ оплаты"}, status=400)

    async def handle_pro_crypto_check(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        body = await request.json()
        inv_id = int(body.get("invoice_id") or 0)
        if inv_id <= 0:
            return web.json_response({"ok": False, "error": "Неверный счёт"}, status=400)
        if inv_id in claimed_pro_invoices:
            return web.json_response({"ok": True, "paid": True, "message": "PRO уже активирован!"})
        st = await _check_cryptobot_invoice(inv_id)
        if st == "paid":
            claimed_pro_invoices.add(inv_id)
            dt = format_utc_dt(await db.grant_pro(int(user["id"]), config.PRO_DAYS))
            return web.json_response({"ok": True, "paid": True, "message": f"🎉 PRO активирован до {dt}!", "pro_until": dt})
        return web.json_response({"ok": True, "paid": False, "message": "Оплата ещё не поступила" if st == "active" else f"Статус: {st}"})

    # --- Продвижение сервера ---
    async def handle_server_promo_info(request: web.Request) -> web.Response:
        sid_raw = request.match_info.get("id", "")
        if not sid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        sid = int(sid_raw)
        s = await mon_db.get_public_server(sid)
        if not s or int(s.get("is_banned") or 0):
            return web.json_response({"ok": False, "error": "Сервер недоступен"}, status=404)

        top_info = await mon_db.get_top_slots_info(config.MON_TOP_MAX_SLOTS)
        packages = [
            {"code": code, "type": p["type"], "title": p["title"], "rub": p["rub"], "stars": p["stars"], "usd": p["usd"]}
            for code, p in config.MON_PACKAGES.items()
        ]
        return web.json_response({
            "ok": True,
            "status": {
                "is_top": bool(s.get("is_top")),
                "top_slot": s.get("top_slot"),
                "top_until": format_utc_dt(s.get("top_until")) if s.get("is_top") else None,
                "is_boost": bool(s.get("is_boost")),
                "boost_pos": s.get("boost_pos"),
                "boost_rounds": s.get("boost_rounds") or 0,
                "is_vip": bool(s.get("is_vip")),
                "vip_until": format_utc_dt(s.get("vip_until")) if s.get("is_vip") else None,
            },
            "top_free_count": len(top_info["free_slots"]),
            "top_max": config.MON_TOP_MAX_SLOTS,
            "top_earliest_until": format_utc_dt(top_info.get("earliest_until")) if top_info.get("earliest_until") else None,
            "packages": packages,
            "payments": {
                "sbp_enabled": bool(config.SBP_ENABLED),
                "sbp_phone": config.SBP_PHONE,
                "sbp_bank": config.SBP_BANK,
                "sbp_recipient": config.SBP_RECIPIENT,
                "crypto_enabled": bool(config.CRYPTOBOT_TOKEN),
            },
        })

    async def handle_top_waitlist(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        await mon_db.subscribe_top_waitlist(int(user["id"]))
        return web.json_response({"ok": True, "message": "Уведомлю в боте, как только освободится слот ТОП!"})

    async def handle_server_promo_pay(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        uid = int(user["id"])
        full_name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or f"ID {uid}"
        sid = int(request.match_info["id"])
        s = await mon_db.get_public_server(sid)
        if not s or int(s.get("is_banned") or 0):
            return web.json_response({"ok": False, "error": "Сервер недоступен"}, status=404)

        ctype = request.content_type or ""
        if ctype.startswith("multipart/"):
            if not config.SBP_ENABLED or bot is None:
                return web.json_response({"ok": False, "error": "Оплата СБП недоступна"}, status=400)
            code, fname, raw = "", "receipt.jpg", b""
            reader = await request.multipart()
            while True:
                field = await reader.next()
                if field is None:
                    break
                if field.name == "pack_code":
                    code = (await field.read(decode=True)).decode("utf-8", errors="replace").strip()
                elif field.name == "file":
                    fname = field.filename or "receipt.jpg"
                    raw = await field.read(decode=False)

            pack = config.MON_PACKAGES.get(code)
            if not pack:
                return web.json_response({"ok": False, "error": "Пакет не найден"}, status=400)
            ok_t, msg_t = await _top_free_check(s, pack)
            if not ok_t:
                return web.json_response({"ok": False, "error": msg_t}, status=400)
            if not raw or len(raw) > 10 * 1048576:
                return web.json_response({"ok": False, "error": "Прикрепите чек (до 10 МБ)"}, status=400)

            oid = await mon_db.create_order(sid, uid, pack["type"], code, pack["rub"], pack["stars"], "sbp")
            akb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"mon_sbp_ok:{oid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mon_sbp_no:{oid}"),
            ]])
            cap = (
                f"💳 <b>СБП каталог (#{oid}) [Mini App]</b>\n"
                f"• {html.escape(pack['title'])} ({pack['rub']} ₽)\n"
                f"• {html.escape(s['name'])}\n"
                f"• <b>{html.escape(full_name)}</b> (<code>{uid}</code>)"
            )
            await _send_receipt_to_admins(bot, raw, fname, cap, akb)
            return web.json_response({"ok": True, "order_id": oid, "message": f"Чек по заказу #{oid} отправлен на проверку!"})

        body = await request.json()
        code = str(body.get("pack_code") or "")
        method = str(body.get("method") or "")
        pack = config.MON_PACKAGES.get(code)
        if not pack:
            return web.json_response({"ok": False, "error": "Пакет не найден"}, status=400)

        ok_t, msg_t = await _top_free_check(s, pack)
        if not ok_t:
            return web.json_response({"ok": False, "error": msg_t}, status=400)

        if method == "stars":
            if bot is None:
                return web.json_response({"ok": False, "error": "Бот недоступен"}, status=500)
            oid = await mon_db.create_order(sid, uid, pack["type"], code, pack["rub"], pack["stars"], "stars")
            url = await bot.create_invoice_link(
                title=f"{pack['title']} — {s['name'][:25]}",
                description=f"Продвижение {s['ip']}:{s['port']} (#{oid})",
                payload=f"mon|{oid}",
                currency="XTR",
                provider_token="",
                prices=[LabeledPrice(label=pack["title"], amount=int(pack["stars"]))],
            )
            return web.json_response({"ok": True, "order_id": oid, "invoice_url": url})

        if method == "crypto":
            oid = await mon_db.create_order(sid, uid, pack["type"], code, pack["rub"], pack["stars"], "cryptobot")
            inv = await _create_cryptobot_invoice(float(pack["usd"]), f"{pack['title']} (#{oid})", f"mon|{oid}")
            if not inv:
                await mon_db.update_order_status(oid, "cancelled", "Ошибка CryptoBot")
                return web.json_response({"ok": False, "error": "Ошибка CryptoBot"}, status=400)
            return web.json_response({"ok": True, "order_id": oid, "pay_url": inv["bot_invoice_url"], "invoice_id": inv["invoice_id"]})

        return web.json_response({"ok": False, "error": "Неизвестный способ оплаты"}, status=400)

    async def handle_promo_crypto_check(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        body = await request.json()
        oid = int(body.get("order_id") or 0)
        inv_id = int(body.get("invoice_id") or 0)
        o = await mon_db.get_order(oid)
        if not o or (int(o["buyer_id"]) != int(user["id"]) and not _is_admin(user)):
            return web.json_response({"ok": False, "error": "Заказ не найден"}, status=404)
        st = await _check_cryptobot_invoice(inv_id)
        if st == "paid":
            res = await fulfill_monitoring_order(bot, mon_db, oid)
            if res.get("ok"):
                return web.json_response({"ok": True, "paid": True, "message": f"🎉 Оплачено! {res['summary']}"})
            return web.json_response({"ok": False, "error": res.get("error", "Заказ уже обработан")})
        return web.json_response({"ok": True, "paid": False, "message": "Оплата ещё не поступила" if st == "active" else f"Статус: {st}"})

    # --- Магазин VIP ---
    async def handle_vip_product_add(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        if await _get_role(sid, int(user["id"])) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)

        body = await request.json()
        title = str(body.get("title") or "").strip()[:40]
        flags = re.sub(r"[^a-zA-Z]", "", str(body.get("flags") or "").strip())
        try:
            days = int(body.get("days") or 30)
            stars = int(body.get("price_stars") or 0)
            if not title or not flags or days <= 0 or stars <= 0:
                raise ValueError
        except ValueError:
            return web.json_response({"ok": False, "error": "Заполните название, флаги, срок и цену (⭐)"}, status=400)

        srv = await db.get_server(sid)
        method = "mysql" if (srv and srv.get("mysql_host")) else "ftp"
        await db.add_vip_product(sid, title, flags, days, stars * 2, stars, method)
        prods = await db.get_server_products(sid)
        return web.json_response({
            "ok": True,
            "message": f"Привилегия «{title}» добавлена ({method.upper()})",
            "vip_products": [
                {"id": p["id"], "title": p["title"], "flags": p["flags"], "days": p["days"], "price_stars": p["price_stars"], "delivery_method": p.get("delivery_method") or "ftp"}
                for p in prods
            ],
        })

    async def handle_vip_product_del(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        sid = int(request.match_info["id"])
        pid = int(request.match_info["pid"])
        if await _get_role(sid, int(user["id"])) != "owner":
            return web.json_response({"ok": False, "error": "Доступно только владельцу"}, status=403)
        await db.delete_vip_product(pid, sid)
        prods = await db.get_server_products(sid)
        return web.json_response({
            "ok": True,
            "message": "Тариф удалён",
            "vip_products": [
                {"id": p["id"], "title": p["title"], "flags": p["flags"], "days": p["days"], "price_stars": p["price_stars"], "delivery_method": p.get("delivery_method") or "ftp"}
                for p in prods
            ],
        })

    async def handle_vip_buy(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение внутри Telegram"}, status=401)
        if bot is None:
            return web.json_response({"ok": False, "error": "Бот недоступен"}, status=500)

        body = await request.json()
        pid = int(body.get("product_id") or 0)
        auth = str(body.get("player_auth") or "").strip().replace('"', "").replace("|", "")[:32]
        pw = str(body.get("player_pass") or "").strip().replace('"', "").replace("|", "")[:16]

        prod = await db.get_vip_product(pid)
        if not prod or not prod.get("is_active"):
            return web.json_response({"ok": False, "error": "Тариф недоступен"}, status=404)
        if not auth:
            return web.json_response({"ok": False, "error": "Укажите SteamID или Ник"}, status=400)
        if not auth.upper().startswith("STEAM_") and not pw:
            return web.json_response({"ok": False, "error": "Для привязки по нику придумайте пароль"}, status=400)
        if auth.upper().startswith("STEAM_"):
            pw = ""

        url = await bot.create_invoice_link(
            title=f"{prod['title']} ({prod['days']} дн.)",
            description=f"Автовыдача на аккаунт: {auth}",
            payload=f"vip|{pid}|{auth}|{pw}",
            currency="XTR",
            provider_token="",
            prices=[LabeledPrice(label=prod["title"], amount=int(prod["price_stars"]))],
        )
        return web.json_response({"ok": True, "invoice_url": url})

    # ==========================================================================
    # ЭТАП 7: АДМИН-ПАНЕЛЬ БОТА (ТОЛЬКО ADMIN_IDS)
    # ==========================================================================

    async def handle_admin_overview(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user):
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        st = await db.get_bot_stats()
        mst = await mon_db.get_monitoring_stats()
        hist = await mon_db.get_recent_history(15)
        return web.json_response({
            "ok": True,
            "stats": st,
            "mon_stats": mst,
            "limits": {"top_max": config.MON_TOP_MAX_SLOTS, "boost_max": config.MON_BOOST_MAX_SLOTS},
            "db_path": config.DB_PATH,
            "history": [
                {
                    "date": str(h.get("created_at") or "")[5:16].replace("T", " "),
                    "name": h.get("name") or "",
                    "note": h.get("note") or "",
                }
                for h in hist
            ],
        })

    async def handle_admin_grant_pro(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user):
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        body = await request.json()
        raw_uid = str(body.get("user_id") or "").strip()
        raw_days = str(body.get("days") or "").strip()
        if not raw_uid.isdigit() or not raw_days.isdigit() or int(raw_days) <= 0:
            return web.json_response({"ok": False, "error": "Укажите корректный Telegram ID и количество дней"}, status=400)
        target_uid, days = int(raw_uid), int(raw_days)
        dt = format_utc_dt(await db.grant_pro(target_uid, days))
        if bot is not None:
            await safe_send_message(bot, target_uid, f"🎁 Тебе выдан ⚡ <b>PRO</b> до <b>{dt}</b>!", closable=True)
        return web.json_response({"ok": True, "message": f"PRO выдан пользователю {target_uid} до {dt}"})

    async def handle_admin_broadcast(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user) or bot is None:
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        body = await request.json()
        msg_txt = str(body.get("text") or "").strip()
        if len(msg_txt) < 2:
            return web.json_response({"ok": False, "error": "Введите текст рассылки"}, status=400)
        uids = await db.get_all_user_ids()
        sent = 0
        for u in uids:
            if await safe_send_message(bot, u, msg_txt, closable=True):
                sent += 1
        return web.json_response({"ok": True, "sent": sent, "total": len(uids), "message": f"Рассылка доставлена: {sent}/{len(uids)}"})

    async def handle_admin_backup(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user) or bot is None:
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        if not os.path.exists(config.DB_PATH):
            return web.json_response({"ok": False, "error": "Файл БД не найден"}, status=404)
        try:
            await db.checkpoint()
        except Exception as e:
            logger.warning("WAL checkpoint перед бэкапом (webapp): %s", e)
        await bot.send_document(
            int(user["id"]),
            FSInputFile(config.DB_PATH),
            caption=f"💾 Бэкап <code>{config.DB_PATH}</code> ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
        )
        return web.json_response({"ok": True, "message": "Актуальный бэкап .db отправлен вам в чат!"})

    async def handle_admin_server_gift(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user):
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        sid = int(request.match_info["id"])
        body = await request.json()
        code = str(body.get("pack_code") or "")
        pack = config.MON_PACKAGES.get(code)
        s = await mon_db.get_public_server(sid)
        if not s or not pack:
            return web.json_response({"ok": False, "error": "Сервер или пакет не найден"}, status=404)

        pt = pack["type"]
        summary = ""
        if pt == "boost":
            res = await mon_db.apply_boost_purchase(sid, int(pack["value"]), config.MON_BOOST_MAX_SLOTS)
            if res.get("ok"):
                if bot is not None:
                    await dispatch_monitoring_events(bot, res.get("events", []))
                summary = f"Буст #1 (кругов: {res['rounds']})"
        elif pt == "top":
            res = await mon_db.apply_top_purchase(sid, int(pack["value"]), config.MON_TOP_MAX_SLOTS)
            if res.get("ok"):
                summary = f"ТОП #{res['slot']} до {format_utc_dt(res['until'])}"
        elif pt == "vip":
            res = await mon_db.apply_vip_purchase(sid, int(pack["value"]))
            if res.get("ok"):
                summary = f"VIP до {format_utc_dt(res['until'])}"
        else:
            res = {"ok": False, "error": "Неизвестный тип пакета"}

        if not res.get("ok"):
            return web.json_response({"ok": False, "error": res.get("error", "Ошибка выдачи")}, status=400)

        if bot is not None and int(s["owner_id"]) != int(user["id"]):
            await safe_send_message(
                bot, int(s["owner_id"]),
                f"🎁 <b>Администратор выдал продвижение для «{html.escape(s['name'])}»!</b>\n"
                f"• Пакет: <b>{html.escape(pack['title'])}</b> ({html.escape(summary)})",
                closable=True,
            )
        return web.json_response({"ok": True, "message": f"Выдано: {summary}"})

    async def handle_admin_server_ban(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not _is_admin(user):
            return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)
        sid = int(request.match_info["id"])
        ok, msg = await mon_db.admin_toggle_ban(sid)
        return web.json_response({"ok": ok, "message": msg})

    # --- Живой список игроков (A2S) ---
    async def handle_server_players(request: web.Request) -> web.Response:
        sid_raw = request.match_info.get("id", "")
        if not sid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        sid = int(sid_raw)
        user = _get_user(request)
        uid = int(user["id"]) if user else 0

        pub = await mon_db.get_public_server(sid)
        srv = await db.get_server(sid)
        if not pub or not srv:
            return web.json_response({"ok": False, "error": "Сервер не найден"}, status=404)

        role = await _get_role(sid, uid)
        is_admin = _is_admin(user)
        if not role and not is_admin and (not pub["is_public"] or pub["is_banned"]):
            return web.json_response({"ok": False, "error": "Сервер скрыт"}, status=403)

        res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0, with_players=True)
        if not res["online"]:
            return web.json_response({
                "ok": True,
                "online": False,
                "map": srv.get("last_map") or "—",
                "human_players": 0,
                "bots": 0,
                "max_players": int(srv.get("last_max_players") or 32),
                "players": [],
            })

        plist = sorted(res.get("player_list", []), key=lambda x: (-int(x.get("score", 0)), -int(x.get("duration", 0))))
        return web.json_response({
            "ok": True,
            "online": True,
            "map": res.get("map") or "",
            "human_players": int(res.get("human_players", 0)),
            "bots": int(res.get("bots", 0)),
            "max_players": int(res.get("max_players", 32)),
            "players": plist[:32],
        })

    # --- Заявка админу ---
    async def handle_create_ticket(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение из Telegram"}, status=401)
        sid_raw = request.match_info.get("id", "")
        if not sid_raw.isdigit():
            return web.json_response({"ok": False, "error": "Неверный ID"}, status=400)
        sid = int(sid_raw)
        srv = await db.get_server(sid)
        if not srv:
            return web.json_response({"ok": False, "error": "Сервер не найден"}, status=404)

        body = await request.json()
        tkey = str(body.get("topic_key") or "unban")
        topic = TICKET_TOPICS.get(tkey, "Обращение")
        txt = str(body.get("text") or "").strip()[:900]
        if len(txt) < 3:
            return web.json_response({"ok": False, "error": "Опишите ситуацию подробнее"}, status=400)

        uid = int(user["id"])
        uname = str(user.get("username") or "")
        full_name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or f"ID {uid}"
        tid = await db.create_ticket(sid, uid, uname, full_name, topic, txt)

        if bot is not None:
            tag = f"@{uname}" if uname else f"ID {uid}"
            okb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="💬 Ответить игроку", callback_data=f"tkt_rep:{tid}"),
                InlineKeyboardButton(text="✅ Закрыть", callback_data=f"tkt_cls:{tid}"),
            ]])
            notice = (
                f"✉️ <b>Обращение #{tid} — {html.escape(srv['name'])}</b>\n"
                f"• Тема: <b>{html.escape(topic)}</b>\n"
                f"• От: <b>{html.escape(full_name)}</b> ({html.escape(tag)})\n\n"
                f"{html.escape(txt)}"
            )
            recipients = {int(srv["owner_id"])} | {int(h["helper_id"]) for h in await db.get_server_helpers(sid)}
            for rid in recipients:
                await safe_send_message(bot, rid, notice, okb)

        return web.json_response({"ok": True, "ticket_id": tid, "message": f"Обращение #{tid} отправлено админам!"})

    # --- Голосование ---
    async def handle_vote(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение из Telegram"}, status=401)
        sid = int(request.match_info["id"])
        ok, msg, total = await mon_db.cast_vote(sid, int(user["id"]))
        return web.json_response({"ok": ok, "message": msg, "votes_total": total})

    # --- Избранное ---
    async def handle_favorite(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение из Telegram"}, status=401)
        sid = int(request.match_info["id"])
        added = await db.toggle_favorite(int(user["id"]), sid)
        return web.json_response({"ok": True, "is_favorite": added})

    # --- Полный RCON-пульт, Кик/Бан и Автопилот ---
    async def handle_rcon(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нет авторизации"}, status=401)
        uid = int(user["id"])
        sid = int(request.match_info["id"])
        role = await _get_role(sid, uid)
        if role not in {"owner", "helper"}:
            return web.json_response({"ok": False, "error": "Недостаточно прав"}, status=403)

        srv = await db.get_server(sid)
        body = await request.json()
        action = str(body.get("action") or "")

        if action == "toggle_autopilot":
            if role != "owner":
                return web.json_response({"ok": False, "error": "Только для владельца"}, status=403)
            nv = 0 if int(srv.get("autopilot_enabled") or 0) else 1
            if nv and not srv.get("rcon_password"):
                return web.json_response({"ok": False, "error": "Сначала задайте RCON-пароль во вкладке Управление"}, status=400)
            await db.update_server_field(sid, autopilot_enabled=nv)
            return web.json_response({"ok": True, "autopilot_enabled": bool(nv), "message": "Автопилот включён" if nv else "Автопилот выключен"})

        if not srv.get("rcon_password"):
            return web.json_response({"ok": False, "error": "RCON-пароль не задан (вкладка «Управление»)"}, status=400)

        if action in {"kick", "ban1d", "banperm"}:
            target = str(body.get("target") or "").strip().replace('"', "").replace(";", "").replace("\n", "")[:32]
            if not target:
                return web.json_response({"ok": False, "error": "Не указан игрок"}, status=400)
            cmd = {
                "kick": f'amx_kick "{target}" "ServerGuard Admin"',
                "ban1d": f'amx_ban 1440 "{target}" "ServerGuard Admin"',
                "banperm": f'amx_ban 0 "{target}" "ServerGuard Admin"',
            }[action]
            lbl = {"kick": "Кик", "ban1d": "Бан на 24ч", "banperm": "Пермабан"}[action]
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
            return web.json_response({"ok": ok, "message": f"{lbl} для {target} выполнен" if ok else out, "output": out[:1000]})

        if action == "restart":
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "sv_restart 1")
            return web.json_response({"ok": ok, "message": "Рестарт раунда выполнен" if ok else out, "output": out[:3000]})

        if action == "status":
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "status")
            return web.json_response({"ok": ok, "message": "Статус получен" if ok else out, "output": out[:3500]})

        if action == "plugins":
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "amxx plugins")
            return web.json_response({"ok": ok, "message": "Список плагинов получен" if ok else out, "output": out[:3500]})

        if action == "say":
            txt = str(body.get("text") or "").strip().replace('"', "'")[:160]
            if not txt:
                return web.json_response({"ok": False, "error": "Введите текст сообщения"}, status=400)
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f'amx_say "{txt}"')
            return web.json_response({"ok": ok, "message": "Отправлено в игровой чат" if ok else out, "output": out[:1000]})

        if action == "changelevel":
            raw_map = str(body.get("map", "")).strip().lower()
            clean_map = re.sub(r"[^a-z0-9_\-]", "", raw_map)[:32]
            if not clean_map:
                return web.json_response({"ok": False, "error": "Некорректное название карты"}, status=400)
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f"changelevel {clean_map}")
            low = (out or "").lower()
            if ok and any(e in low for e in ("failed", "not found", "no such map", "invalid")):
                return web.json_response({"ok": False, "message": f"Карта {clean_map} не найдена на сервере", "output": out[:1000]})
            return web.json_response({"ok": ok, "message": f"Карта переключена на {clean_map}" if ok else out, "output": out[:1000]})

        if action == "custom":
            if role != "owner":
                return web.json_response({"ok": False, "error": "Произвольный RCON доступен только владельцу"}, status=403)
            cmd = str(body.get("command") or "").strip()[:200]
            if not cmd:
                return web.json_response({"ok": False, "error": "Введите консольную команду"}, status=400)
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], cmd)
            return web.json_response({"ok": ok, "message": "Команда выполнена" if ok else out, "output": out[:3500]})

        return web.json_response({"ok": False, "error": "Неизвестное действие"}, status=400)

    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/catalog", handle_catalog)
    app.router.add_get("/api/random-server", handle_random_server)
    app.router.add_get("/api/favorites", handle_favorites_list)
    app.router.add_get("/api/radars", handle_radars_list)
    app.router.add_post("/api/radars", handle_radars_add)
    app.router.add_delete("/api/radars/{id}", handle_radars_delete)
    app.router.add_get("/api/my-servers", handle_my_servers)
    app.router.add_post("/api/servers", handle_add_server)
    app.router.add_delete("/api/server/{id}", handle_delete_server)
    app.router.add_get("/api/server/{id}", handle_server_detail)
    app.router.add_post("/api/server/{id}/settings", handle_server_settings)
    app.router.add_post("/api/server/{id}/maintenance", handle_server_maintenance)
    app.router.add_post("/api/server/{id}/secrets", handle_server_secrets)
    app.router.add_post("/api/server/{id}/helpers", handle_helpers_add)
    app.router.add_delete("/api/server/{id}/helpers/{hid}", handle_helpers_del)
    app.router.add_post("/api/server/{id}/boosts", handle_boosts_add)
    app.router.add_post("/api/server/{id}/giveaway", handle_giveaway_create)
    app.router.add_delete("/api/server/{id}/giveaway/{gid}", handle_giveaway_cancel)
    app.router.add_post("/api/server/{id}/ftp-log", handle_ftp_log)
    app.router.add_post("/api/server/{id}/disable-plugin", handle_disable_plugin)
    app.router.add_post("/api/server/{id}/patrol-sma", handle_send_patrol_sma)
    app.router.add_delete("/api/server/{id}/widget", handle_widget_detach)
    app.router.add_post("/api/server/{id}/tickets/{tid}/reply", handle_ticket_reply)
    app.router.add_post("/api/server/{id}/tickets/{tid}/close", handle_ticket_close)
    app.router.add_get("/api/tools/meta", handle_tools_meta)
    app.router.add_post("/api/tools/crash", handle_tool_crash)
    app.router.add_post("/api/tools/fastdl", handle_tool_fastdl)
    app.router.add_post("/api/tools/check-ip", handle_tool_check_ip)
    app.router.add_post("/api/tools/users-ini", handle_tool_users_ini)
    app.router.add_get("/api/profile", handle_profile_get)
    app.router.add_post("/api/profile/toggle", handle_profile_toggle)
    app.router.add_post("/api/pro/pay", handle_pro_pay)
    app.router.add_post("/api/pro/crypto-check", handle_pro_crypto_check)
    app.router.add_get("/api/server/{id}/promo", handle_server_promo_info)
    app.router.add_post("/api/top-waitlist", handle_top_waitlist)
    app.router.add_post("/api/server/{id}/promo/pay", handle_server_promo_pay)
    app.router.add_post("/api/promo/crypto-check", handle_promo_crypto_check)
    app.router.add_post("/api/server/{id}/vip-products", handle_vip_product_add)
    app.router.add_delete("/api/server/{id}/vip-products/{pid}", handle_vip_product_del)
    app.router.add_post("/api/vip/buy", handle_vip_buy)
    app.router.add_get("/api/admin/overview", handle_admin_overview)
    app.router.add_post("/api/admin/grant-pro", handle_admin_grant_pro)
    app.router.add_post("/api/admin/broadcast", handle_admin_broadcast)
    app.router.add_post("/api/admin/backup", handle_admin_backup)
    app.router.add_post("/api/admin/server/{id}/gift", handle_admin_server_gift)
    app.router.add_post("/api/admin/server/{id}/ban", handle_admin_server_ban)
    app.router.add_get("/api/server/{id}/players", handle_server_players)
    app.router.add_post("/api/server/{id}/ticket", handle_create_ticket)
    app.router.add_post("/api/server/{id}/vote", handle_vote)
    app.router.add_post("/api/server/{id}/favorite", handle_favorite)
    app.router.add_post("/api/server/{id}/rcon", handle_rcon)

    if os.path.isdir(WEBAPP_DIR):
        app.router.add_static("/static/", WEBAPP_DIR)

    return app