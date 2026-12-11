"""Игровая логика. Все функции вызываются внутри транзакции db.tx()."""
from datetime import datetime, timedelta, timezone

import config
import economy as eco

MSK = timezone(timedelta(hours=3))
DAY = 86400
KINDS = ("buy", "renew", "upgrade", "fee")


class GameError(Exception):
    """Понятная игроку ошибка (покажем в интерфейсе)."""


def fmt(units: int) -> str:
    return f"{units / eco.UNIT:.4f}".rstrip("0").rstrip(".")


def _msk(now: float) -> datetime:
    return datetime.fromtimestamp(now, MSK)


def msk_day(now: float) -> str:
    return _msk(now).date().isoformat()


def msk_day_start(now: float) -> float:
    return _msk(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# ---------------------------------------------------------------- склад
def next_refill_ts(now: float) -> float:
    dt = _msk(now)
    t = dt.replace(hour=eco.STOCK_REFILL_HOUR_MSK, minute=0, second=0, microsecond=0)
    if t <= dt:
        t += timedelta(days=1)
    return t.timestamp()


def refill_stock(conn, now: float) -> None:
    key = (_msk(now) - timedelta(hours=eco.STOCK_REFILL_HOUR_MSK)).date().isoformat()
    for t in eco.TIERS:
        row = conn.execute("SELECT refill_key FROM stock WHERE tier=?", (t["id"],)).fetchone()
        if row is None:
            conn.execute("INSERT INTO stock(tier, qty, refill_key) VALUES(?,?,?)",
                         (t["id"], t["stock"], key))
        elif row["refill_key"] != key:
            conn.execute("UPDATE stock SET qty=?, refill_key=? WHERE tier=?",
                         (t["stock"], key, t["id"]))


# ---------------------------------------------------------------- пользователи
def get_or_create_user(conn, tg_user: dict, start_param, now: float):
    uid = int(tg_user["id"])
    uname = tg_user.get("username")
    fname = tg_user.get("first_name") or ""
    row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if row:
        if row["username"] != uname or row["first_name"] != fname:
            conn.execute("UPDATE users SET username=?, first_name=? WHERE id=?", (uname, fname, uid))
        return row

    referrer = None
    if start_param and str(start_param).startswith("ref_"):
        try:
            rid = int(str(start_param)[4:])
        except ValueError:
            rid = None
        if rid and rid != uid and conn.execute("SELECT 1 FROM users WHERE id=?", (rid,)).fetchone():
            referrer = rid

    conn.execute(
        "INSERT INTO users(id, username, first_name, last_claim, created_at, referrer_id) "
        "VALUES(?,?,?,?,?,?)", (uid, uname, fname, now, now, referrer))

    if referrer:  # +0.15 пригласившему за то, что друг зашёл
        today = conn.execute(
            "SELECT COUNT(*) AS c FROM ref_log WHERE referrer_id=? AND kind='join' AND created_at>=?",
            (referrer, msk_day_start(now))).fetchone()["c"]
        if today < eco.REF_JOIN_DAILY_CAP:
            amt = eco.to_units(eco.REF_JOIN_REWARD)
            conn.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, referrer))
            conn.execute(
                "INSERT INTO ref_log(referrer_id, friend_id, kind, amount, created_at) VALUES(?,?,?,?,?)",
                (referrer, uid, "join", amt, now))
    return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


# ---------------------------------------------------------------- добыча
def compute_pending(user, servers, now: float):
    """Возвращает (всего, комиссия, чистыми) за накопленное окно."""
    window_start = max(user["last_claim"], now - eco.STORAGE_HOURS * 3600)
    gross = 0
    for s in servers:
        t0 = max(window_start, s["started_at"])
        t1 = min(now, s["expires_at"])
        if t1 > t0:
            gross += eco.accrue(eco.TIER_BY_ID[s["tier"]]["daily_units"], s["id"], t0, t1)
    fee = 0 if user["fee_removed"] else gross * eco.FEE_PERCENT // 100
    return gross, fee, gross - fee


def _servers(conn, uid: int, now: float):
    return conn.execute("SELECT * FROM servers WHERE user_id=? AND expires_at>? ORDER BY expires_at DESC",
                        (uid, now - 30 * DAY)).fetchall()


def claim_internal(conn, uid: int, now: float) -> int:
    user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    _, _, net = compute_pending(user, _servers(conn, uid, now), now)
    conn.execute("UPDATE users SET balance=balance+?, last_claim=? WHERE id=?", (net, now, uid))
    return net


