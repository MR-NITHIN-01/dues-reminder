import queue
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import Database
from app.workers import ConsoleProvider, ProviderError, drain, scheduler_tick


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    main.app.state.db = Database(":memory:")
    clock = Clock(datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc))  # 3 Dec, 11:30 IST
    main.app.state.clock = clock
    c = TestClient(main.app, raise_server_exceptions=False)
    uid = c.post("/v1/users", json={"name": "Nithin", "phone": "+919876543210"}).json()["id"]
    c.headers.update({"X-User-Id": uid})
    return c, clock


def cook(**kw):
    body = {"category": "COOK", "payee_name": "Lakshmi", "amount": "8000", "due_day": 5}
    body.update(kw)
    return body


def test_create_and_list(env):
    c, _ = env
    r = c.post("/v1/schedules", json=cook())
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["kind"] == "SALARY" and s["amount"] == "8000.00" and s["version"] == 1
    assert len(c.get("/v1/schedules").json()["items"]) == 1
    dues = c.get("/v1/dues", params={"period": "2026-12"}).json()
    assert dues["items"][0]["due_date"] == "2026-12-05" and dues["total_pending"] == "8000.00"


@pytest.mark.parametrize("bad, field", [
    ({"amount": "-5"}, "amount"),
    ({"amount": "10.555"}, "amount"),
    ({"amount": "50000000"}, "amount"),
    ({"due_day": 32}, "due_day"),
    ({"category": "PLUMBER"}, "category"),
    ({"remind_days_before": [10]}, "remind_days_before"),
    ({"payee_name": "   "}, "payee_name"),
])
def test_validation_errors_are_clear(env, bad, field):
    c, _ = env
    r = c.post("/v1/schedules", json=cook(**bad))
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_FAILED"
    assert err["details"][0]["field"] == field


def test_duplicate_payee_rejected(env):
    c, _ = env
    c.post("/v1/schedules", json=cook())
    r = c.post("/v1/schedules", json=cook(payee_name="lakshmi"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "DUPLICATE"


def test_idempotency_key_prevents_double_create(env):
    c, _ = env
    h = {"Idempotency-Key": "abc-123"}
    a = c.post("/v1/schedules", json=cook(), headers=h).json()
    b = c.post("/v1/schedules", json=cook(), headers=h).json()
    assert a["id"] == b["id"]


def test_other_users_data_is_invisible(env):
    c, _ = env
    sid = c.post("/v1/schedules", json=cook()).json()["id"]
    other = c.post("/v1/users", json={"name": "X", "phone": "+919999999999"}).json()["id"]
    r = c.get(f"/v1/schedules/{sid}", headers={"X-User-Id": other})
    assert r.status_code == 404


def test_optimistic_locking(env):
    c, _ = env
    sid = c.post("/v1/schedules", json=cook()).json()["id"]
    assert c.patch(f"/v1/schedules/{sid}", json={"version": 1, "amount": "9000"}).status_code == 200
    r = c.patch(f"/v1/schedules/{sid}", json={"version": 1, "amount": "9500"})  # stale version
    assert r.status_code == 409 and r.json()["error"]["code"] == "VERSION_CONFLICT"


def test_end_to_end_reminders_fire_and_stop_after_paid(env):
    c, clock = env
    c.post("/v1/schedules", json=cook())                         # due 5 Dec, remind 3 days before + on the day
    q, p = queue.Queue(), ConsoleProvider()
    db = main.app.state.db

    clock.t = datetime(2026, 12, 5, 4, 1, tzinfo=timezone.utc)  # 5 Dec 09:31 IST (after the 9:00-9:29 send window)
    assert scheduler_tick(db, q, clock.t) == 1
    assert drain(db, p, q, clock.t) == {"SENT": 1}
    assert "Due today" in p.sent[0][2]

    cyc = c.get("/v1/dues", params={"period": "2026-12"}).json()["items"][0]["id"]
    assert c.post(f"/v1/dues/{cyc}/mark-paid").json()["status"] == "PAID"
    assert c.post(f"/v1/dues/{cyc}/mark-paid").status_code == 200  # double tap is fine

    clock.t += timedelta(days=5)                                  # overdue nudges would be due now
    assert scheduler_tick(db, q, clock.t) == 0                    # ...but were cancelled by mark-paid


def test_provider_failure_retries_then_dead_letters(env):
    c, clock = env
    c.post("/v1/schedules", json=cook())
    db, q = main.app.state.db, queue.Queue()

    class Down:
        def send(self, *a):
            raise ProviderError("SMS gateway timeout")

    t = datetime(2026, 12, 5, 4, 1, tzinfo=timezone.utc)
    outcomes = []
    for _ in range(5):
        scheduler_tick(db, q, t)
        outcomes += list(drain(db, Down(), q, t))
        t += timedelta(hours=1)
    assert outcomes == ["RETRY_SCHEDULED"] * 4 + ["FAILED_DLQ"]


def test_paused_schedule_does_not_notify_even_if_already_queued(env):
    c, _ = env
    sid = c.post("/v1/schedules", json=cook()).json()["id"]
    db, q = main.app.state.db, queue.Queue()
    t = datetime(2026, 12, 5, 4, 1, tzinfo=timezone.utc)
    scheduler_tick(db, q, t)                       # queued...
    c.post(f"/v1/schedules/{sid}/pause")           # ...then the user pauses
    assert drain(db, ConsoleProvider(), q, t) == {"CANCELLED_STALE": 1}


def test_one_message_per_user_when_several_payments_are_due(env):
    c, _ = env
    c.post("/v1/schedules", json=cook())
    c.post("/v1/schedules", json=cook(category="RENT", payee_name="Mr Rao", amount="32000"))
    db, q, p = main.app.state.db, queue.Queue(), ConsoleProvider()
    t = datetime(2026, 12, 5, 4, 1, tzinfo=timezone.utc)
    assert scheduler_tick(db, q, t) == 2          # two reminders claimed...
    assert drain(db, p, q, t) == {"SENT": 2}
    assert len(p.sent) == 1                       # ...but the user gets ONE message
    assert "2 payments need attention (Rs 40,000)" in p.sent[0][2]


def test_falls_back_to_next_channel_when_push_token_is_invalid(env):
    c, _ = env
    c.post("/v1/schedules", json=cook(channels=["PUSH", "SMS"]))
    db, q = main.app.state.db, queue.Queue()

    class PushBroken(ConsoleProvider):
        def send(self, channel, user, message):
            if channel == "PUSH":
                raise ProviderError("FCM: token not registered", retryable=False)
            super().send(channel, user, message)

    p = PushBroken()
    t = datetime(2026, 12, 5, 4, 1, tzinfo=timezone.utc)
    scheduler_tick(db, q, t)
    assert drain(db, p, q, t) == {"RETRY_SCHEDULED": 1}
    t += timedelta(minutes=5)
    scheduler_tick(db, q, t)
    assert drain(db, p, q, t) == {"SENT": 1}
    assert p.sent[0][0] == "SMS"
