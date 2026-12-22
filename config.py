import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class Config:
    # Токен бота от @BotFather
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН_БОТА")

    # Секретная фраза для шифрования RCON/FTP/MySQL паролей в базе SQLite
    ENCRYPTION_KEY: str = os.getenv("ENCRYPTION_KEY", "замени_на_случайную_длинную_фразу_2026")

    # Telegram ID владельцев самого бота (админ-панель, чеки СБП, бэкап БД)
    ADMIN_IDS: List[int] = field(default_factory=lambda: [
        int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip().isdigit()
    ])

    # Отдельный файл базы данных SQLite
    DB_PATH: str = os.getenv("DB_PATH", "cs_helper.db")

    # Адрес твоего Cloudflare Worker для плагина tg_patrol_bridge.sma
    PATROL_PROXY_URL: str = os.getenv(
        "PATROL_PROXY_URL",
        "https://winter-water-6d17cs-patrol-bridge.votkinskiy22.workers.dev",
    )
    # Путь к файлу плагина в репозитории (бот также проверит корень проекта)
    PATROL_SMA_PATH: str = os.getenv("PATROL_SMA_PATH", "amxx_plugin/tg_patrol_bridge.sma")

    # Опционально: API-ключ OpenRouter (sk-or-v1-...) для ИИ-разбора краш-логов на PRO
    AI_API_KEY: str = os.getenv("AI_API_KEY", "")
    AI_BASE_URL: str = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")
    AI_MODEL: str = os.getenv("AI_MODEL", "google/gemini-2.0-flash-001")

    # Опционально: токен приложения из @CryptoBot
    CRYPTOBOT_TOKEN: str = os.getenv("CRYPTOBOT_TOKEN", "")

    # Реквизиты для приёма переводов по СБП (задай в переменных окружения bothost или здесь)
    SBP_ENABLED: bool = True
    SBP_PHONE: str = os.getenv("SBP_PHONE", "+7 900 000-00-00")
    SBP_BANK: str = os.getenv("SBP_BANK", "Т-Банк / Сбер")
    SBP_RECIPIENT: str = os.getenv("SBP_RECIPIENT", "Имя Ф.")

    # Лимиты тарифов Free / PRO
    FREE_SERVER_LIMIT: int = 1
    PRO_SERVER_LIMIT: int = 10
    FREE_FASTDL_DAILY_LIMIT: int = 5
    FREE_LOG_WEEKLY_LIMIT: int = 3
    FREE_MAX_FILE_MB: int = 15
    PRO_MAX_FILE_MB: int = 40

    # Стоимость PRO-подписки
    PRO_DAYS: int = 30
    PRO_PRICE_RUB: int = 399     # Цена PRO при оплате по СБП
    PRO_PRICE_STARS: int = 250   # Цена PRO в Telegram Stars
    PRO_PRICE_USD: float = 4.5   # Цена PRO в USDT через CryptoBot

    # Настройки фонового мониторинга
    MONITOR_INTERVAL_SEC: int = 120
    A2S_CONCURRENCY: int = 30
    FASTDL_CONCURRENCY: int = 2
    ONLINE_DROP_THRESHOLD: float = 0.40
    ONLINE_DROP_MIN_PLAYERS: int = 8


config = Config()