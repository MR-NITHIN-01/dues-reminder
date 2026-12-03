# Dues Reminder: monthly salary and bill reminders for 1M users

**Problem:** remind a household to pay its cook, cleaner, driver and dog-walker, plus rent and electricity, every month. Design it for 1 million users.

This repo has two parts:
1. **The design** (this README): CRUD, APIs, services, scheduling, validation and error handling.
2. **A working prototype** (FastAPI + SQL): the same design in about 900 lines of Python, with 23 tests and a demo that simulates five weeks of reminders. It includes the scaling pieces: spreading the 9 AM burst, one message per user, and channel fallback.

```bash
pip install -r requirements.txt
python demo.py              # simulates Dec 3 -> Jan 10 for one household, prints every reminder
pytest -q                   # 23 tests: validation, idempotency, locking, scheduling, retries, fallback
uvicorn app.main:app        # real API at http://localhost:8000/docs (Swagger)
```

---

## 1. First, the key observation: what does "1M users" actually stress?

| | Estimate | What it means |
|---|---|---|
| Users | 1M | |
| Recurring payments | ~5 per user → **5M schedules** | Small. Fits on one Postgres instance. |
| Notifications | ~3 per payment per month → **~15M/month** (~500k/day) | Moderate on average. |
| API traffic | ~10% DAU × ~10 calls → ~20 req/s average, a few hundred req/s at peak | Light. CRUD is not the hard part. |
| **The real peak** | Salaries and rent bunch up on the **1st–5th at 9:00 AM**, and almost all users are in one timezone (IST) | **2–3M notifications want to go out in the same minute.** |
| Storage | Schedules ~1.5 GB; cycles + reminders ~40 GB/year | Partition by month, archive anything older than 12 months to S3. |

**So the design is about a bursty, time-triggered fan-out that must be reliable** (never miss a reminder, never spam twice, stop as soon as the user pays). The CRUD side is a normal, well-indexed relational app.

---

## 2. Data model

I split "the rule" from "this month's instance" from "each notification". This split is what makes editing, pausing and mark-paid simple.

```
users              id, name, phone, timezone, remind_hour (default 9)
  │
  └── payment_schedules   ← the recurring RULE. CRUD happens here.
        id, user_id, kind (SALARY|BILL), category (COOK|CLEANER|DRIVER|DOG_WALKER|RENT|ELECTRICITY),
        payee_name, amount_paise, due_day (1-31), remind_days_before [3,0], channels,
        status (ACTIVE|PAUSED|DELETED), version
          │
          └── due_cycles      ← one per schedule per MONTH: "cook salary, Dec 2026"
                id, period 'YYYY-MM', due_date, amount_paise, status (PENDING|PAID|SKIPPED)
                UNIQUE(schedule_id, period)
                  │
                  └── reminders   ← one per notification to send
                        id, kind (BEFORE|DUE|OVERDUE), fire_at (UTC), status, attempts
                        status: SCHEDULED → QUEUED → SENT | CANCELLED | FAILED
```

Why it's shaped this way:
- **Money is stored as integer paise**, never as a float.
- **`fire_at` is stored in UTC.** Timezone and DST maths happen once, when the reminder is created, so the scheduler only compares timestamps.
- **`due_cycles` gives payment history** ("did I pay the driver in October?") and a place to record "paid" for each month.
- **Electricity bills change every month,** so each cycle has its own `amount` and can override the schedule's default.

---

## 3. CRUD operations

| Operation | What happens | Scale and safety notes |
|---|---|---|
| **Create** schedule | Validate → insert schedule → create the first cycle and its reminders, **in one transaction** | `Idempotency-Key` header, so a retried request on a flaky mobile network doesn't create the cook twice |
| **Read** | List schedules (cursor pagination), and `GET /dues?period=2026-12` for the monthly dashboard | Indexed on `(user_id, status)` and `(user_id, period)`. The dashboard is cached in Redis per user per month and invalidated on write. Heavy reads go to a read replica. |
| **Update** | PATCH with a `version` field → **optimistic locking** (`UPDATE … WHERE version = ?`) → rebuild this month's unsent reminders | If phone and web edit at the same time, the second edit gets `409 VERSION_CONFLICT` instead of silently overwriting the first |
| **Delete** | **Soft delete** (`status = DELETED`) + cancel future reminders | Payment history stays, and an undo is possible. Hard delete only for account deletion (data-privacy requests). |
| Pause / Resume | Status change + cancel or rebuild reminders | Idempotent: pausing twice is not an error |
| **Mark paid** | Cycle becomes PAID **and** all its remaining reminders are cancelled, in one transaction | Idempotent: a double tap returns 200 |

