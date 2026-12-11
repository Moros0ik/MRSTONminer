import logging
import os
import secrets
import time
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

import config
import db
import economy as eco
import game
import tgapi as tg
from game import GameError
from tgapi import AuthError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("cryfarm")
INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


# ------------------------------------------------------------------ авторизация
async def authenticate(request: Request):
    """Возвращает (tg_user, start_param). Подпись initData проверяется всегда,
    кроме DEV_MODE (для проверки на компьютере)."""
    if config.DEV_MODE and request.headers.get("X-Dev-User"):
        uid = int(request.headers["X-Dev-User"])
        return {"id": uid, "first_name": f"dev{uid}", "username": f"dev{uid}"}, request.headers.get("X-Dev-Start")
    init_data = request.headers.get("X-Init-Data", "")
    if not init_data:
        raise AuthError("Откройте игру из Telegram")
    return tg.validate_init_data(init_data)


async def body_json(request: Request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ok_state(conn, uid, now, **extra):
    return JSONResponse({"state": game.build_state(conn, uid, now), **extra})


def open_session(conn, user, start, now):
    game.get_or_create_user(conn, user, start, now)
    game.refill_stock(conn, now)


# ------------------------------------------------------------------ API
async def index(request: Request):
    return FileResponse(INDEX, headers={"Cache-Control": "no-cache"})


async def health(request: Request):
    return PlainTextResponse("ok")


async def api_state(request: Request):
    user, start = await authenticate(request)
    now = time.time()
    with db.tx() as conn:
        open_session(conn, user, start, now)
        resp = ok_state(conn, int(user["id"]), now)
    return resp


async def api_claim(request: Request):
    user, start = await authenticate(request)
    now = time.time()
    with db.tx() as conn:
        open_session(conn, user, start, now)
        msg = game.claim(conn, int(user["id"]), now)
        resp = ok_state(conn, int(user["id"]), now, msg=msg)
    return resp


async def api_daily(request: Request):
    user, start = await authenticate(request)
    now = time.time()
    with db.tx() as conn:
        open_session(conn, user, start, now)
        msg = game.claim_daily(conn, int(user["id"]), now)
        resp = ok_state(conn, int(user["id"]), now, msg=msg)
    return resp


async def api_task(request: Request):
    user, start = await authenticate(request)
    uid = int(user["id"])
    task = eco.TASK_BY_ID.get(str((await body_json(request)).get("id", "")))
    if not task:
        raise GameError("Задание не найдено")
    if task.get("chat") and not await run_in_threadpool(tg.is_member, task["chat"], uid):
        raise GameError("Подписка не найдена. Подпишитесь и нажмите ещё раз")
    now = time.time()
    with db.tx() as conn:
        open_session(conn, user, start, now)
        msg = game.claim_task(conn, uid, task["id"])
        resp = ok_state(conn, uid, now, msg=msg)
    return resp


async def api_pay(request: Request):
    user, start = await authenticate(request)
    uid = int(user["id"])
    body = await body_json(request)
    kind = body.get("kind")
    method = body.get("method")
    try:
        target = int(body.get("target") or 0)
    except (TypeError, ValueError):
        raise GameError("Неверный запрос")
    if kind not in game.KINDS or method not in ("cry", "stars"):
        raise GameError("Неверный запрос")
    now = time.time()

    if method == "cry":
        with db.tx() as conn:
            open_session(conn, user, start, now)
            msg = game.pay_with_cry(conn, uid, kind, target, now)
            resp = ok_state(conn, uid, now, msg=msg)
        return resp

    # Stars: создаём счёт, оплата проходит внутри Telegram
    nonce = secrets.token_urlsafe(16)
    with db.tx() as conn:
        open_session(conn, user, start, now)
        q = game.quote(conn, uid, kind, target, now)
        conn.execute("INSERT INTO invoices(nonce, user_id, kind, target, stars, created_at) "
                     "VALUES(?,?,?,?,?,?)", (nonce, uid, kind, target, q["stars"], now))
    try:
        link = await run_in_threadpool(tg.create_invoice_link, q["title"], q["desc"], nonce, q["stars"])
    except tg.TgError as e:
        log.error("createInvoiceLink: %s", e)
        raise GameError("Не удалось создать счёт, попробуйте позже")
    return JSONResponse({"invoice": link, "nonce": nonce})


async def api_dev_pay(request: Request):
    """Имитация оплаты Stars. Доступна ТОЛЬКО в DEV_MODE."""
    if not config.DEV_MODE:
        return PlainTextResponse("not found", status_code=404)
    user, _ = await authenticate(request)
    uid = int(user["id"])
    nonce = (await body_json(request)).get("nonce", "")
    now = time.time()
    with db.tx() as conn:
        status, msg = game.process_payment(conn, uid, nonce, _dev_amount(conn, nonce),
                                           "dev-" + secrets.token_hex(6), now)
        resp = ok_state(conn, uid, now, msg=msg)
    return resp


def _dev_amount(conn, nonce):
    row = conn.execute("SELECT stars FROM invoices WHERE nonce=?", (nonce,)).fetchone()
    return row["stars"] if row else 0


# ------------------------------------------------------------------ webhook Telegram
async def tg_safe(method, **params):
    try:
        return await run_in_threadpool(lambda: tg.call(method, **params))
    except tg.TgError as e:
        log.warning("%s: %s", method, e)


async def webhook(request: Request):
    if not secrets.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
                                  config.WEBHOOK_SECRET):
        return PlainTextResponse("forbidden", status_code=403)
    upd = await body_json(request)
    now = time.time()

    pcq = upd.get("pre_checkout_query")
    if pcq:
        uid = int(pcq["from"]["id"])
        err = None
        with db.tx() as conn:
            inv = conn.execute("SELECT * FROM invoices WHERE nonce=?",
                               (pcq.get("invoice_payload", ""),)).fetchone()
            if not inv or inv["used"] or inv["user_id"] != uid or inv["stars"] != pcq.get("total_amount"):
                err = "Счёт недействителен, откройте покупку заново"
            else:
                game.refill_stock(conn, now)
                try:
                    game.quote(conn, uid, inv["kind"], inv["target"], now)
                except GameError as e:
                    err = str(e)
        params = {"pre_checkout_query_id": pcq["id"], "ok": err is None}
        if err:
            params["error_message"] = err
        await tg_safe("answerPreCheckoutQuery", **params)
        return JSONResponse({"ok": True})

    msg = upd.get("message") or {}
    sp = msg.get("successful_payment")
    if sp:
        uid = int(msg["from"]["id"])
        with db.tx() as conn:
            game.refill_stock(conn, now)
            status, text = game.process_payment(conn, uid, sp.get("invoice_payload", ""),
                                                sp.get("total_amount", 0),
                                                sp["telegram_payment_charge_id"], now)
        if status == "refund":
            await tg_safe("refundStarPayment", user_id=uid,
                          telegram_payment_charge_id=sp["telegram_payment_charge_id"])
        if text:
            await tg_safe("sendMessage", chat_id=uid, text=text)
        return JSONResponse({"ok": True})

    text = (msg.get("text") or "")
    if text.startswith("/start") and msg.get("chat"):
        await tg_safe("sendMessage", chat_id=msg["chat"]["id"],
                      text="Добро пожаловать! Нажмите кнопку, чтобы открыть игру.",
                      reply_markup={"inline_keyboard": [[{"text": "Играть",
                                                          "web_app": {"url": config.PUBLIC_URL}}]]})
    return JSONResponse({"ok": True})


