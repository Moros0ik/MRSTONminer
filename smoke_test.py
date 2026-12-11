"""Сквозная проверка без Telegram: python smoke_test.py
Поднимает сервер в DEV_MODE на временной базе и проходит основные сценарии."""
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
tmp = tempfile.mkdtemp()
DB = os.path.join(tmp, "t.db")
SECRET = "test-webhook-secret"
failed = []


def check(name, cond, info=""):
    print(("OK   " if cond else "FAIL ") + name + (f"  [{info}]" if not cond and info != "" else ""))
    if not cond:
        failed.append(name)


def req(path, body=None, uid=None, start=None, headers=None, expect=200):
    h = {"Content-Type": "application/json"}
    if uid is not None:
        h["X-Dev-User"] = str(uid)
    if start:
        h["X-Dev-Start"] = start
    h.update(headers or {})
    r = urllib.request.Request(BASE + path, json.dumps(body or {}).encode(), h)
    try:
        with urllib.request.urlopen(r) as resp:
            code, data = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        code, data = e.code, e.read()
    try:
        data = json.loads(data)
    except Exception:
        pass
    if expect and code != expect:
        return {"_code": code, **(data if isinstance(data, dict) else {})}
    return data if isinstance(data, dict) else {"_raw": data}


def state(uid, start=None):
    return req("/api/state", uid=uid, start=start)["state"]


def sql(q, *a):
    c = sqlite3.connect(DB)
    c.execute(q, a)
    c.commit()
    c.close()


def stars_buy(uid, kind, target):
    inv = req("/api/pay", {"kind": kind, "target": target, "method": "stars"}, uid=uid)
    assert "nonce" in inv, inv
    return inv, req("/api/dev/pay", {"nonce": inv["nonce"]}, uid=uid)


