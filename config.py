import os
from dataclasses import dataclass, field
from typing import Any, Dict, List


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

    # Адрес Cloudflare Worker для плагина tg_patrol_bridge.sma
    PATROL_PROXY_URL: str = os.getenv(
        "PATROL_PROXY_URL",
        "https://winter-water-6d17cs-patrol-bridge.votkinskiy22.workers.dev",
    )
    # Путь к файлу плагина в репозитории (бот также проверит корень проекта)
    PATROL_SMA_PATH: str = os.getenv("PATROL_SMA_PATH", "amxx_plugin/tg_patrol_bridge.sma")

    # ИИ-анализ (Cloudflare Workers AI / OpenRouter / российский шлюз)
    AI_API_KEY: str = os.getenv("AI_API_KEY", "")
    AI_BASE_URL: str = os.getenv(
        "AI_BASE_URL",
        "https://api.cloudflare.com/client/v4/accounts/a746ece5642401173f2b8453c702be16/ai/v1/chat/completions",
    )
    AI_MODEL: str = os.getenv("AI_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")

    # Опционально: токен приложения из @CryptoBot
    CRYPTOBOT_TOKEN: str = os.getenv("CRYPTOBOT_TOKEN", "")

    # Реквизиты для приёма переводов по СБП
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
    PRO_PRICE_RUB: int = 399
    PRO_PRICE_STARS: int = 250
    PRO_PRICE_USD: float = 4.5

    # Настройки фонового мониторинга серверов
    MONITOR_INTERVAL_SEC: int = 120
    A2S_CONCURRENCY: int = 30
    FASTDL_CONCURRENCY: int = 2
    ONLINE_DROP_THRESHOLD: float = 0.40
    ONLINE_DROP_MIN_PLAYERS: int = 8

    # ==========================================================================
    # НАСТРОЙКИ ПУБЛИЧНОГО МОНИТОРИНГА (ТОП, БУСТ ПО КРУГУ, VIP)
    # ==========================================================================
    MON_TOP_MAX_SLOTS: int = 5
    MON_BOOST_MAX_SLOTS: int = 20
    MON_BOOST_ROUND_MAX_DAYS: int = 7
    MON_BOOST_ROTATE_COOLDOWN_MIN: int = 60
    MON_BOOST_FRESH_PROTECT_MIN: int = 10
    MON_CHECK_INTERVAL_SEC: int = 300
    MON_PAGE_SIZE: int = 6

    MON_MODS: List[str] = field(default_factory=lambda: [
        "Public",
        "Dust2",
        "Zombie",
        "CSDM",
        "Jail",
        "AWP / Aim",
        "HNS / Deathrun",
        "Surf / Bhop",
        "Другой",
    ])

    MON_PACKAGES: Dict[str, Dict[str, Any]] = field(default_factory=lambda: {
        "b1": {
            "type": "boost",
            "title": "Буст — 1 круг",
            "rub": 100,
            "stars": 65,
            "usd": 1.2,
            "value": 1,
        },
        "b3": {
            "type": "boost",
            "title": "Буст — 3 круга",
            "rub": 270,
            "stars": 170,
            "usd": 3.0,
            "value": 3,
        },
        "b5": {
            "type": "boost",
            "title": "Буст — 5 кругов",
            "rub": 420,
            "stars": 260,
            "usd": 4.8,
            "value": 5,
        },
        "t7": {
            "type": "top",
            "title": "ТОП — 7 дней",
            "rub": 250,
            "stars": 150,
            "usd": 2.8,
            "value": 7,
        },
        "t30": {
            "type": "top",
            "title": "ТОП — 30 дней",
            "rub": 800,
            "stars": 500,
            "usd": 9.0,
            "value": 30,
        },
        "v14": {
            "type": "vip",
            "title": "VIP — 14 дней",
            "rub": 150,
            "stars": 95,
            "usd": 1.7,
            "value": 14,
        },
        "v30": {
            "type": "vip",
            "title": "VIP — 30 дней",
            "rub": 290,
            "stars": 180,
            "usd": 3.2,
            "value": 30,
        },
    })


config = Config()