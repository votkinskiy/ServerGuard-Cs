import asyncio
import html
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import config
from monitoring_db import MonitoringDB

logger = logging.getLogger("cs_pilot.mon_service")


def format_utc_dt(iso_value: Optional[str]) -> str:
    if not iso_value:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_value)
        return dt.strftime("%d.%m.%Y %H:%M UTC")
    except Exception:
        return str(iso_value)


async def _send_notify(
    bot: Bot,
    user_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    try:
        await bot.send_message(chat_id=user_id, text=text, reply_markup=reply_markup)
        return True
    except Exception as e:
        logger.warning("Не удалось отправить уведомление мониторинга %s: %s", user_id, e)
        return False


def _promo_kb(server_id: int, btn_text: str = "🚀 Продлить / Продвинуть") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=btn_text, callback_data=f"mon_promo:{server_id}")],
        [InlineKeyboardButton(text="🌐 Открыть карточку", callback_data=f"mon_srv:{server_id}")],
    ])


async def dispatch_monitoring_events(bot: Bot, events: List[Dict[str, Any]]) -> None:
    """Рассылает уведомления владельцам и подписчикам по событиям мониторинга."""
    for ev in events:
        etype = ev.get("event")
        sid = ev.get("server_id")
        owner_id = ev.get("owner_id")
        srv_name = html.escape(str(ev.get("name") or "Сервер"))

        if etype == "boost_rotated" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"🔄 <b>Буст-круг сервера «{srv_name}»</b>\n\n"
                f"Сервер дошёл до конца ленты и перемещён в резерв очереди. "
                f"Осталось кругов: <b>{ev.get('rounds_left', 0)}</b>.\n"
                "Он автоматически вернётся на #1 при следующей ротации.",
                _promo_kb(int(sid), "🚀 Добавить круги"),
            )
        elif etype == "boost_evicted" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"🏁 <b>Буст сервера «{srv_name}» завершён</b>\n\n"
                "Круги закончились, и сервер вышел из очереди буста. "
                "Чтобы вернуть его на #1, докупи новый круг.",
                _promo_kb(int(sid), "🚀 Вернуть в буст"),
            )
        elif etype == "boost_returned" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"🚀 <b>«{srv_name}» снова на #1 в бусте!</b>\n\n"
                f"Сервер вернулся из резерва очереди. Осталось кругов: <b>{ev.get('rounds_left', 0)}</b>.",
                _promo_kb(int(sid), "🚀 Докупить круги"),
            )
        elif etype == "boost_round_tick" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"⏳ <b>Плановое списание круга буста — «{srv_name}»</b>\n\n"
                f"С момента последнего обновления прошло {config.MON_BOOST_ROUND_MAX_DAYS} дн., "
                f"списан 1 круг. Осталось: <b>{ev.get('rounds_left', 0)}</b>.",
                _promo_kb(int(sid), "🚀 Продвинуть сервер"),
            )
        elif etype == "top_expired" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"🏁 <b>Место в ТОПе (#{ev.get('slot')}) для «{srv_name}» истекло</b>\n\n"
                "Сервер остался в каталоге мониторинга. Можно занять свободный слот снова.",
                _promo_kb(int(sid), "🥇 Вернуть в ТОП"),
            )
        elif etype == "top_remind" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"⏰ <b>Меньше 24 часов до конца ТОП #{ev.get('slot')} — «{srv_name}»</b>\n\n"
                f"Истекает: <b>{format_utc_dt(ev.get('until'))}</b>.\n"
                "Если продлить сейчас, текущий номер места сохранится за сервером.",
                _promo_kb(int(sid), "🥇 Продлить ТОП"),
            )
        elif etype == "vip_expired" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"🏁 <b>VIP-выделение для «{srv_name}» закончилось</b>\n\n"
                "Сервер вернулся в общий список каталога.",
                _promo_kb(int(sid), "💎 Продлить VIP"),
            )
        elif etype == "vip_remind" and owner_id and sid:
            await _send_notify(
                bot,
                int(owner_id),
                f"⏰ <b>Меньше 24 часов до конца VIP — «{srv_name}»</b>\n\n"
                f"Истекает: <b>{format_utc_dt(ev.get('until'))}</b>.",
                _promo_kb(int(sid), "💎 Продлить VIP"),
            )
        elif etype == "top_slot_free" and ev.get("user_id"):
            await _send_notify(
                bot,
                int(ev["user_id"]),
                "🥇 <b>Освободилось место в ТОПе мониторинга!</b>\n\n"
                "Открой каталог или раздел «Мои в мониторинге», чтобы закрепить свой сервер.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🥇 Слоты ТОП", callback_data="mon_topinfo")],
                    [InlineKeyboardButton(text="📢 Мои серверы в каталоге", callback_data="mon_mine")],
                ]),
            )


