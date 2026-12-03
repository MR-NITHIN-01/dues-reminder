"""Business logic. The API layer stays thin; every rule lives here."""
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from . import scheduling as S
from .db import Database
from .schemas import CATEGORY_KIND, ScheduleCreate, ScheduleUpdate

MAX_SCHEDULES_PER_USER = 50  # abuse guard; a household needs far fewer
SEND_WINDOW_MINUTES = 30     # 9:00 sends are spread over 9:00-9:29 per user


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        self.status, self.code, self.message, self.field = status, code, message, field


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def paise(amount: Decimal) -> int:
    return int(amount * 100)


# ---------- users ----------

def create_user(db: Database, data, now: datetime):
    if db.one("SELECT 1 FROM users WHERE phone=?", (data.phone,)):
        raise AppError(409, "PHONE_TAKEN", "A user with this phone already exists", "phone")
    uid = _id("usr")
    db.x("INSERT INTO users VALUES (?,?,?,?,?,?)",
         (uid, data.name, data.phone, data.timezone, data.remind_hour, _iso(now)))
    return get_user(db, uid)


def get_user(db: Database, uid: str):
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        raise AppError(401, "UNAUTHENTICATED", "Unknown user")
    return dict(u)


# ---------- schedules (CRUD) ----------

def _schedule_out(row):
    d = dict(row)
    d["amount"] = f"{d.pop('amount_paise') / 100:.2f}"
    d["remind_days_before"] = json.loads(d["remind_days_before"])
    d["channels"] = json.loads(d["channels"])
    return d


def _owned_schedule(db, user_id, sid):
    # Always scope by user_id. Someone else's id returns 404, not 403, so ids can't be probed.
    row = db.one("SELECT * FROM payment_schedules WHERE id=? AND user_id=? AND status!='DELETED'",
                 (sid, user_id))
    if not row:
        raise AppError(404, "NOT_FOUND", "Payment schedule not found")
    return row


def create_schedule(db: Database, user, data: ScheduleCreate, now: datetime):
    count = db.one("SELECT COUNT(*) c FROM payment_schedules WHERE user_id=? AND status!='DELETED'",
                   (user["id"],))["c"]
    if count >= MAX_SCHEDULES_PER_USER:
        raise AppError(422, "LIMIT_REACHED", f"Max {MAX_SCHEDULES_PER_USER} schedules per user")
    dup = db.one("""SELECT id FROM payment_schedules WHERE user_id=? AND category=?
                    AND lower(payee_name)=lower(?) AND status!='DELETED'""",
                 (user["id"], data.category.value, data.payee_name))
    if dup:
        raise AppError(409, "DUPLICATE", f"You already track this payee ({dup['id']})", "payee_name")

    sid = _id("sch")
    with db.tx():
        db.x("""INSERT INTO payment_schedules (id,user_id,kind,category,payee_name,amount_paise,due_day,
                remind_days_before,channels,status,version,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'ACTIVE',1,?,?)""",
             (sid, user["id"], CATEGORY_KIND[data.category].value, data.category.value, data.payee_name,
              paise(data.amount), data.due_day, json.dumps(data.remind_days_before),
              json.dumps([c.value for c in data.channels]), _iso(now), _iso(now)))
        sched = db.one("SELECT * FROM payment_schedules WHERE id=?", (sid,))
        _materialize(db, user, sched, S.first_period(now, user["timezone"], data.due_day), now)
    return _schedule_out(db.one("SELECT * FROM payment_schedules WHERE id=?", (sid,)))


def list_schedules(db, user_id, category=None, limit=20, cursor=None):
    sql = "SELECT * FROM payment_schedules WHERE user_id=? AND status!='DELETED'"
    params = [user_id]
    if category:
        sql += " AND category=?"
        params.append(category)
    if cursor:  # keyset pagination: stable and O(limit) even for big lists
        sql += " AND id>?"
        params.append(cursor)
    sql += " ORDER BY id LIMIT ?"
    params.append(limit + 1)
    rows = db.q(sql, params)
    items = [_schedule_out(r) for r in rows[:limit]]
    return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}


