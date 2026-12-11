"""Настройки из переменных окружения (на хостинге задаются в панели)."""
import os


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


BOT_TOKEN = _env("BOT_TOKEN")                      # токен от @BotFather
BOT_USERNAME = _env("BOT_USERNAME").lstrip("@")    # если пусто, возьмём через getMe
APP_SHORT_NAME = _env("APP_SHORT_NAME")            # короткое имя Mini App из BotFather (/newapp)
PUBLIC_URL = _env("PUBLIC_URL").rstrip("/")        # https-адрес вашего сайта на хостинге
WEBHOOK_SECRET = _env("WEBHOOK_SECRET", "dev-secret")  # только A-Z a-z 0-9 _ -
DB_PATH = _env("DB_PATH", "data/game.db")
DEV_MODE = _env("DEV_MODE") == "1"                 # только для проверки на компьютере!
CURRENCY = _env("CURRENCY_NAME", "CRY")            # название внутренней валюты


def check_production() -> None:
    """Не даём запустить боевой сервер с небезопасными настройками."""
    if DEV_MODE:
        return
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")
    if not PUBLIC_URL:
        raise RuntimeError("Не задан PUBLIC_URL")
    if WEBHOOK_SECRET == "dev-secret":
        raise RuntimeError("Задайте свой WEBHOOK_SECRET (случайная строка из букв и цифр)")
