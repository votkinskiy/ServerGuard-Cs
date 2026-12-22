import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from bot_shared import db
from config import config
from handlers_core import router as core_router
from handlers_extra import router as extra_router
from scheduler import MonitorScheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cs_pilot")


async def setup_bot_commands(bot: Bot) -> None:
    default_cmds = [
        BotCommand(command="menu", description="Открыть главное меню"),
        BotCommand(command="start", description="Перезапустить бота"),
    ]
    admin_cmds = default_cmds + [
        BotCommand(command="admin", description="Админ-панель и бэкап БД"),
    ]
    try:
        await bot.set_my_commands(default_cmds, scope=BotCommandScopeDefault())
    except Exception as e:
        logger.warning("Не удалось установить команды по умолчанию: %s", e)

    for admin_id in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as e:
            logger.warning("Не удалось установить команды для админа %s: %s", admin_id, e)


async def main() -> None:
    await db.init()

    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(core_router)
    dp.include_router(extra_router)

    await setup_bot_commands(bot)

    scheduler = MonitorScheduler(bot, db)
    scheduler.start()

    try:
        logger.info("Бот запущен и готов к работе.")
        await dp.start_polling(bot)
    finally:
        await scheduler.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())