def claim(conn, uid: int, now: float) -> str:
    net = claim_internal(conn, uid, now)
    return f"+{fmt(net)} {config.CURRENCY}" if net else "Пока нечего забирать"


# ---------------------------------------------------------------- бонусы и задания
def claim_daily(conn, uid: int, now: float) -> str:
    amt = eco.to_units(eco.DAILY_BONUS)
    today = msk_day(now)
    cur = conn.execute(
        "UPDATE users SET daily_date=?, balance=balance+? "
        "WHERE id=? AND (daily_date IS NULL OR daily_date<>?)", (today, amt, uid, today))
    if cur.rowcount != 1:
        raise GameError("Бонус уже получен сегодня")
    return f"+{fmt(amt)} {config.CURRENCY}"


def claim_task(conn, uid: int, task_id: str) -> str:
    task = eco.TASK_BY_ID.get(task_id)
    if not task:
        raise GameError("Задание не найдено")
    cur = conn.execute("INSERT OR IGNORE INTO task_done(user_id, task_id) VALUES(?,?)", (uid, task_id))
    if cur.rowcount != 1:
        raise GameError("Задание уже выполнено")
    amt = eco.to_units(task["reward"])
    conn.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
    return f"+{fmt(amt)} {config.CURRENCY}"


# ---------------------------------------------------------------- покупки
def _own_server(conn, uid: int, server_id: int):
    s = conn.execute("SELECT * FROM servers WHERE id=? AND user_id=?", (server_id, uid)).fetchone()
    if not s:
        raise GameError("Сервер не найден")
    return s


def quote(conn, uid: int, kind: str, target: int, now: float) -> dict:
    """Проверяет, можно ли купить, и считает цену в CRY и в Stars."""
    user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if kind == "buy":
        tier = eco.TIER_BY_ID.get(target)
        if not tier:
            raise GameError("Тариф не найден")
        qty = conn.execute("SELECT qty FROM stock WHERE tier=?", (target,)).fetchone()["qty"]
        if qty <= 0:
            raise GameError("Этот тариф закончился. Склад обновится в 12:00 по Москве")
        active = conn.execute("SELECT COUNT(*) AS c FROM servers WHERE user_id=? AND expires_at>?",
                              (uid, now)).fetchone()["c"]
        if active >= eco.MAX_SERVERS:
            raise GameError(f"Максимум {eco.MAX_SERVERS} серверов")
        price, title, desc = tier["price"], f"Аренда {tier['name']}", f"Сервер на {eco.RENTAL_DAYS} дней"
    elif kind == "renew":
        s = _own_server(conn, uid, target)
        tier = eco.TIER_BY_ID[s["tier"]]
        remaining = max(0.0, s["expires_at"] - now)
        if remaining + eco.RENTAL_DAYS * DAY > eco.MAX_RENTAL_DAYS * DAY + 1:
            raise GameError(f"Можно продлить максимум до {eco.MAX_RENTAL_DAYS} дней")
        price, title, desc = tier["price"], f"Продление {tier['name']}", f"+{eco.RENTAL_DAYS} дней аренды"
    elif kind == "upgrade":
        s = _own_server(conn, uid, target)
        if s["expires_at"] <= now:
            raise GameError("Аренда закончилась, сначала продлите сервер")
        cur_t = eco.TIER_BY_ID[s["tier"]]
        nxt = eco.TIER_BY_ID.get(s["tier"] + 1)
        if not nxt:
            raise GameError("Это максимальный тариф")
        price = nxt["price"] - cur_t["price"]
        title, desc = f"Апгрейд до {nxt['name']}", "Срок аренды остаётся прежним"
    elif kind == "fee":
        if user["fee_removed"]:
            raise GameError("Комиссия уже отключена")
        price, title, desc = eco.FEE_REMOVAL_PRICE, "Без комиссии", "Навсегда убрать комиссию с добычи"
    else:
        raise GameError("Неизвестная покупка")
    return {"price": eco.to_units(price), "stars": eco.stars_for(price), "title": title, "desc": desc}


