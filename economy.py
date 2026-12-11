"""Все числа игры в одном месте. Меняйте здесь, остальной код трогать не нужно."""
import hashlib
import math

UNIT = 1_000_000  # баланс хранится целыми "микро-единицами", чтобы не было ошибок float


def to_units(x: float) -> int:
    return int(round(x * UNIT))


# --- аренда ---
RENTAL_DAYS = 30          # срок одной аренды
MAX_RENTAL_DAYS = 90      # максимум, на сколько можно накопить аренду продлениями
MAX_SERVERS = 20          # максимум активных серверов у игрока
STORAGE_HOURS = 24        # сколько часов добыча копится до Claim
FEE_PERCENT = 15          # комиссия с добычи
FEE_REMOVAL_PRICE = 30.0  # цена навсегда убрать комиссию (в CRY)
OUTPUT_VARIATION = 0.15   # добыча в каждый час гуляет на +-15%
STOCK_REFILL_HOUR_MSK = 12

# --- доходность ---
# Валюта НЕ выводится, поэтому доход за 30 дней ~ цене сервера (с учётом комиссии чуть меньше).
# Рост баланса идёт за счёт заданий и рефералов. Хотите щедрее, увеличьте YIELD_RATIO.
YIELD_RATIO = 1.1

# --- Stars ---
STARS_PER_CRY = 50        # 1 CRY = 50 Stars. 4 CRY сервер стоит 200 Stars

# --- бонусы ---
DAILY_BONUS = 0.01
REF_JOIN_REWARD = 0.15       # пригласившему: друг зашёл по ссылке
REF_BUY_REWARD = 1.0         # пригласившему: друг купил сервер
REF_JOIN_DAILY_CAP = 30      # максимум наград "друг зашёл" в сутки на одного игрока
REF_BUY_REQUIRES_STARS = True  # награда +1 только если друг заплатил Stars (защита от накрутки)

# --- задания на подписку ---
# Бот должен быть администратором канала, иначе проверка подписки не сработает.
TASKS = [
    # {"id": "sub_main", "title": "Подписаться на наш канал", "reward": 0.1,
    #  "chat": "@your_channel", "url": "https://t.me/your_channel"},
]
TASK_BY_ID = {t["id"]: t for t in TASKS}

# --- тарифы ---
_RAW_TIERS = [
    # id, название, GH/s, цена CRY, склад в день
    (1, "1 vCPU / 1 GB RAM", 463, 4.0, 197),
    (2, "1 vCPU / 2 GB RAM", 670, 5.5, 148),
    (3, "2 vCPU / 4 GB RAM", 1286, 10.0, 119),
    (4, "4 vCPU / 6 GB RAM", 2315, 16.0, 100),
    (5, "6 vCPU / 8 GB RAM", 3395, 22.0, 80),
]


def stars_for(price: float) -> int:
    return max(1, math.ceil(price * STARS_PER_CRY - 1e-9))


TIERS = []
for _id, _name, _hr, _price, _stock in _RAW_TIERS:
    TIERS.append({
        "id": _id, "name": _name, "hashrate": _hr, "price": _price, "stock": _stock,
        "daily_units": to_units(_price * YIELD_RATIO / RENTAL_DAYS),
    })
TIER_BY_ID = {t["id"]: t for t in TIERS}


def hour_factor(server_id: int, hour_idx: int) -> float:
    """Случайный (но воспроизводимый) множитель добычи на конкретный час."""
    d = hashlib.sha256(f"{server_id}:{hour_idx}".encode()).digest()
    r = int.from_bytes(d[:4], "big") / 0xFFFFFFFF
    return 1 - OUTPUT_VARIATION + 2 * OUTPUT_VARIATION * r


def accrue(daily_units: int, server_id: int, t0: float, t1: float) -> int:
    """Сколько сервер намайнил (до комиссии) между t0 и t1."""
    total = 0.0
    t = t0
    while t < t1:
        hour_idx = int(t // 3600)
        seg_end = min(t1, (hour_idx + 1) * 3600)
        total += daily_units / 86400 * (seg_end - t) * hour_factor(server_id, hour_idx)
        t = seg_end
    return int(total)
