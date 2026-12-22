import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import config
from cs_engine import analyze_crash_log, fetch_latest_error_log_ftp, query_server_a2s
from database import Database, utc_now, utc_now_iso

logger = logging.getLogger(__name__)


async def safe_send_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    """Безопасная отправка с защитой от FloodWait и заблокировавших бота пользователей."""
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
        await asyncio.sleep(0.05)
        return True
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 0.5)
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return True
        except Exception:
            return False
    except (TelegramForbiddenError, TelegramBadRequest):
        return False
    except Exception as e:
        logger.warning("Ошибка отправки сообщения в %s: %s", chat_id, e)
        return False


class MonitorScheduler:
    """
    Фоновый планировщик:
    - Параллельный A2S-опрос серверов через Semaphore (до 30 одновременно)
    - Защита от ложных срабатываний (тревога на 2-й подряд неудачный опрос)
    - Алерт резкого обвала онлайна для PRO
    - Авто-разбор краш-логов по FTP для PRO с кнопкой отключения плагина
    - Трекинг бустов, напоминания за 6 часов и итоговый отчёт эффективности
    - Авто-напоминания игрокам за 48 часов до конца VIP
    """

    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._cycle_count = 0
        self._fail_streak: Dict[int, int] = {}
        self._a2s_sem = asyncio.Semaphore(config.A2S_CONCURRENCY)

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._loop())
            logger.info("MonitorScheduler запущен (интервал %s сек).", config.MONITOR_INTERVAL_SEC)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("MonitorScheduler остановлен.")

    async def _loop(self) -> None:
        await asyncio.sleep(5)
        while self._running:
            self._cycle_count += 1
            try:
                await self._run_server_checks()
                await self._process_boosts()

                # Напоминания по VIP проверяем примерно раз в 30 минут (каждые 15 циклов)
                if self._cycle_count % 15 == 1:
                    await self._process_expiring_vips()

                # Очистка старой истории онлайна раз в сутки (~720 циклов по 2 мин)
                if self._cycle_count % 720 == 0:
                    await self.db.cleanup_old_history(keep_days=14)
            except Exception as e:
                logger.exception("Ошибка в цикле MonitorScheduler: %s", e)

            await asyncio.sleep(config.MONITOR_INTERVAL_SEC)

    async def _run_server_checks(self) -> None:
        servers = await self.db.get_all_servers_with_pro()
        if not servers:
            return

        # Для Free-владельцев опрос идёт раз в 3 цикла (~6 мин), для PRO — каждый цикл (2 мин)
        target_servers = [
            s for s in servers if s["owner_is_pro"] or (self._cycle_count % 3 == 1)
        ]
        if not target_servers:
            return

        online_batch: List[Tuple[int, int, int, str, str]] = []
        now_iso = utc_now_iso()

        async def _check_one(srv: Dict[str, Any]) -> None:
            async with self._a2s_sem:
                res = await query_server_a2s(srv["ip"], srv["port"], timeout=3.0)

            sid = srv["id"]
            is_pro = bool(srv["owner_is_pro"])
            was_online = bool(srv["is_online"])
            prev_players = int(srv.get("last_players") or 0)

            if res["online"]:
                self._fail_streak[sid] = 0
                humans = res["human_players"]
                max_p = res["max_players"]
                map_name = res["map"]

                online_batch.append((sid, humans, max_p, map_name, now_iso))

                await self.db.update_server_field(
                    sid,
                    is_online=1,
                    last_players=humans,
                    last_max_players=max_p,
                    last_map=map_name,
                )

                # Уведомление о восстановлении после падения
                if not was_online:
                    await safe_send_message(
                        self.bot,
                        srv["owner_id"],
                        (
                            f"✅ <b>Сервер снова в сети!</b>\n"
                            f"🖥 <b>{srv['name']}</b> (<code>{srv['ip']}:{srv['port']}</code>)\n"
                            f"🗺 Карта: <code>{map_name}</code> | 👥 Игроки: <b>{humans}/{max_p}</b>"
                        ),
                    )

                # Алерт о резком обвале онлайна (только для PRO)
                elif (
                    is_pro
                    and prev_players >= config.ONLINE_DROP_MIN_PLAYERS
                    and humans <= prev_players * (1.0 - config.ONLINE_DROP_THRESHOLD)
                ):
                    drop_pct = int((1 - humans / max(1, prev_players)) * 100)
                    await safe_send_message(
                        self.bot,
                        srv["owner_id"],
                        (
                            f"📉 <b>Резкий обвал онлайна (−{drop_pct}%)!</b>\n"
                            f"🖥 <b>{srv['name']}</b> (<code>{srv['ip']}:{srv['port']}</code>)\n"
                            f"👥 Было: <b>{prev_players}</b> → Стало: <b>{humans}/{max_p}</b>\n"
                            f"🗺 Карта: <code>{map_name}</code>\n\n"
                            f"⚠️ Возможная причина: зашёл читер, DDoS или проблемная карта."
                        ),
                    )

                # Плановая проверка FTP-логов для PRO раз в ~10 минут (каждый 5-й цикл)
                if is_pro and srv.get("ftp_host") and (self._cycle_count % 5 == 0):
                    await self._check_ftp_crash_log(srv, use_ai=True)

            else:
                # Фиксируем неудачную попытку; тревога на 2-й провал подряд
                fails = self._fail_streak.get(sid, 0) + 1
                self._fail_streak[sid] = fails
                if fails >= 2 and was_online:
                    await self.db.update_server_field(sid, is_online=0, last_players=0)
                    await safe_send_message(
                        self.bot,
                        srv["owner_id"],
                        (
                            f"🔴 <b>СЕРВЕР УПАЛ ИЛИ НЕ ОТВЕЧАЕТ!</b>\n"
                            f"🖥 <b>{srv['name']}</b> (<code>{srv['ip']}:{srv['port']}</code>)\n"
                            f"Последний онлайн: <b>{prev_players}</b> | Карта: <code>{srv.get('last_map') or '—'}</code>\n\n"
                            f"Проверь панель хостинга или скинь мне <code>error_*.log</code> для разбора."
                        ),
                    )
                    # Если PRO и настроен FTP — сразу пробуем прочитать свежий краш-лог
                    if is_pro and srv.get("ftp_host"):
                        await self._check_ftp_crash_log(srv, use_ai=True)

        await asyncio.gather(*(_check_one(s) for s in target_servers), return_exceptions=True)

        # Одна пакетная запись истории онлайна на весь цикл
        if online_batch:
            await self.db.log_online_batch(online_batch)

    async def _check_ftp_crash_log(self, srv: Dict[str, Any], use_ai: bool = True) -> None:
        ok, filename, content = await fetch_latest_error_log_ftp(srv)
        if not ok or not content.strip():
            return

        analysis = await analyze_crash_log(content, use_ai=use_ai)
        if analysis["signature"] == srv.get("last_log_signature"):
            return

        await self.db.update_server_field(srv["id"], last_log_signature=analysis["signature"])
        await self.db.add_crash_event(
            srv["id"], analysis["plugin_name"], analysis["summary"], content
        )

        plugin = analysis["plugin_name"]
        kb = None
        if plugin and srv.get("ftp_host"):
            safe_plugin = plugin[:40]
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(
                        text=f"🛑 Отключить {safe_plugin} и перезапустить",
                        callback_data=f"displg:{srv['id']}:{safe_plugin}",
                    )
                ]]
            )

        ai_badge = "🤖 ИИ-разбор" if analysis["used_ai"] else "📘 База ошибок"
        text = (
            f"🩺 <b>Доктор крашей нашёл новую ошибку ({ai_badge})</b>\n"
            f"🖥 Сервер: <b>{srv['name']}</b>\n"
            f"📄 Лог: <code>{filename}</code>\n"
            f"🧩 Плагин: <code>{plugin or 'не определён'}</code>\n\n"
            f"<b>Причина:</b> {analysis['summary']}\n"
            f"<b>Что делать:</b> {analysis['advice']}"
        )
        await safe_send_message(self.bot, srv["owner_id"], text, reply_markup=kb)

    async def _process_boosts(self) -> None:
        boosts = await self.db.get_active_boosts()
        if not boosts:
            return

        now = utc_now()
        for b in boosts:
            bid = b["id"]
            curr_players = int(b.get("current_players") or 0)
            peak = int(b.get("peak_players") or 0)
            if curr_players > peak:
                peak = curr_players
                await self.db.update_boost(bid, peak_players=peak)

            try:
                expires_at = datetime.fromisoformat(b["expires_at"])
            except ValueError:
                continue

            # Напоминание за 6 часов до окончания раскрутки
            if (
                not b["notified_expiring"]
                and now < expires_at <= now + timedelta(hours=6)
            ):
                await self.db.update_boost(bid, notified_expiring=1)
                await safe_send_message(
                    self.bot,
                    b["owner_id"],
                    (
                        f"⏳ <b>Скоро закончится раскрутка!</b>\n"
                        f"🖥 Сервер: <b>{b['server_name']}</b>\n"
                        f"🚀 Сервис: <b>{b['service_name']}</b>\n"
                        f"Осталось меньше 6 часов — успей продлить место в мониторинге."
                    ),
                )

            # Завершение буста и итоговый отчёт
            if now >= expires_at:
                await self.db.update_boost(bid, is_active=0)
                avg_during = await self.db.get_online_avg_between(
                    b["server_id"], b["started_at"], b["expires_at"]
                )
                before = int(b["players_before"])
                peak_gain = max(0, peak - before)
                cost = float(b["cost_rub"])
                cost_per_player = (cost / peak_gain) if peak_gain > 0 else 0.0

                cost_line = (
                    f"💵 Цена за +1 игрока к пику: <b>{cost_per_player:.1f} ₽</b>"
                    if peak_gain > 0
                    else "💵 Прироста к пику не зафиксировано — раскрутка сработала слабо."
                )

                await safe_send_message(
                    self.bot,
                    b["owner_id"],
                    (
                        f"📊 <b>Итоги раскрутки завершены</b>\n"
                        f"🖥 Сервер: <b>{b['server_name']}</b>\n"
                        f"🚀 Сервис: <b>{b['service_name']}</b> (бюджет: <b>{cost:.0f} ₽</b>)\n\n"
                        f"• Онлайн до старта: <b>{before}</b>\n"
                        f"• Пиковый онлайн: <b>{peak}</b> (+{peak_gain})\n"
                        f"• Средний онлайн за период: <b>{avg_during:.1f}</b>\n"
                        f"{cost_line}"
                    ),
                )

    async def _process_expiring_vips(self) -> None:
        expiring = await self.db.get_expiring_vips(within_hours=48)
        for v in expiring:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(
                        text="💎 Продлить привилегию в 1 клик",
                        callback_data=f"buyvip:{v['product_id']}",
                    )
                ]]
            )
            title = v.get("product_title") or "VIP"
            text = (
                f"⏰ <b>Твоя привилегия скоро закончится!</b>\n"
                f"🖥 Сервер: <b>{v['server_name']}</b>\n"
                f"🎫 Тариф: <b>{title}</b> (<code>{v['player_auth']}</code>)\n\n"
                f"Осталось меньше 48 часов. Нажми кнопку ниже, чтобы продлить доступ без перерыва."
            )
            await safe_send_message(self.bot, v["buyer_tg_id"], text, reply_markup=kb)
            await self.db.mark_vip_reminded(v["id"])