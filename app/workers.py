"""Scheduling + delivery.

    [reminders table] --(1) scheduler tick, every minute--> [queue] --(2) notifier workers--> Push/WhatsApp/SMS

(1) Scheduler: claims reminders whose fire_at <= now, flips them SCHEDULED -> QUEUED, and enqueues
    ONE MESSAGE PER USER (all of that user's due reminders). The claim is a conditional UPDATE, so two
    scheduler instances can never claim the same row.
    Postgres version:  SELECT id, user_id FROM reminders WHERE status='SCHEDULED' AND fire_at<=now()
                       ORDER BY fire_at LIMIT 1000 FOR UPDATE SKIP LOCKED
(2) Notifier: for each user group it
      a. re-checks every reminder is still valid (user may have paid/paused after it was queued),
      b. writes a delivery-log row per reminder first (idempotency guard),
      c. sends ONE combined message ("2 payments due today: ..."),
      d. on failure retries with exponential backoff and falls back to the user's next channel
         (e.g. PUSH -> WHATSAPP -> SMS); after MAX_ATTEMPTS the reminders go to FAILED (dead letter).
"""
import json
import queue
from datetime import datetime, timedelta

from .db import Database
from .services import _iso

MAX_ATTEMPTS = 5
ATTEMPTS_PER_CHANNEL = 2        # after 2 failures on one channel, move to the next one
BASE_BACKOFF_SECONDS = 30
LABELS = {"COOK": "cook", "CLEANER": "cleaner", "DRIVER": "driver", "DOG_WALKER": "dog walker",
          "RENT": "rent", "ELECTRICITY": "electricity bill"}


class ProviderError(Exception):
    """retryable=False means "this channel won't work for this user" (e.g. invalid push token),
    so we skip straight to the next channel instead of retrying the same one."""
    def __init__(self, msg, retryable=True):
        super().__init__(msg)
        self.retryable = retryable


class ConsoleProvider:
    """Stands in for FCM / WhatsApp Business API / MSG91 / SES."""
    def __init__(self):
        self.sent = []

    def send(self, channel, user, message):
        self.sent.append((channel, user["phone"], message))
        print(f"  -> [{channel}] {user['phone']}: " + message.replace("\n", "\n     "))


def scheduler_tick(db: Database, q: queue.Queue, now: datetime, batch: int = 1000) -> int:
    """Returns how many reminders were claimed. Enqueues one list of reminder ids per user."""
    rows = db.q("""SELECT id, user_id FROM reminders WHERE status='SCHEDULED' AND fire_at<=?
                   ORDER BY fire_at LIMIT ?""", (_iso(now), batch))
    groups: dict[str, list[str]] = {}
    for r in rows:
        if db.x("UPDATE reminders SET status='QUEUED' WHERE id=? AND status='SCHEDULED'", (r["id"],)).rowcount:
            groups.setdefault(r["user_id"], []).append(r["id"])
    for ids in groups.values():
        q.put(ids)
    return sum(len(ids) for ids in groups.values())


def _line(row) -> str:
    amt = f"Rs {row['amount_paise'] / 100:,.0f}"
    what = LABELS.get(row["category"], row["category"].lower())
    who = f"{row['payee_name']} ({what})" if row["kind_s"] == "SALARY" else what
    due = datetime.fromisoformat(row["due_date"]).strftime("%d %b")
    if row["kind"] == "OVERDUE":
        return f"Overdue: {amt} for {who} was due on {due}."
    if row["kind"] == "DUE":
        return f"Due today: {amt} for {who}."
    return f"Reminder: {amt} for {who} is due on {due}."


def build_message(rows) -> str:
    if len(rows) == 1:
        return _line(rows[0]) + (" Tap 'Paid' once done." if rows[0]["kind"] == "OVERDUE" else "")
    total = sum(r["amount_paise"] for r in rows) / 100
    return f"{len(rows)} payments need attention (Rs {total:,.0f}):\n" + "\n".join("- " + _line(r) for r in rows)


def _channels(rows) -> list[str]:
    seen = []
    for r in rows:
        for c in json.loads(r["channels"]):
            if c not in seen:
                seen.append(c)
    return seen