env = dict(os.environ, DEV_MODE="1", DB_PATH=DB, PYTHONPATH=ROOT, WEBHOOK_SECRET=SECRET)
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", str(PORT), "--log-level", "warning"],
                       cwd=ROOT, env=env)
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz")
            break
        except Exception:
            time.sleep(0.2)
    else:
        raise SystemExit("сервер не запустился")

    # --- главная страница
    check("index отдаётся", b"CRY Farm" in urllib.request.urlopen(BASE + "/").read())

    # --- авторизация без подписи запрещена
    check("без initData 401", req("/api/state", expect=200).get("_code") == 401)

    # --- рефералка: друг заходит по ссылке
    A, B, C = 1001, 1002, 1003
    sa = state(A)
    check("новый игрок: баланс 0", sa["balance"] == 0)
    check("ссылка содержит ref_", f"ref_{A}" in sa["referral"]["link"], sa["referral"]["link"])
    sb = state(B, start=f"ref_{A}")
    sa = state(A)
    check("+0.15 пригласившему за вход друга", abs(sa["balance"] - 0.15) < 1e-9, sa["balance"])
    check("друзей = 1", sa["referral"]["friends"] == 1)
    state(B, start=f"ref_{A}")  # повторный вход
    check("повторный вход не даёт награду", abs(state(A)["balance"] - 0.15) < 1e-9)
    state(1099, start="ref_1099")  # сам себя
    check("сам себя пригласить нельзя", state(1099)["referral"]["friends"] == 0 and state(1099)["balance"] == 0)
    state(C)
    state(C, start=f"ref_{A}")
    check("старый игрок не может стать чьим-то рефералом", abs(state(A)["balance"] - 0.15) < 1e-9)

    # --- друг покупает сервер: +1 только за Stars
    r = req("/api/pay", {"kind": "buy", "target": 1, "method": "cry"}, uid=B)
    check("без денег за CRY купить нельзя", "error" in r, r)
    inv, r = stars_buy(B, "buy", 1)
    check("Stars: сервер выдан", state(B)["active_servers"] == 1, r)
    check("Stars: счёт 200 Stars", req("/api/pay", {"kind": "buy", "target": 1, "method": "stars"}, uid=B) and
          sqlite3.connect(DB).execute("SELECT stars FROM invoices ORDER BY rowid DESC LIMIT 1").fetchone()[0] == 200)
    sa = state(A)
    check("+1 пригласившему за покупку друга", abs(sa["balance"] - 1.15) < 1e-9, sa["balance"])
    check("куплили = 1", sa["referral"]["bought"] == 1 and abs(sa["referral"]["earned"] - 1.15) < 1e-9)
    stars_buy(B, "buy", 1)
    check("вторая покупка друга награду не даёт", abs(state(A)["balance"] - 1.15) < 1e-9)
    r2 = req("/api/dev/pay", {"nonce": inv["nonce"]}, uid=B)
    check("повторная оплата одного счёта не выдаёт второй сервер", state(B)["active_servers"] == 2)

    # --- покупка за CRY не награждает пригласившего (защита от накрутки)
    sql("UPDATE users SET balance=? WHERE id=?", 50_000_000, C)
    sql("UPDATE users SET referrer_id=? WHERE id=?", A, C)
    before = state(A)["balance"]
    r = req("/api/pay", {"kind": "buy", "target": 1, "method": "cry"}, uid=C)
    check("покупка за CRY работает", state(C)["active_servers"] == 1 and abs(state(C)["balance"] - 46.0) < 1e-6, state(C))
    check("за CRY-покупку друга награды нет", abs(state(A)["balance"] - before) < 1e-9)

    # --- склад
    st = state(B)
    check("склад уменьшился", next(t for t in st["shop"] if t["id"] == 1)["qty"] == 197 - 3)
    sql("UPDATE stock SET qty=0 WHERE tier=2")
    r = req("/api/pay", {"kind": "buy", "target": 2, "method": "cry"}, uid=C)
    check("нет на складе: ошибка", "склад" in r.get("error", "").lower() or "законч" in r.get("error", ""), r)
    r = req("/api/pay", {"kind": "buy", "target": 2, "method": "stars"}, uid=C)
    check("нет на складе: счёт не создаётся", "error" in r, r)

    # --- добыча
    now = time.time()
    sid = sqlite3.connect(DB).execute("SELECT id FROM servers WHERE user_id=?", (C,)).fetchone()[0]
    sql("UPDATE servers SET started_at=? WHERE id=?", now - 7200, sid)
    sql("UPDATE users SET last_claim=? WHERE id=?", now - 3600, C)
    s0 = state(C)
    exp = 4.0 * 1.1 / 30 / 24 * 0.85  # час работы, минус 15% комиссии (+-15% случайность)
    check("накоплено примерно за 1 час", exp * 0.84 < s0["pending"] < exp * 1.16, f"{s0['pending']} vs {exp}")
    b0 = s0["balance"]
    r = req("/api/claim", uid=C)
    check("claim зачисляет", abs(r["state"]["balance"] - b0 - s0["pending"]) < 1e-3 and r["state"]["pending"] < 1e-4, r["state"])
    sql("UPDATE servers SET started_at=? WHERE id=?", now - 5 * 86400, sid)
    sql("UPDATE users SET last_claim=? WHERE id=?", now - 5 * 86400, C)
    s1 = state(C)
    cap = 4.0 * 1.1 / 30 * 0.85
    check("хранилище ограничено 24 часами", cap * 0.8 < s1["pending"] < cap * 1.2, s1["pending"])

    # --- ежедневный бонус
    r = req("/api/daily", uid=A)
    check("ежедневный бонус", "msg" in r, r)
    check("бонус только раз в день", "error" in req("/api/daily", uid=A))

    # --- продление, апгрейд, комиссия
    sql("UPDATE users SET balance=? WHERE id=?", 500_000_000, C)
    r = req("/api/pay", {"kind": "upgrade", "target": sid, "method": "cry"}, uid=C)
    sv = [s for s in state(C)["servers"] if s["id"] == sid][0]
    check("апгрейд: тариф 2, срок прежний", sv["tier"] == 2 and sv["seconds_left"] > 29 * 86400, sv)
    r = req("/api/pay", {"kind": "renew", "target": sid, "method": "cry"}, uid=C)
    sv = [s for s in state(C)["servers"] if s["id"] == sid][0]
    check("продление +30 дней", sv["seconds_left"] > 59 * 86400, sv["seconds_left"])
    req("/api/pay", {"kind": "renew", "target": sid, "method": "cry"}, uid=C)
    r = req("/api/pay", {"kind": "renew", "target": sid, "method": "cry"}, uid=C)
    check("потолок аренды 90 дней", "error" in r, r)
    r = req("/api/pay", {"kind": "fee", "target": 0, "method": "cry"}, uid=C)
    sc = state(C)
    check("комиссия убрана", sc["fee_removed"] and sc["fee_percent"] == 0)
    check("чужой сервер продлить нельзя", "error" in req("/api/pay", {"kind": "renew", "target": sid, "method": "cry"}, uid=A))
    check("мусор в запросе отклоняется", "error" in req("/api/pay", {"kind": "hack", "target": "x", "method": "cry"}, uid=A))

    # --- вебхук Telegram
    bad = req("/tg/webhook", {"message": {}}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}, expect=200)
    check("вебхук с неверным секретом 403", bad.get("_code") == 403)
    sql("UPDATE users SET balance=0 WHERE id=?", A)
    inv = req("/api/pay", {"kind": "buy", "target": 3, "method": "stars"}, uid=A)
    hdr = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
    pre = {"pre_checkout_query": {"id": "1", "from": {"id": A}, "currency": "XTR", "total_amount": 500,
                                   "invoice_payload": inv["nonce"]}}
    check("pre_checkout принимается", req("/tg/webhook", pre, headers=hdr).get("ok") is True)
    pay = {"message": {"from": {"id": A}, "chat": {"id": A}, "successful_payment": {
        "currency": "XTR", "total_amount": 500, "invoice_payload": inv["nonce"],
        "telegram_payment_charge_id": "ch_1"}}}
    req("/tg/webhook", pay, headers=hdr)
    check("вебхук: сервер выдан", state(A)["active_servers"] == 1)
    req("/tg/webhook", pay, headers=hdr)
    check("вебхук: повтор не дублирует", state(A)["active_servers"] == 1)
    wrong = json.loads(json.dumps(pay)); wrong["message"]["successful_payment"].update(
        telegram_payment_charge_id="ch_2", total_amount=1)
    req("/tg/webhook", wrong, headers=hdr)
    check("вебхук: неверная сумма не выдаёт товар", state(A)["active_servers"] == 1)
    st = sqlite3.connect(DB).execute("SELECT status FROM payments WHERE charge_id='ch_2'").fetchone()
    check("вебхук: неверный платёж помечен на возврат", st and st[0] == "refunded", st)

    # --- проверка подписи initData (боевой режим)
    sys.path.insert(0, ROOT)
    import config
    import tgapi as tgm
    config.BOT_TOKEN = "123:TEST"
    def sign(fields):
        chk = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        sec = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
        return urlencode({**fields, "hash": hmac.new(sec, chk.encode(), hashlib.sha256).hexdigest()})
    f = {"user": json.dumps({"id": 5, "first_name": "X"}), "auth_date": str(int(time.time())), "start_param": "ref_9"}
    u, sp = tgm.validate_init_data(sign(f))
    check("initData: верная подпись принята", u["id"] == 5 and sp == "ref_9")
    for name, bad_data in [("подделка", sign(f).replace("first_name", "first_nam3")),
                           ("устаревшие", sign({**f, "auth_date": str(int(time.time()) - 999999)})),
                           ("без hash", urlencode(f))]:
        try:
            tgm.validate_init_data(bad_data); check(f"initData: {name} отклонена", False)
        except tgm.AuthError:
            check(f"initData: {name} отклонена", True)
finally:
    srv.terminate()

print("\nИТОГ:", "всё прошло" if not failed else f"упало {len(failed)}: {failed}")
sys.exit(1 if failed else 0)
