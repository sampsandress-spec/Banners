"""Настройки из переменных окружения (или из файла .env при локальном запуске)."""
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else default


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = _int("ADMIN_ID", 0)
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")

# Обычный Bot API принимает от бота файлы до 50 МБ, берём с запасом
MAX_FILE_BYTES = min(_int("MAX_FILE_MB", 49), 49) * 1_000_000
MAX_DURATION = _int("MAX_DURATION_SEC", 3600)
MAX_CONCURRENT = max(_int("MAX_CONCURRENT", 2), 1)
MAX_QUEUE = _int("MAX_QUEUE", 10)
COOLDOWN = _int("COOLDOWN_SEC", 5)

DATA_DIR = Path(os.getenv("DATA_DIR") or "data")
TEMP_DIR = Path(tempfile.gettempdir()) / "video_downloader"