Every query is **scoped by `user_id` from the auth token**. Asking for another user's ID returns `404`, not `403`, so IDs can't be probed.

---

## 4. APIs

REST, versioned under `/v1`, JSON, with the same error format everywhere.

```
Auth
  POST   /v1/auth/otp/request          phone → OTP              (production; the prototype uses an X-User-Id header)
  POST   /v1/auth/otp/verify           → short-lived JWT + refresh token
  GET    /v1/me  |  PATCH /v1/me       timezone, preferred reminder hour, channels

Schedules (the recurring rules)
  POST   /v1/schedules                 create   (Idempotency-Key supported)
  GET    /v1/schedules?category=&cursor=&limit=
  GET    /v1/schedules/{id}
  PATCH  /v1/schedules/{id}            partial update, requires "version"
  DELETE /v1/schedules/{id}            soft delete
  POST   /v1/schedules/{id}/pause      e.g. cook on leave for a month
  POST   /v1/schedules/{id}/resume

Dues (this month's view: what the user actually opens)
  GET    /v1/dues?period=2026-12       all dues + total pending
  POST   /v1/dues/{id}/mark-paid       {amount_paid?}  (partial or advance payments are recorded)
  POST   /v1/dues/{id}/snooze          {until}          (planned)
  POST   /v1/dues/{id}/skip            e.g. no salary this month (planned)

Devices and history
  POST   /v1/devices                   register FCM/APNs push token
  GET    /v1/reminders?status=         what was sent and when
```

**The reasoning behind the API shape:**
- **Schedules and dues are separate resources** because users think in two ways: "set up my cook" (once) and "what do I owe this month" (every month). The home screen needs exactly one call, `GET /dues`.
- **`mark-paid`, `pause` and `resume` are action endpoints, not a PATCH on `status`.** They are state changes with side effects (cancelling reminders) and their own rules: you can't mark a skipped due as paid. A named action makes those rules explicit and easy to audit.
- **Idempotency keys on POST:** mobile clients retry, and retries must never duplicate payments or schedules.
- **Optimistic locking (`version`) instead of database locks:** edits are rare and conflicts even rarer, so it's cheap and needs no lock held across requests.

---

## 5. Scheduling (the core)

### Approach: store each reminder as a row with a `fire_at` time, and poll it every minute

```
                     ┌──────────────────────── Postgres ────────────────────────┐
  API ──writes──────▶│ payment_schedules → due_cycles → reminders(fire_at UTC)  │
                     └───────▲───────────────────────────┬──────────────────────┘
                             │ (1) daily at 00:00:        │ (2) every minute:
                             │ Materializer creates next  │ Scheduler claims due rows
                             │ month's cycles + reminders │ FOR UPDATE SKIP LOCKED
                             │ (idempotent, batched)      ▼
                                                     ┌─────────┐   (3) Notifier workers
                                                     │   SQS   │──▶ autoscale on queue depth
                                                     │  + DLQ  │    re-check → send → log
                                                     └─────────┘          │
                                                     FCM push / WhatsApp / SMS / Email
```

**(1) Materializer (daily job).** For every active schedule it makes sure next month's `due_cycle` exists, and creates its reminder rows (e.g. 3 days before, on the day, then overdue after 1 and 3 days), each with a UTC `fire_at` at the user's preferred local hour. It runs in batches by ID range, and `UNIQUE(schedule_id, period)` makes it safe to re-run or crash halfway.

**(2) Scheduler tick (every minute).**
```sql
SELECT id FROM reminders
WHERE status = 'SCHEDULED' AND fire_at <= now()
ORDER BY fire_at LIMIT 1000
FOR UPDATE SKIP LOCKED;          -- N scheduler pods can run in parallel, never claiming the same row
-- then: UPDATE … SET status = 'QUEUED', push IDs to SQS (same transaction / outbox)
```
A partial index on `(fire_at) WHERE status = 'SCHEDULED'` keeps this query fast, because it only indexes reminders that haven't been sent yet.

