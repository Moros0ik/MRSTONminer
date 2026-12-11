"""Минимальный клиент Telegram Bot API без внешних библиотек."""
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl

import config

log = logging.getLogger("tg")


class TgError(Exception):
    pass


class AuthError(Exception):
    pass


def call(method: str, **params):
    if not config.BOT_TOKEN:
        if config.DEV_MODE:
            log.info("[dev] %s %s", method, params)
            return {}
        raise TgError("BOT_TOKEN не задан")
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url, json.dumps(params).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            data = json.load(e)
        except Exception:
            data = {}
        raise TgError(data.get("description") or f"HTTP {e.code}")
    except Exception as e:  # сеть и т.п.
        raise TgError(str(e))
    if not data.get("ok"):
        raise TgError(data.get("description", "ошибка Telegram"))
    return data["result"]


def create_invoice_link(title: str, description: str, payload: str, stars: int) -> str:
    if not config.BOT_TOKEN and config.DEV_MODE:
        return "dev:" + payload
    return call("createInvoiceLink", title=title[:32], description=description[:255],
                payload=payload, currency="XTR", prices=[{"label": title[:32], "amount": stars}])


def is_member(chat: str, user_id: int) -> bool:
    if not config.BOT_TOKEN and config.DEV_MODE:
        return True
    try:
        m = call("getChatMember", chat_id=chat, user_id=user_id)
    except TgError as e:
        log.warning("getChatMember %s: %s", chat, e)
        return False
    return m.get("status") in ("creator", "administrator", "member") or (
        m.get("status") == "restricted" and m.get("is_member"))


def validate_init_data(init_data: str, max_age: int = 86400):
    """Проверка подписи данных Mini App. Возвращает (user, start_param)."""
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    their_hash = pairs.pop("hash", None)
    if not their_hash:
        raise AuthError("нет подписи")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    mine = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mine, their_hash):
        raise AuthError("неверная подпись")
    if time.time() - int(pairs.get("auth_date", "0")) > max_age:
        raise AuthError("данные устарели, откройте игру заново")
    try:
        user = json.loads(pairs["user"])
        int(user["id"])
    except Exception:
        raise AuthError("нет данных пользователя")
    return user, pairs.get("start_param")