def _reward_referrer_on_buy(conn, uid: int, via: str, now: float) -> None:
    if eco.REF_BUY_REQUIRES_STARS and via != "stars":
        return
    ref = conn.execute("SELECT referrer_id FROM users WHERE id=?", (uid,)).fetchone()["referrer_id"]
    if not ref:
        return
    amt = eco.to_units(eco.REF_BUY_REWARD)
    cur = conn.execute(  # UNIQUE(friend_id, kind) = награда ровно один раз за друга
        "INSERT OR IGNORE INTO ref_log(referrer_id, friend_id, kind, amount, created_at) VALUES(?,?,?,?,?)",
        (ref, uid, "buy", amt, now))
    if cur.rowcount == 1:
        conn.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, ref))


def apply(conn, uid: int, kind: str, target: int, via: str, now: float) -> str:
    """Выдаёт покупку (оплата уже прошла). via = 'cry' или 'stars'."""
    claim_internal(conn, uid, now)  # сначала забираем накопленное по старым условиям
    quote(conn, uid, kind, target, now)  # повторная проверка (склад, сроки)
    if kind == "buy":
        cur = conn.execute("UPDATE stock SET qty=qty-1 WHERE tier=? AND qty>0", (target,))
        if cur.rowcount != 1:
            raise GameError("Этот тариф закончился")
        conn.execute("INSERT INTO servers(user_id, tier, started_at, expires_at) VALUES(?,?,?,?)",
                     (uid, target, now, now + eco.RENTAL_DAYS * DAY))
        _reward_referrer_on_buy(conn, uid, via, now)
        return f"Сервер {eco.TIER_BY_ID[target]['name']} арендован"
    if kind == "renew":
        s = _own_server(conn, uid, target)
        if s["expires_at"] < now:
            conn.execute("UPDATE servers SET started_at=?, expires_at=? WHERE id=?",
                         (now, now + eco.RENTAL_DAYS * DAY, target))
        else:
            conn.execute("UPDATE servers SET expires_at=expires_at+? WHERE id=?",
                         (eco.RENTAL_DAYS * DAY, target))
        return f"Аренда продлена на {eco.RENTAL_DAYS} дней"
    if kind == "upgrade":
        conn.execute("UPDATE servers SET tier=tier+1 WHERE id=?", (target,))
        return "Сервер улучшен"
    conn.execute("UPDATE users SET fee_removed=1 WHERE id=?", (uid,))
    return "Комиссия отключена навсегда"


def pay_with_cry(conn, uid: int, kind: str, target: int, now: float) -> str:
    claim_internal(conn, uid, now)
    q = quote(conn, uid, kind, target, now)
    bal = conn.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()["balance"]
    if bal < q["price"]:
        raise GameError(f"Не хватает {config.CURRENCY}: нужно {fmt(q['price'])}")
    conn.execute("UPDATE users SET balance=balance-? WHERE id=?", (q["price"], uid))
    return apply(conn, uid, kind, target, "cry", now)


