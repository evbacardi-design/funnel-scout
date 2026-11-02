"""Общие настройки разведчика. Секреты берутся из .env в корне проекта."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
INVESTIGATIONS_DIR = DATA_DIR / "investigations"

# 0 — показывать окно браузера (удобно для отладки), 1 — работать в фоне
HEADLESS = os.getenv("SCOUT_HEADLESS", "1") == "1"

# Данные «клиента», которые агент вводит в формы
PERSONA_NAME = os.getenv("SCOUT_NAME", "")
PERSONA_EMAIL = os.getenv("SCOUT_EMAIL", "")
PERSONA_PHONE = os.getenv("SCOUT_PHONE", "")

IMAP_HOST = os.getenv("IMAP_HOST", "imap.gmail.com")
IMAP_USER = os.getenv("IMAP_USER", "")
IMAP_PASSWORD = os.getenv("IMAP_PASSWORD", "").replace(" ", "")  # Google показывает пароль приложения с пробелами

# Miro: схемы воронок на доске «Воронки конкурентов» (приложение с правами boards:read, boards:write)
MIRO_TOKEN = os.getenv("MIRO_TOKEN", "")
# Адрес панели — ссылки из схемы Miro на файлы разведки (кружки, видео из бота)
PANEL_URL = os.getenv("PANEL_URL", "http://127.0.0.1:8765").rstrip("/")

TELEGRAM_API_ID = os.getenv("TELEGRAM_API_ID", "")
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
TELEGRAM_DIR = DATA_DIR / "telegram"

# Каналы: видео и кружки по умолчанию не качаем (1 — качать); файлы тяжелее лимита тоже пропускаем
CHANNEL_VIDEO = os.getenv("SCOUT_CHANNEL_VIDEO", "0") == "1"
CHANNEL_MAX_FILE = int(os.getenv("SCOUT_CHANNEL_MAX_MB", "20")) * 2**20


def telegram_configured() -> bool:
    return bool(TELEGRAM_API_ID and TELEGRAM_API_HASH)
