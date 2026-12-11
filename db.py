import os
import sqlite3
import threading
from contextlib import contextmanager

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  username TEXT, first_name TEXT,
  balance INTEGER NOT NULL DEFAULT 0,
  last_claim REAL NOT NULL,
  fee_removed INTEGER NOT NULL DEFAULT 0,
  referrer_id INTEGER,
  daily_date TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS servers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, tier INTEGER NOT NULL,
  started_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_servers_user ON servers(user_id);
CREATE TABLE IF NOT EXISTS stock(
  tier INTEGER PRIMARY KEY, qty INTEGER NOT NULL, refill_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices(
  nonce TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
  target INTEGER NOT NULL, stars INTEGER NOT NULL,
  used INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS payments(
  charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, payload TEXT,
  stars INTEGER NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_done(
  user_id INTEGER NOT NULL, task_id TEXT NOT NULL, PRIMARY KEY(user_id, task_id)
);
CREATE TABLE IF NOT EXISTS ref_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  referrer_id INTEGER NOT NULL, friend_id INTEGER NOT NULL,
  kind TEXT NOT NULL, amount INTEGER NOT NULL, created_at REAL NOT NULL,
  UNIQUE(friend_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_ref_referrer ON ref_log(referrer_id);
"""

_lock = threading.RLock()
_conn = None


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        folder = os.path.dirname(config.DB_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        c = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=5000")
        c.executescript(SCHEMA)
        _conn = c
    return _conn


@contextmanager
def tx():
    """Транзакция: либо всё применилось, либо ничего."""
    conn = get_conn()
    with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