async def fulfill_monitoring_order(
    bot: Bot, mon_db: MonitoringDB, order_id: int
) -> Dict[str, Any]:
    """Атомарно применяет оплаченный заказ (Буст / ТОП / VIP) и рассылает уведомления."""
    order = await mon_db.get_order(order_id)
    if not order:
        return {"ok": False, "error": f"Заказ #{order_id} не найден."}

    claimed = await mon_db.claim_order_for_apply(order_id)
    if not claimed:
        return {
            "ok": False,
            "already": True,
            "error": f"Заказ #{order_id} уже обработан (статус: {order['status']}).",
        }

    pack = config.MON_PACKAGES.get(order["pack_code"])
    if not pack:
        await mon_db.update_order_status(order_id, "error", "Неизвестный пакет")
        return {"ok": False, "error": "Неизвестный пакет услуги."}

    sid = int(order["server_id"])
    buyer_id = int(order["buyer_id"])
    otype = order["order_type"]
    srv = await mon_db.get_public_server(sid)
    srv_name = html.escape(srv["name"]) if srv else f"ID {sid}"

    if otype == "boost":
        res = await mon_db.apply_boost_purchase(sid, int(pack["value"]), config.MON_BOOST_MAX_SLOTS)
        if res.get("ok"):
            note = f"Буст #1, всего кругов: {res['rounds']}"
            await mon_db.update_order_status(order_id, "completed", note)
            await dispatch_monitoring_events(bot, res.get("events", []))
            msg = (
                f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n\n"
                f"🖥 Сервер: <b>{srv_name}</b>\n"
                f"🚀 Позиция в бусте: <b>#{res['pos']}</b>\n"
                f"🔁 Всего кругов: <b>{res['rounds']}</b>"
            )
            await _send_notify(bot, buyer_id, msg, _promo_kb(sid, "🚀 Открыть продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await _send_notify(bot, int(srv["owner_id"]), f"🎁 Кто-то оплатил для твоего сервера:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    elif otype == "top":
        res = await mon_db.apply_top_purchase(sid, int(pack["value"]), config.MON_TOP_MAX_SLOTS)
        if res.get("ok"):
            until_str = format_utc_dt(res["until"])
            action_word = "продлён" if res.get("extended") else "закреплён"
            note = f"ТОП #{res['slot']} до {until_str}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = (
                f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n\n"
                f"🖥 Сервер: <b>{srv_name}</b>\n"
                f"🥇 Место в ТОПе: <b>#{res['slot']}</b> ({action_word})\n"
                f"⏳ Действует до: <b>{until_str}</b>"
            )
            await _send_notify(bot, buyer_id, msg, _promo_kb(sid, "🥇 Открыть продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await _send_notify(bot, int(srv["owner_id"]), f"🎁 Кто-то оплатил для твоего сервера:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    elif otype == "vip":
        res = await mon_db.apply_vip_purchase(sid, int(pack["value"]))
        if res.get("ok"):
            until_str = format_utc_dt(res["until"])
            note = f"VIP до {until_str}"
            await mon_db.update_order_status(order_id, "completed", note)
            msg = (
                f"✅ <b>{html.escape(pack['title'])} активирован!</b>\n\n"
                f"🖥 Сервер: <b>{srv_name}</b>\n"
                f"💎 VIP-выделение до: <b>{until_str}</b>"
            )
            await _send_notify(bot, buyer_id, msg, _promo_kb(sid, "💎 Открыть продвижение"))
            if srv and int(srv["owner_id"]) != buyer_id:
                await _send_notify(bot, int(srv["owner_id"]), f"🎁 Кто-то оплатил для твоего сервера:\n\n{msg}", _promo_kb(sid))
            return {"ok": True, "summary": note}
    else:
        res = {"ok": False, "error": f"Неизвестный тип заказа: {otype}"}

    err_text = res.get("error", "Не удалось применить услугу.")
    await mon_db.update_order_status(order_id, "manual_review", err_text)
    await _send_notify(
        bot,
        buyer_id,
        f"⚠️ <b>Оплата по заказу #{order_id} получена, но требуется ручная проверка</b>\n\n"
        f"Причина: {html.escape(err_text)}\n"
        "Администратор уже уведомлён и начислит услугу или оформит возврат.",
    )
    for admin_id in config.ADMIN_IDS:
        await _send_notify(
            bot,
            admin_id,
            f"⚠️ <b>Заказ #{order_id} требует проверки</b>\n"
            f"Сервер: <b>{srv_name}</b> (ID {sid})\n"
            f"Пакет: {html.escape(pack['title'])}\n"
            f"Покупатель: <code>{buyer_id}</code>\n"
            f"Причина: {html.escape(err_text)}",
        )
    return {"ok": False, "manual_review": True, "error": err_text}


class MonitoringHousekeeper:
    """Фоновый цикл ротации кругов буста, истечения ТОП/VIP и уведомлений."""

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
                logger.exception("Ошибка в цикле MonitoringHousekeeper: %s", e)
            await asyncio.sleep(self.interval_sec)