"""Simulates one household over ~5 weeks with a fake clock.

    python demo.py

Shows: CRUD via the real API, the daily materializer creating next month's dues,
the scheduler firing reminders at 9am IST, mark-paid stopping further nudges,
and overdue nudges for an unpaid bill.
"""
import queue
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import main
from app.services import materialize_upcoming
from app.workers import ConsoleProvider, drain, scheduler_tick

clock_t = [datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)]
main.app.state.clock = lambda: clock_t[0]
api = TestClient(main.app)
db = main.app.state.db

uid = api.post("/v1/users", json={"name": "Nithin", "phone": "+919876543210"}).json()["id"]
api.headers["X-User-Id"] = uid

household = [
    ("COOK", "Lakshmi", "8000", 1), ("CLEANER", "Ravi", "4500", 1),
    ("DRIVER", "Suresh", "18000", 5), ("DOG_WALKER", "Aman", "3000", 7),
    ("RENT", "Landlord - Mr. Rao", "32000", 5), ("ELECTRICITY", "BESCOM", "2400", 20),
]
for cat, name, amt, day in household:
    api.post("/v1/schedules", json={"category": cat, "payee_name": name, "amount": amt, "due_day": day})

print("Dues for Dec 2026:", api.get("/v1/dues", params={"period": "2026-12"}).json()["total_pending"])

q, provider = queue.Queue(), ConsoleProvider()
end = datetime(2027, 1, 10, tzinfo=timezone.utc)
while clock_t[0] < end:
    t = clock_t[0]
    if t.hour == 18 and t.minute == 30:
        materialize_upcoming(db, t)                       # daily job at 00:00 IST
    if scheduler_tick(db, q, t):                          # every minute in production; every 15 min here to keep the demo fast
        print(f"\n{(t + timedelta(hours=5, minutes=30)):%a %d %b %H:%M IST}")
        drain(db, provider, q, t)
    # The user pays everything except electricity a day after each due date.
    for d in api.get("/v1/dues", params={"period": f"{t:%Y-%m}"}).json()["items"]:
        if d["status"] == "PENDING" and d["category"] != "ELECTRICITY" and d["due_date"] < f"{t:%Y-%m-%d}":
            api.post(f"/v1/dues/{d['id']}/mark-paid")
            print(f"  (user marked {d['payee_name']} as paid)")
    clock_t[0] = t + timedelta(minutes=15)

print(f"\nTotal notifications sent: {len(provider.sent)}")
