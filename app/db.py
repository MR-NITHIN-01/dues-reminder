"""Storage layer.

The prototype uses SQLite so it runs with zero setup. The schema and queries are
written to move straight to PostgreSQL (the production choice, see README):
  - money is stored as integer paise (never floats)
  - UNIQUE constraints enforce idempotency at the database level
  - the "claim" step uses a conditional UPDATE; in Postgres this becomes
    SELECT ... FOR UPDATE SKIP LOCKED so many scheduler workers can run in parallel.
"""
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    phone         TEXT NOT NULL UNIQUE,
    timezone      TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    remind_hour   INTEGER NOT NULL DEFAULT 9,          -- local hour to send reminders
    created_at    TEXT NOT NULL
);

-- One row per recurring obligation: "pay the cook Rs 8000 on the 1st".
CREATE TABLE IF NOT EXISTS payment_schedules (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES users(id),
    kind                TEXT NOT NULL CHECK (kind IN ('SALARY','BILL')),
    category            TEXT NOT NULL,
    payee_name          TEXT NOT NULL,
    amount_paise        INTEGER NOT NULL CHECK (amount_paise > 0),
    due_day             INTEGER NOT NULL CHECK (due_day BETWEEN 1 AND 31),
    remind_days_before  TEXT NOT NULL,                 -- JSON list, e.g. [3,0]
    channels            TEXT NOT NULL,                 -- JSON list, e.g. ["PUSH","WHATSAPP"]
    status              TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','PAUSED','DELETED')),
    version             INTEGER NOT NULL DEFAULT 1,    -- optimistic locking
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sched_user ON payment_schedules(user_id, status);

-- One row per schedule per month: "cook salary for 2026-12".
CREATE TABLE IF NOT EXISTS due_cycles (
    id            TEXT PRIMARY KEY,
    schedule_id   TEXT NOT NULL REFERENCES payment_schedules(id),
    user_id       TEXT NOT NULL,
    period        TEXT NOT NULL,                        -- 'YYYY-MM'
    due_date      TEXT NOT NULL,                        -- local date 'YYYY-MM-DD'
    amount_paise  INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','PAID','SKIPPED')),
    paid_at       TEXT,
    paid_amount_paise INTEGER,
    UNIQUE (schedule_id, period)                        -- materializer can re-run safely
);
CREATE INDEX IF NOT EXISTS ix_cycle_user_period ON due_cycles(user_id, period);

-- One row per notification we intend to send.
CREATE TABLE IF NOT EXISTS reminders (
    id          TEXT PRIMARY KEY,
    cycle_id    TEXT NOT NULL REFERENCES due_cycles(id),
    user_id     TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('BEFORE','DUE','OVERDUE')),
    fire_at     TEXT NOT NULL,                          -- UTC ISO-8601
    status      TEXT NOT NULL DEFAULT 'SCHEDULED'
                CHECK (status IN ('SCHEDULED','QUEUED','SENT','CANCELLED','FAILED')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
-- The scheduler's hot query. In Postgres: partial index WHERE status='SCHEDULED',
-- and the table is partitioned by month.
CREATE INDEX IF NOT EXISTS ix_rem_due ON reminders(status, fire_at);

-- Delivery log. UNIQUE(reminder_id) is the idempotency guard: a reminder is sent at most once.
CREATE TABLE IF NOT EXISTS notification_log (
    reminder_id  TEXT PRIMARY KEY,
    channel      TEXT NOT NULL,
    message      TEXT NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('SENDING','SENT')),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    user_id     TEXT NOT NULL,
    key         TEXT NOT NULL,
    response    TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
"""


class Database:
    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()

    def tx(self):
        return _Tx(self)

    def q(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql, params=()):
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def x(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params)


class _Tx:
    def __init__(self, db: Database):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, *_):
        try:
            self.db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db.lock.release()
        return False