def get_schedule(db, user_id, sid):
    return _schedule_out(_owned_schedule(db, user_id, sid))


def update_schedule(db, user, sid, data: ScheduleUpdate, now):
    with db.tx():
        cur = _owned_schedule(db, user["id"], sid)
        changes = data.model_dump(exclude_unset=True, exclude={"version"})
        cols = {}
        if "payee_name" in changes: cols["payee_name"] = changes["payee_name"].strip()
        if "amount" in changes: cols["amount_paise"] = paise(changes["amount"])
        if "due_day" in changes: cols["due_day"] = changes["due_day"]
        if "remind_days_before" in changes: cols["remind_days_before"] = json.dumps(changes["remind_days_before"])
        if "channels" in changes: cols["channels"] = json.dumps([c.value for c in changes["channels"]])
        sets = ", ".join(f"{k}=?" for k in cols)
        # Optimistic lock: the UPDATE only matches if nobody changed the row since the client read it.
        res = db.x(f"UPDATE payment_schedules SET {sets}, version=version+1, updated_at=? "
                   f"WHERE id=? AND version=?", (*cols.values(), _iso(now), sid, data.version))
        if res.rowcount == 0:
            raise AppError(409, "VERSION_CONFLICT",
                           f"Schedule changed since you loaded it (current version {cur['version']}). Reload and retry.")
        if cur["status"] == "ACTIVE":
            _replan_open_cycles(db, user, db.one("SELECT * FROM payment_schedules WHERE id=?", (sid,)), now)
    return get_schedule(db, user["id"], sid)


def set_status(db, user, sid, new_status, now):
    with db.tx():
        cur = _owned_schedule(db, user["id"], sid)
        if cur["status"] == new_status:  # idempotent: pausing twice is fine
            return _schedule_out(cur)
        db.x("UPDATE payment_schedules SET status=?, version=version+1, updated_at=? WHERE id=?",
             (new_status, _iso(now), sid))
        sched = db.one("SELECT * FROM payment_schedules WHERE id=?", (sid,))
        if new_status == "ACTIVE":
            _replan_open_cycles(db, user, sched, now)
            _materialize(db, user, sched, S.first_period(now, user["timezone"], sched["due_day"]), now)
        else:  # PAUSED or DELETED: stop all future reminders
            _cancel_future(db, sid)
    return _schedule_out(sched)


# ---------- cycles & reminders ----------

def _cancel_future(db, sid):
    db.x("""UPDATE reminders SET status='CANCELLED' WHERE status='SCHEDULED'
            AND cycle_id IN (SELECT id FROM due_cycles WHERE schedule_id=?)""", (sid,))


def _plan_reminders(db, user, sched, cycle_id, due, now):
    offset = S.send_offset_minutes(user["id"], SEND_WINDOW_MINUTES)
    for kind, fire_at in S.reminder_plan(due, json.loads(sched["remind_days_before"]),
                                         user["remind_hour"], user["timezone"], now, offset):
        db.x("INSERT INTO reminders (id,cycle_id,user_id,kind,fire_at) VALUES (?,?,?,?,?)",
             (_id("rem"), cycle_id, user["id"], kind, _iso(fire_at)))


def _materialize(db, user, sched, period, now):
    """Create the cycle for `period` and its reminders. Safe to call repeatedly."""
    due = S.due_date_for(period, sched["due_day"])
    cid = _id("cyc")
    res = db.x("""INSERT OR IGNORE INTO due_cycles (id,schedule_id,user_id,period,due_date,amount_paise)
                  VALUES (?,?,?,?,?,?)""",
               (cid, sched["id"], user["id"], period, due.isoformat(), sched["amount_paise"]))
    if res.rowcount == 1:
        _plan_reminders(db, user, sched, cid, due, now)


