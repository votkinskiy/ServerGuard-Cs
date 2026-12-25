import hashlib
import hmac
import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl

import aiosqlite
from aiohttp import web
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import config
from database import (
    Database,
    MonitoringDB,
    format_utc_dt,
    query_server_a2s,
    safe_send_message,
    send_hl1_rcon,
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


def create_webapp(db: Database, mon_db: MonitoringDB, bot: Any = None) -> web.Application:
    app = web.Application()

    def _get_user(request: web.Request) -> Optional[Dict[str, Any]]:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        return verify_tg_init_data(init_data, config.BOT_TOKEN)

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
            "user": {"id": uid, "name": user.get("first_name", "")} if user else None,
        })

    # --- Куда зайти? (случайный живой сервер) ---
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

    # --- Радары (список / добавить / удалить) ---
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

    # --- Мои серверы (владелец + помощник) ---
    async def handle_my_servers(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Нужна авторизация в Telegram"}, status=401)
        uid = int(user["id"])
        owned = await db.get_user_servers(uid)
        helped = await db.get_helper_servers(uid)

        result = []
        for s in owned:
            result.append({
                "id": s["id"], "name": s["name"], "ip": s["ip"], "port": s["port"],
                "is_online": bool(s["is_online"]), "last_players": s["last_players"],
                "last_max_players": s["last_max_players"], "last_map": s["last_map"] or "—",
                "role": "owner", "has_rcon": bool(s.get("rcon_password")),
                "autopilot_enabled": bool(int(s.get("autopilot_enabled") or 0)),
            })
        for s in helped:
            result.append({
                "id": s["id"], "name": s["name"], "ip": s["ip"], "port": s["port"],
                "is_online": bool(s["is_online"]), "last_players": s["last_players"],
                "last_max_players": s["last_max_players"], "last_map": s["last_map"] or "—",
                "role": "helper", "has_rcon": bool(s.get("rcon_password")),
                "autopilot_enabled": bool(int(s.get("autopilot_enabled") or 0)),
            })
        return web.json_response({"ok": True, "servers": result})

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
        is_admin = uid in config.ADMIN_IDS
        if not role and not is_admin and (not pub["is_public"] or pub["is_banned"]):
            return web.json_response({"ok": False, "error": "Сервер скрыт"}, status=403)

        st24 = await db.get_online_stats_24h(sid)
        chart = await _get_online_chart_24h(config.DB_PATH, sid, points=12)
        analytics = await db.get_map_analytics(sid, days=7)
        is_fav = await db.is_favorite(uid, sid) if uid else False
        radars = await db.get_user_radars(uid, sid) if uid else []
        gw = await db.get_active_giveaway(sid)
        prods = await db.get_server_products(sid)

        return web.json_response({
            "ok": True,
            "server": pub,
            "role": role or "player",
            "is_favorite": is_fav,
            "radars": radars,
            "giveaway": {
                "prize_title": gw["prize_title"],
                "ends_at": format_utc_dt(gw["ends_at"]),
            } if gw else None,
            "has_rcon": bool(srv.get("rcon_password")),
            "autopilot_enabled": bool(int(srv.get("autopilot_enabled") or 0)),
            "autopilot_map": srv.get("autopilot_map") or "de_dust2",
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
                {"id": p["id"], "title": p["title"], "days": p["days"], "price_stars": p["price_stars"]}
                for p in prods
            ],
        })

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
        is_admin = uid in config.ADMIN_IDS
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

    # --- Заявка админу (разбан / жалоба / админка / приз) ---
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

    # --- Избранное (переключатель) ---
    async def handle_favorite(request: web.Request) -> web.Response:
        user = _get_user(request)
        if not user:
            return web.json_response({"ok": False, "error": "Откройте приложение из Telegram"}, status=401)
        sid = int(request.match_info["id"])
        added = await db.toggle_favorite(int(user["id"]), sid)
        return web.json_response({"ok": True, "is_favorite": added})

    # --- Быстрый RCON и Автопилот ---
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
        action = body.get("action", "")

        if action == "toggle_autopilot":
            if role != "owner":
                return web.json_response({"ok": False, "error": "Только для владельца"}, status=403)
            nv = 0 if int(srv.get("autopilot_enabled") or 0) else 1
            await db.update_server_field(sid, autopilot_enabled=nv)
            return web.json_response({"ok": True, "autopilot_enabled": bool(nv), "message": "Автопилот включён" if nv else "Автопилот выключен"})

        if not srv.get("rcon_password"):
            return web.json_response({"ok": False, "error": "RCON-пароль не задан в боте"}, status=400)

        if action == "restart":
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], "sv_restart 1")
            return web.json_response({"ok": ok, "message": "Рестарт раунда выполнен" if ok else out})

        if action == "changelevel":
            raw_map = str(body.get("map", "")).strip().lower()
            clean_map = re.sub(r"[^a-z0-9_\-]", "", raw_map)[:32]
            if not clean_map:
                return web.json_response({"ok": False, "error": "Некорректное название карты"}, status=400)
            ok, out = await send_hl1_rcon(srv["ip"], srv["port"], srv["rcon_password"], f"changelevel {clean_map}")
            low = (out or "").lower()
            if ok and any(e in low for e in ("failed", "not found", "no such map", "invalid")):
                return web.json_response({"ok": False, "message": f"Карта {clean_map} не найдена на сервере"})
            return web.json_response({"ok": ok, "message": f"Карта переключена на {clean_map}" if ok else out})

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
    app.router.add_get("/api/server/{id}", handle_server_detail)
    app.router.add_get("/api/server/{id}/players", handle_server_players)
    app.router.add_post("/api/server/{id}/ticket", handle_create_ticket)
    app.router.add_post("/api/server/{id}/vote", handle_vote)
    app.router.add_post("/api/server/{id}/favorite", handle_favorite)
    app.router.add_post("/api/server/{id}/rcon", handle_rcon)

    if os.path.isdir(WEBAPP_DIR):
        app.router.add_static("/static/", WEBAPP_DIR)

    return app