def process_payment(conn, user_id: int, payload: str, total: int, charge_id: str, now: float):
    """Обработка успешной оплаты Stars. Возвращает (status, сообщение).
    status: applied | duplicate | refund (нужно вернуть Stars)."""
    if conn.execute("SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)).fetchone():
        return "duplicate", None
    inv = conn.execute("SELECT * FROM invoices WHERE nonce=?", (payload,)).fetchone()
    if not inv or inv["user_id"] != user_id or inv["used"] or inv["stars"] != total:
        conn.execute("INSERT INTO payments(charge_id, user_id, payload, stars, status, created_at) "
                     "VALUES(?,?,?,?,?,?)", (charge_id, user_id, payload, total, "refunded", now))
        return "refund", "Платёж не распознан. Stars возвращены."
    conn.execute("UPDATE invoices SET used=1 WHERE nonce=?", (payload,))
    conn.execute("SAVEPOINT pay_apply")
    try:
        msg = apply(conn, user_id, inv["kind"], inv["target"], "stars", now)
        conn.execute("RELEASE pay_apply")
        status = "applied"
    except GameError as e:
        conn.execute("ROLLBACK TO pay_apply")
        conn.execute("RELEASE pay_apply")
        status, msg = "refund", f"Не удалось выдать покупку: {e}. Stars возвращаем."
    conn.execute("INSERT INTO payments(charge_id, user_id, payload, stars, status, created_at) "
                 "VALUES(?,?,?,?,?,?)",
                 (charge_id, user_id, payload, total, "applied" if status == "applied" else "refunded", now))
    return status, msg


# ---------------------------------------------------------------- состояние для интерфейса
def referral_link(uid: int) -> str:
    bot = config.BOT_USERNAME or "YOUR_BOT"
    if config.APP_SHORT_NAME:
        return f"https://t.me/{bot}/{config.APP_SHORT_NAME}?startapp=ref_{uid}"
    return f"https://t.me/{bot}?startapp=ref_{uid}"


def build_state(conn, uid: int, now: float) -> dict:
    u = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    servers = _servers(conn, uid, now)
    _, _, net = compute_pending(u, servers, now)
    fee_pct = 0 if u["fee_removed"] else eco.FEE_PERCENT
    keep = (100 - fee_pct) / 100

    rate_day = 0.0
    hashrate = 0
    out_servers = []
    for s in servers:
        tier = eco.TIER_BY_ID[s["tier"]]
        active = s["expires_at"] > now
        if active:
            rate_day += tier["daily_units"] * keep / eco.UNIT
            hashrate += tier["hashrate"]
        item = {"id": s["id"], "tier": tier["id"], "name": tier["name"], "hashrate": tier["hashrate"],
                "active": active, "seconds_left": max(0, int(s["expires_at"] - now)),
                "progress": max(0.0, min(1.0, (s["expires_at"] - now) / (eco.RENTAL_DAYS * DAY))),
                "renew": None, "upgrade": None}
        for k in ("renew", "upgrade"):
            try:
                q = quote(conn, uid, k, s["id"], now)
                item[k] = {"price": q["price"] / eco.UNIT, "stars": q["stars"]}
                if k == "upgrade":
                    item[k]["name"] = eco.TIER_BY_ID[s["tier"] + 1]["name"]
                    item[k]["hashrate"] = eco.TIER_BY_ID[s["tier"] + 1]["hashrate"]
            except GameError:
                pass
        out_servers.append(item)

    stock = {r["tier"]: r["qty"] for r in conn.execute("SELECT tier, qty FROM stock")}
    shop = [{"id": t["id"], "name": t["name"], "hashrate": t["hashrate"], "price": t["price"],
             "stars": eco.stars_for(t["price"]), "qty": stock.get(t["id"], 0),
             "per_day": t["daily_units"] * keep / eco.UNIT} for t in eco.TIERS]

    done = {r["task_id"] for r in conn.execute("SELECT task_id FROM task_done WHERE user_id=?", (uid,))}
    tasks = [{"id": t["id"], "title": t["title"], "reward": t["reward"], "url": t.get("url"),
              "done": t["id"] in done} for t in eco.TASKS]

    friends = conn.execute("SELECT COUNT(*) AS c FROM users WHERE referrer_id=?", (uid,)).fetchone()["c"]
    bought = conn.execute("SELECT COUNT(*) AS c FROM ref_log WHERE referrer_id=? AND kind='buy'",
                          (uid,)).fetchone()["c"]
    earned = conn.execute("SELECT COALESCE(SUM(amount),0) AS s FROM ref_log WHERE referrer_id=?",
                          (uid,)).fetchone()["s"]

    return {
        "currency": config.CURRENCY,
        "balance": u["balance"] / eco.UNIT,
        "pending": net / eco.UNIT,
        "rate_per_day": rate_day,
        "rate_per_sec": rate_day / 86400,
        "full_in": max(0, int(u["last_claim"] + eco.STORAGE_HOURS * 3600 - now)),
        "hashrate": hashrate,
        "fee_percent": fee_pct,
        "fee_removed": bool(u["fee_removed"]),
        "fee_offer": None if u["fee_removed"] else {
            "price": eco.FEE_REMOVAL_PRICE, "stars": eco.stars_for(eco.FEE_REMOVAL_PRICE)},
        "active_servers": sum(1 for s in out_servers if s["active"]),
        "servers": out_servers,
        "shop": shop,
        "next_refill_in": int(next_refill_ts(now) - now),
        "rental_days": eco.RENTAL_DAYS,
        "daily": {"reward": eco.DAILY_BONUS, "available": u["daily_date"] != msk_day(now)},
        "tasks": tasks,
        "referral": {"link": referral_link(uid), "friends": friends, "bought": bought,
                     "earned": earned / eco.UNIT, "join_reward": eco.REF_JOIN_REWARD,
                     "buy_reward": eco.REF_BUY_REWARD, "stars_only": eco.REF_BUY_REQUIRES_STARS},
    }
