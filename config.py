import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class Config:
    # Токен бота от @BotFather
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН_БОТА")

    # Секретная фраза для шифрования RCON/FTP/MySQL паролей в базе SQLite
    # Лучше задать в переменных окружения bothost (любая длинная случайная строка)
    ENCRYPTION_KEY: str = os.getenv("ENCRYPTION_KEY", "замени_на_случайную_длинную_фразу_2026")

    # Telegram ID владельцев самого бота (админ-панель, рассылка, бэкап БД)
    ADMIN_IDS: List[int] = field(default_factory=lambda: [
        int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip().isdigit()
    ])

    # Отдельный файл базы данных SQLite
    DB_PATH: str = os.getenv("DB_PATH", "cs_helper.db")

    # Опционально: API-ключ для ИИ-разбора редких краш-логов (OpenRouter / OpenAI-совместимый)
    AI_API_KEY: str = os.getenv("AI_API_KEY", "")
    AI_BASE_URL: str = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")
    AI_MODEL: str = os.getenv("AI_MODEL", "google/gemini-2.0-flash-001")

    # Опционально: токен приложения из @CryptoBot для автоматической оплаты PRO
    CRYPTOBOT_TOKEN: str = os.getenv("CRYPTOBOT_TOKEN", "")

    # Лимиты тарифов Free / PRO
    FREE_SERVER_LIMIT: int = 1
    PRO_SERVER_LIMIT: int = 10
    FREE_FASTDL_DAILY_LIMIT: int = 5
    FREE_LOG_WEEKLY_LIMIT: int = 3
    FREE_MAX_FILE_MB: int = 15
    PRO_MAX_FILE_MB: int = 40

    # Стоимость PRO-подписки
    PRO_DAYS: int = 30
    PRO_PRICE_STARS: int = 250
    PRO_PRICE_USD: float = 4.5

    # Настройки фонового мониторинга
    MONITOR_INTERVAL_SEC: int = 120       # Цикл для PRO (для Free опрос идёт реже)
    A2S_CONCURRENCY: int = 30             # Максимум параллельных A2S-опросов
    FASTDL_CONCURRENCY: int = 2           # Максимум одновременных сжатий FastDL
    ONLINE_DROP_THRESHOLD: float = 0.40   # Тревога при падении онлайна на 40%+
    ONLINE_DROP_MIN_PLAYERS: int = 8      # Минимальный онлайн для срабатывания тревоги


config = Config()