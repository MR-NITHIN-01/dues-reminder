from datetime import date, datetime, timezone

from app import scheduling as S

TZ = "Asia/Kolkata"


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_due_day_31_clamps_to_end_of_february():
    assert S.due_date_for("2027-02", 31) == date(2027, 2, 28)
    assert S.due_date_for("2028-02", 31) == date(2028, 2, 29)  # leap year
    assert S.due_date_for("2026-12", 31) == date(2026, 12, 31)


def test_next_period_rolls_over_year():
    assert S.next_period("2026-12") == "2027-01"


def test_first_period_skips_to_next_month_if_due_date_passed():
    now = utc(2026, 12, 10, 6, 0)  # 10 Dec, IST
    assert S.first_period(now, TZ, 1) == "2027-01"
    assert S.first_period(now, TZ, 15) == "2026-12"


def test_reminders_fire_at_9am_local_converted_to_utc():
    plan = S.reminder_plan(date(2027, 1, 1), [3, 0], 9, TZ, utc(2026, 12, 1))
    kinds = [k for k, _ in plan]
    assert kinds == ["BEFORE", "DUE", "OVERDUE", "OVERDUE"]
    assert plan[0][1] == utc(2026, 12, 29, 3, 30)  # 09:00 IST = 03:30 UTC


def test_late_signup_on_due_day_gets_immediate_reminder():
    now = utc(2026, 12, 15, 10, 0)  # 15:30 IST on the due date, 9am already passed
    plan = S.reminder_plan(date(2026, 12, 15), [3, 0], 9, TZ, now)
    assert plan[0] == ("DUE", now)


def test_send_times_are_spread_across_users_but_stable_per_user():
    offsets = [S.send_offset_minutes(f"usr_{i}") for i in range(2000)]
    assert all(0 <= o < 30 for o in offsets)
    assert len(set(offsets)) == 30                                  # every minute in the window is used
    assert max(offsets.count(m) for m in range(30)) < 2000 / 30 * 1.5  # roughly even
    assert S.send_offset_minutes("usr_42") == S.send_offset_minutes("usr_42")  # same user, same minute
