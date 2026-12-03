"""REST API. Thin layer: auth, validation (pydantic), idempotency, error mapping. Logic is in services.py.

Auth in the prototype is an `X-User-Id` header so it can be tried with curl.
In production this is phone-OTP login issuing a short-lived JWT; the gateway verifies it.
"""
import json
import os
import re
import uuid
from datetime import datetime

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import services as svc
from .db import Database
from .schemas import Category, MarkPaid, ScheduleCreate, ScheduleUpdate, UserCreate

app = FastAPI(title="Dues Reminder API", version="1.0")
app.state.db = Database(os.environ.get("DB_PATH", ":memory:"))
app.state.clock = svc.now_utc  # swappable in tests and in the demo


def db() -> Database:
    return app.state.db


def now() -> datetime:
    return app.state.clock()


def current_user(x_user_id: str = Header(..., alias="X-User-Id")):
    return svc.get_user(app.state.db, x_user_id)


# ---------- consistent error envelope ----------

def _err(status, code, message, request: Request, field=None, details=None):
    body = {"error": {"code": code, "message": message,
                      "request_id": request.headers.get("X-Request-Id", uuid.uuid4().hex[:12])}}
    if field:
        body["error"]["field"] = field
    if details:
        body["error"]["details"] = details
    return JSONResponse(status_code=status, content=body)


@app.exception_handler(svc.AppError)
async def app_error(request: Request, e: svc.AppError):
    return _err(e.status, e.code, e.message, request, e.field)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, e: RequestValidationError):
    details = [{"field": ".".join(str(p) for p in err["loc"][1:]),
                "message": re.sub(r"^Value error, ", "", err["msg"])} for err in e.errors()]
    return _err(422, "VALIDATION_FAILED", "Some fields are invalid", request, details=details)


@app.exception_handler(Exception)
async def unhandled(request: Request, e: Exception):
    # Never leak stack traces to clients; log them with the request id instead.
    return _err(500, "INTERNAL", "Something went wrong. Please retry.", request)


# ---------- idempotency for POSTs (mobile networks retry a lot) ----------

def idempotent(user_id, key, fn):
    if not key:
        return fn()
    hit = app.state.db.one("SELECT response FROM idempotency_keys WHERE user_id=? AND key=?", (user_id, key))
    if hit:
        return json.loads(hit["response"])
    result = fn()
    app.state.db.x("INSERT OR IGNORE INTO idempotency_keys VALUES (?,?,?,?)",
                   (user_id, key, json.dumps(result, default=str), svc._iso(now())))
    return result


# ---------- routes ----------

@app.get("/health")
def health():
    return {"ok": True}


@app.post("/v1/users", status_code=201)
def create_user(body: UserCreate):
    return svc.create_user(db(), body, now())


@app.get("/v1/me")
def me(user=Depends(current_user)):
    return user


@app.post("/v1/schedules", status_code=201)
def create_schedule(body: ScheduleCreate, user=Depends(current_user),
                    idem: str | None = Header(None, alias="Idempotency-Key")):
    return idempotent(user["id"], idem, lambda: svc.create_schedule(db(), user, body, now()))


@app.get("/v1/schedules")
def list_schedules(user=Depends(current_user), category: Category | None = None,
                   limit: int = Query(20, ge=1, le=100), cursor: str | None = None):
    return svc.list_schedules(db(), user["id"], category.value if category else None, limit, cursor)


@app.get("/v1/schedules/{sid}")
def get_schedule(sid: str, user=Depends(current_user)):
    return svc.get_schedule(db(), user["id"], sid)


@app.patch("/v1/schedules/{sid}")
def update_schedule(sid: str, body: ScheduleUpdate, user=Depends(current_user)):
    return svc.update_schedule(db(), user, sid, body, now())


@app.delete("/v1/schedules/{sid}", status_code=204)
def delete_schedule(sid: str, user=Depends(current_user)):
    svc.set_status(db(), user, sid, "DELETED", now())  # soft delete: payment history stays


@app.post("/v1/schedules/{sid}/pause")
def pause(sid: str, user=Depends(current_user)):
    return svc.set_status(db(), user, sid, "PAUSED", now())


@app.post("/v1/schedules/{sid}/resume")
def resume(sid: str, user=Depends(current_user)):
    return svc.set_status(db(), user, sid, "ACTIVE", now())


@app.get("/v1/dues")
def dues(user=Depends(current_user), period: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$")):
    return svc.list_dues(db(), user["id"], period)


@app.post("/v1/dues/{cycle_id}/mark-paid")
def mark_paid(cycle_id: str, body: MarkPaid | None = None, user=Depends(current_user)):
    return svc.mark_paid(db(), user, cycle_id, body.amount_paid if body else None, now())


@app.get("/v1/reminders")
def reminders(user=Depends(current_user), status: str | None = None):
    return svc.list_reminders(db(), user["id"], status)
