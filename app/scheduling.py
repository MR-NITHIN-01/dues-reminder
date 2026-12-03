"""Pure date logic. No I/O, so it is easy to test and reason about.

Rules:
  * due_day 29/30/31 in a short month -> last day of that month (31 -> 28 Feb).
  * Reminders fire at the user's preferred LOCAL hour (default 09:00), converted to UTC.
    Storing UTC means the scheduler never thinks about timezones or DST.
  * Overdue nudges fire 1 and 3 days after the due date until the cycle is marked paid.
"""
import calendar
import zlib
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

OVERDUE_DAYS_AFTER = (1, 3)


def due_date_for(period: str, due_day: int) -> date:
    year, month = map(int, period.split("-"))
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last))


def next_period(period: str) -> str:
    year, month = map(int, period.split("-"))
    return f"{year + (month == 12)}-{(month % 12) + 1:02d}"


def local_today(now_utc: datetime, tz: str) -> date:
    return now_utc.astimezone(ZoneInfo(tz)).date()


def first_period(now_utc: datetime, tz: str, due_day: int) -> str:
    """The first month to track: this month if its due date hasn't passed, else next month."""
    today = local_today(now_utc, tz)
    period = f"{today.year}-{today.month:02d}"
    return period if due_date_for(period, due_day) >= today else next_period(period)


def to_utc(d: date, hour: int, tz: str) -> datetime:
    return datetime.combine(d, time(hour), tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)


def send_offset_minutes(user_id: str, window: int = 30) -> int:
    """Spread the 9 AM spike: each user gets a stable offset of 0..window-1 minutes.
    crc32 is deterministic across processes (Python's hash() is not)."""
    return zlib.crc32(user_id.encode()) % window if window else 0


def reminder_plan(due: date, days_before: list[int], hour: int, tz: str, now_utc: datetime,
                  offset_minutes: int = 0):
    """Return [(kind, fire_at_utc)] for one cycle, dropping times already in the past.

    offset_minutes shifts every send for this user by the same amount, so a user's reminders still
    fire together (and can be grouped into one message) while users as a whole are spread out.

    If a user adds a bill late (e.g. on the due date after 9am) every planned time is in
    the past; we then send one reminder right away so they still get told.
    """
    plan = []
    jitter = timedelta(minutes=offset_minutes)
    for d in sorted(set(days_before), reverse=True):
        plan.append(("DUE" if d == 0 else "BEFORE", to_utc(due - timedelta(days=d), hour, tz) + jitter))
    if 0 not in days_before:
        plan.append(("DUE", to_utc(due, hour, tz) + jitter))
    for d in OVERDUE_DAYS_AFTER:
        plan.append(("OVERDUE", to_utc(due + timedelta(days=d), hour, tz) + jitter))

    future = [(k, t) for k, t in plan if t > now_utc]
    has_pre_due = any(k != "OVERDUE" for k, _ in future)
    if not has_pre_due and due >= local_today(now_utc, tz):
        future.insert(0, ("DUE", now_utc))
    return future