# ------------------------------------------------------------------ запуск
@asynccontextmanager
async def lifespan(app):
    config.check_production()
    db.get_conn()
    if config.BOT_TOKEN and config.PUBLIC_URL:
        try:
            me = await run_in_threadpool(tg.call, "getMe")
            if not config.BOT_USERNAME:
                config.BOT_USERNAME = me.get("username", "")
            await run_in_threadpool(lambda: tg.call(
                "setWebhook", url=config.PUBLIC_URL + "/tg/webhook",
                secret_token=config.WEBHOOK_SECRET,
                allowed_updates=["message", "pre_checkout_query"]))
            await run_in_threadpool(lambda: tg.call(
                "setChatMenuButton",
                menu_button={"type": "web_app", "text": "Играть", "web_app": {"url": config.PUBLIC_URL}}))
            log.info("Webhook установлен, бот @%s", config.BOT_USERNAME)
        except tg.TgError as e:
            log.error("Не удалось настроить бота: %s", e)
    yield


async def on_game_error(request, exc):
    return JSONResponse({"error": str(exc)}, status_code=400)


async def on_auth_error(request, exc):
    return JSONResponse({"error": f"Авторизация: {exc}"}, status_code=401)


app = Starlette(
    routes=[
        Route("/", index),
        Route("/healthz", health),
        Route("/api/state", api_state, methods=["POST"]),
        Route("/api/claim", api_claim, methods=["POST"]),
        Route("/api/daily", api_daily, methods=["POST"]),
        Route("/api/task", api_task, methods=["POST"]),
        Route("/api/pay", api_pay, methods=["POST"]),
        Route("/api/dev/pay", api_dev_pay, methods=["POST"]),
        Route("/tg/webhook", webhook, methods=["POST"]),
    ],
    exception_handlers={GameError: on_game_error, AuthError: on_auth_error},
    lifespan=lifespan,
)