def _load(db, reminder_id):
    return db.one("""SELECT r.*, c.status AS cycle_status, c.due_date, c.amount_paise,
                            s.status AS sched_status, s.category, s.payee_name, s.kind AS kind_s, s.channels,
                            u.phone, u.name
                     FROM reminders r JOIN due_cycles c ON c.id=r.cycle_id
                     JOIN payment_schedules s ON s.id=c.schedule_id JOIN users u ON u.id=r.user_id
                     WHERE r.id=?""", (reminder_id,))


def process_group(db: Database, provider, reminder_ids: list[str], now: datetime) -> list[str]:
    """Handle one user's batch. Returns one outcome per reminder."""
    outcomes, live = [], []
    for rid in reminder_ids:
        row = _load(db, rid)
        if row is None or row["status"] != "QUEUED":
            outcomes.append("SKIPPED_NOT_QUEUED")
        elif row["cycle_status"] != "PENDING" or row["sched_status"] != "ACTIVE":
            # Stale: user paid / paused / deleted after this was queued.
            db.x("UPDATE reminders SET status='CANCELLED' WHERE id=?", (rid,))
            outcomes.append("CANCELLED_STALE")
        else:
            live.append(row)
    if not live:
        return outcomes

    channels = _channels(live)
    attempts = max(r["attempts"] for r in live)
    channel = channels[min(attempts // ATTEMPTS_PER_CHANNEL, len(channels) - 1)]

    # Idempotency guard: one log row per reminder. If it already exists, a previous worker got this
    # far (e.g. crashed after sending). We don't resend: a missed duplicate beats double-spamming.
    to_send = []
    for row in live:
        if db.x("INSERT OR IGNORE INTO notification_log VALUES (?,?,?,'SENDING',?)",
                (row["id"], channel, "", _iso(now))).rowcount:
            to_send.append(row)
        else:
            db.x("UPDATE reminders SET status='SENT' WHERE id=?", (row["id"],))
            outcomes.append("DUPLICATE_SUPPRESSED")
    if not to_send:
        return outcomes

    msg = build_message(to_send)
    ids = [r["id"] for r in to_send]
    marks = ",".join("?" * len(ids))
    try:
        provider.send(channel, dict(to_send[0]), msg)
    except ProviderError as e:
        db.x(f"DELETE FROM notification_log WHERE reminder_id IN ({marks})", ids)
        attempts += 1
        if not e.retryable:  # this channel is dead for this user: jump to the next channel
            attempts = (attempts + ATTEMPTS_PER_CHANNEL - 1) // ATTEMPTS_PER_CHANNEL * ATTEMPTS_PER_CHANNEL
        no_channel_left = not e.retryable and attempts // ATTEMPTS_PER_CHANNEL >= len(channels)
        if attempts >= MAX_ATTEMPTS or no_channel_left:
            db.x(f"UPDATE reminders SET status='FAILED', attempts=?, last_error=? WHERE id IN ({marks})",
                 [attempts, f"{channel}: {e}", *ids])
            return outcomes + ["FAILED_DLQ"] * len(ids)  # alert on-call; DLQ is reviewed / replayed
        retry_at = now + timedelta(seconds=BASE_BACKOFF_SECONDS * 2 ** (attempts - 1))
        db.x(f"UPDATE reminders SET status='SCHEDULED', attempts=?, last_error=?, fire_at=? WHERE id IN ({marks})",
             [attempts, f"{channel}: {e}", _iso(retry_at), *ids])
        return outcomes + ["RETRY_SCHEDULED"] * len(ids)

    db.x(f"UPDATE notification_log SET state='SENT', message=? WHERE reminder_id IN ({marks})", [msg, *ids])
    db.x(f"UPDATE reminders SET status='SENT', attempts=attempts+1 WHERE id IN ({marks})", ids)
    return outcomes + ["SENT"] * len(ids)


def drain(db, provider, q: queue.Queue, now: datetime) -> dict:
    results = {}
    while not q.empty():
        for r in process_group(db, provider, q.get(), now):
            results[r] = results.get(r, 0) + 1
    return results


def requeue_stuck(db, now: datetime, older_than_minutes: int = 10) -> int:
    """Reconciliation: if a worker died after claiming, put the reminder back.
    (In production, claimed_at is stored; here fire_at is used as the proxy.)"""
    cutoff = _iso(now - timedelta(minutes=older_than_minutes))
    return db.x("UPDATE reminders SET status='SCHEDULED' WHERE status='QUEUED' AND fire_at<?",
                (cutoff,)).rowcount