**(3) Notifier workers** consume SQS. Each message holds one user's reminders that are due now, and the worker:
1. **Re-check** the reminder. If the user paid, paused or deleted after it was queued, cancel it instead of sending.
2. **Write a delivery-log row first** (`reminder_id` is the primary key). If the row already exists, another worker already handled it, so skip it. This turns SQS's at-least-once delivery into "at most one notification per reminder".
3. Sends **one combined message** through the provider, then marks the reminders SENT.
4. On failure, retries with exponential backoff (30s, 60s, 2m, 4m), **switching to the user's next channel after 2 failures** (push → WhatsApp → SMS). An invalid push token skips straight to the next channel. After 5 attempts the reminders are marked FAILED (dead letter) and on-call is alerted.

### Handling the 1st-of-the-month 9 AM spike
- **Spread the send time (implemented):** `fire_at = 9:00 + crc32(user_id) % 30 min`, which turns ~2.5M in one minute into ~1.4k/s for 30 minutes. Each user's offset is stable, so all their reminders still fire together. Users don't notice a reminder at 9:17 instead of 9:00.
- **One message per user, not per payment (implemented):** the scheduler groups a user's due reminders into one queue message, and the notifier sends one notification ("2 payments need attention (Rs 50,000): driver, rent"). In the demo this cut 18 notifications to 13 for one household; it means fewer SMS/WhatsApp costs and less notification fatigue.
- **The queue absorbs the burst.** Workers scale on queue depth, and per-provider rate limits (token bucket in Redis) keep us within SMS/WhatsApp throughput limits.
- **Materializing ahead of time** means the expensive work (creating 5M cycles) is spread through the month, not done at 9 AM.

### Date edge cases handled
- `due_day = 31` in February becomes Feb 28 (Feb 29 in a leap year). Tested.
- A user adds a bill **after** its reminder time on the due date: they get one reminder immediately instead of nothing. Tested.
- The due date already passed this month: tracking starts next month. Tested.
- Edit or resume mid-month: unsent reminders for open cycles are rebuilt. Cycles that are already overdue keep their overdue nudges.
- All times are in UTC, built from each user's IANA timezone, so DST and users abroad just work.

### Alternatives I rejected, and why
| Option | Why not |
|---|---|
| A cron job / EventBridge schedule **per reminder** | 15M schedules a month to create, update and delete through a cloud API on every edit. You can't cancel one "in the same transaction" as mark-paid, and you can't query "what's due today". |
| Celery/Sidekiq **delayed (ETA) tasks** | Tasks sit in broker memory for weeks, and are hard to edit, cancel or inspect. Restarts can lose or duplicate them. |
| In-memory timers | Lost on every deploy or crash. |
| Kafka instead of SQS | We don't need ordering, replay or stream processing; SQS gives retries, visibility timeout and a DLQ with zero ops. I'd revisit at 10x+ scale. |