def _replan_open_cycles(db, user, sched, now):
    """After an edit or resume: rebuild reminders for unpaid cycles not yet past due."""
    today = S.local_today(now, user["timezone"]).isoformat()
    for c in db.q("SELECT * FROM due_cycles WHERE schedule_id=? AND status='PENDING'", (sched["id"],)):
        if c["due_date"] < today:
            continue  # already overdue before the edit: keep its overdue nudges as they are
        db.x("UPDATE reminders SET status='CANCELLED' WHERE cycle_id=? AND status='SCHEDULED'", (c["id"],))
        due = S.due_date_for(c["period"], sched["due_day"])
        db.x("UPDATE due_cycles SET due_date=?, amount_paise=? WHERE id=?",
             (due.isoformat(), sched["amount_paise"], c["id"]))
        _plan_reminders(db, user, sched, c["id"], due, now)


def materialize_upcoming(db, now, batch=1000):
    """Daily job: make sure every active schedule has its next month's cycle ready.
    In production this runs per shard / user-id range, in batches, and is idempotent."""
    created, last = 0, ""
    while True:
        rows = db.q("""SELECT s.*, u.timezone, u.remind_hour FROM payment_schedules s
                       JOIN users u ON u.id=s.user_id
                       WHERE s.status='ACTIVE' AND s.id>? ORDER BY s.id LIMIT ?""", (last, batch))
        if not rows:
            return created
        for s in rows:
            user = {"id": s["user_id"], "timezone": s["timezone"], "remind_hour": s["remind_hour"]}
            latest = db.one("SELECT MAX(period) p FROM due_cycles WHERE schedule_id=?", (s["id"],))["p"]
            period = S.next_period(latest) if latest else S.first_period(now, s["timezone"], s["due_day"])
            # only create a cycle when its due date is within the next ~35 days
            if (S.due_date_for(period, s["due_day"]) - S.local_today(now, s["timezone"])).days <= 35:
                with db.tx():
                    before = db.one("SELECT COUNT(*) c FROM due_cycles WHERE schedule_id=?", (s["id"],))["c"]
                    _materialize(db, user, s, period, now)
                    created += db.one("SELECT COUNT(*) c FROM due_cycles WHERE schedule_id=?", (s["id"],))["c"] - before
            last = s["id"]


def list_dues(db, user_id, period):
    rows = db.q("""SELECT c.*, s.category, s.payee_name, s.kind FROM due_cycles c
                   JOIN payment_schedules s ON s.id=c.schedule_id
                   WHERE c.user_id=? AND c.period=? AND s.status!='DELETED' ORDER BY c.due_date""",
                (user_id, period))
    out = []
    for r in rows:
        d = dict(r)
        d["amount"] = f"{d.pop('amount_paise') / 100:.2f}"
        p = d.pop("paid_amount_paise")
        d["amount_paid"] = None if p is None else f"{p / 100:.2f}"
        out.append(d)
    total = sum(Decimal(d["amount"]) for d in out if d["status"] == "PENDING")
    return {"period": period, "items": out, "total_pending": f"{total:.2f}"}


def mark_paid(db, user, cycle_id, amount_paid, now):
    with db.tx():
        c = db.one("SELECT * FROM due_cycles WHERE id=? AND user_id=?", (cycle_id, user["id"]))
        if not c:
            raise AppError(404, "NOT_FOUND", "Due not found")
        if c["status"] == "PAID":
            return dict(c)  # idempotent: a double tap on "Paid" is not an error
        if c["status"] == "SKIPPED":
            raise AppError(409, "INVALID_STATE", "This due was skipped; it can't be marked paid")
        db.x("UPDATE due_cycles SET status='PAID', paid_at=?, paid_amount_paise=? WHERE id=?",
             (_iso(now), paise(amount_paid) if amount_paid else c["amount_paise"], cycle_id))
        # Paid means no more nagging: cancel this cycle's remaining reminders.
        db.x("UPDATE reminders SET status='CANCELLED' WHERE cycle_id=? AND status='SCHEDULED'", (cycle_id,))
    return dict(db.one("SELECT * FROM due_cycles WHERE id=?", (cycle_id,)))


def list_reminders(db, user_id, status=None):
    sql, p = "SELECT * FROM reminders WHERE user_id=?", [user_id]
    if status:
        sql += " AND status=?"
        p.append(status)
    return [dict(r) for r in db.q(sql + " ORDER BY fire_at", p)]