A table plus a poller is simple, easy to see into (it's just SQL), fully editable, and survives crashes.

---

## 6. Services used, and why

| Service | Choice | Reason |
|---|---|---|
| API | Stateless Python/FastAPI (or Go) containers on ECS Fargate / Kubernetes behind a load balancer, across 2 availability zones | Stateless means it scales horizontally; autoscale on CPU/RPS |
| Main database | **PostgreSQL (AWS RDS/Aurora)**, primary + read replica | Relational data with real constraints, transactions (mark-paid + cancel reminders atomically), `SKIP LOCKED` for job claiming. 5M rows is small. Shard by `user_id` (Citus) only at 10x. |
| Cache / limits | **Redis (ElastiCache)** | Idempotency keys (24h TTL), OTP storage, rate limits per user/IP and per provider, monthly dues cache |
| Queue | **AWS SQS + dead-letter queue** | Absorbs the 9 AM burst; built-in redelivery if a worker dies; DLQ for failed messages |
| Workers | Scheduler (2–3 pods) + notifier (autoscaled on queue depth via KEDA / ECS target tracking) | Sending scales separately from the API |
| Push | **Firebase Cloud Messaging** (Android + iOS) | Free, the default channel |
| WhatsApp / SMS | **WhatsApp Business API (Gupshup / Meta Cloud API)**, **SMS via MSG91** | WhatsApp has the best open rates in India. Commercial SMS in India needs **TRAI DLT-registered templates**, so message formats are fixed templates. Two providers allow failover. |
| Email | AWS SES | Cheap; monthly summary emails |
| Auth | Phone OTP → JWT | Indian households expect phone login |
| Observability | Prometheus/Grafana or CloudWatch, Sentry, OpenTelemetry | See the alerts below |

**Key alerts:** scheduler lag (`now − oldest SCHEDULED fire_at` > 5 min), queue depth, send success rate per channel, DLQ count > 0, error-response rate.

---

## 7. Validation and error handling

### Input validation (at the API edge, before any logic runs)
| Field | Rule | Why |
|---|---|---|
| `amount` | > 0, ≤ ₹10,00,000, at most 2 decimals | Catches typos like an extra zero; paise precision |
| `due_day` | 1–31 | Short months are handled by clamping, not rejected |
| `category` | Enum (COOK, CLEANER, DRIVER, DOG_WALKER, RENT, ELECTRICITY) | `kind` (SALARY/BILL) is derived from it, never trusted from the client |
| `remind_days_before` | 1–3 unique values, each 0–7 | Prevents spam and nonsense setups |
| `payee_name` | Trimmed, 1–60 chars, not blank | |
| `phone` | E.164 format (`+91…`) | |
| `timezone` | Valid IANA name | |
| `remind_hour` | 6–21 | No reminders at night |
| `period` | `YYYY-MM` | |

### Business rules
- **Duplicate payee** (same category + same name, case-insensitive) → `409 DUPLICATE`
- **At most 50 schedules per user** → `422 LIMIT_REACHED` (abuse guard)
- Can't mark a **skipped** due as paid → `409 INVALID_STATE`; marking paid twice → `200` (idempotent)
- Stale edit → `409 VERSION_CONFLICT` with the current version

### One error format everywhere
```json
{ "error": { "code": "VALIDATION_FAILED", "message": "Some fields are invalid",
             "details": [{ "field": "amount", "message": "must be greater than 0" }],
             "request_id": "a1b2c3" } }
```
Status codes: `401` not logged in · `404` not found or not yours · `409` conflict/duplicate · `422` invalid input · `429` rate-limited · `500` (never leaks stack traces; logged with `request_id`) · `503` dependency down.

### Failure scenarios
| What fails | What happens |
|---|---|
| Client retries a POST | Idempotency key returns the original response |
| Scheduler pod dies mid-tick | Its row locks are released; another pod claims the rows. A reconciliation job re-queues anything stuck in QUEUED > 10 min. |
| Notifier dies after claiming | SQS visibility timeout redelivers the message; the delivery log prevents a double send |
| User pays after the reminder was queued | The notifier's re-check cancels it, so no wrong reminder |
| SMS/WhatsApp provider down | Backoff retries → circuit breaker → fail over to a second provider/channel → DLQ + alert |
| Invalid/expired push token | Remove the token, fall back to WhatsApp/SMS |
| Database primary fails | Aurora/RDS Multi-AZ failover (~30–60s); the scheduler simply catches up because it uses `fire_at <= now()` |
| Materializer crashes halfway | Re-run: `UNIQUE(schedule_id, period)` makes it idempotent |

---

## 8. What's in the prototype

| File | What it shows |
|---|---|
| `app/schemas.py` | All input validation (pydantic) |
| `app/services.py` | CRUD + business rules: optimistic locking, soft delete, idempotent mark-paid, duplicate check, materializer |
| `app/scheduling.py` | Pure date logic: month-end clamping, local 9 AM → UTC, per-user send-time spread, late-signup handling |
| `app/workers.py` | Scheduler tick (atomic claim, groups per user), notifier (stale re-check, delivery-log idempotency, one message per user, backoff retries, channel fallback, dead letter) |
| `app/main.py` | REST API, error envelope, idempotency keys |
| `tests/` | 23 tests covering all of the above |
| `demo.py` | 5 weeks for one household: reminders fire in the 9:00–9:29 IST window, payments due the same day arrive as one message, reminders stop once paid, overdue nudges for the unpaid electricity bill |

SQLite is used so it runs with no setup. The schema is written for Postgres, and the one change is the claim query (`FOR UPDATE SKIP LOCKED`, noted in the code). The in-process queue stands in for SQS, and `ConsoleProvider` stands in for FCM/WhatsApp/SMS.

## 9. What I'd build next
1. **UPI deep link in every reminder** (`upi://pay?pa=…&am=8000`): tap → pay → the app asks "mark as paid?". This turns a reminder into one-tap completion.
2. Snooze/skip endpoints, notifications for partial and advance payments.
3. Electricity: fetch the actual bill amount via a BBPS (Bharat Bill Payment System) aggregator instead of a fixed estimate.
4. Sharing a household between two members (e.g. spouses), with an audit log of who marked what as paid.
