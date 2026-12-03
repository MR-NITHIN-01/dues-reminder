"""Request validation. Anything invalid is rejected here with a 422, before business logic runs."""
from decimal import Decimal
from enum import Enum
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator


class Kind(str, Enum):
    SALARY = "SALARY"
    BILL = "BILL"


class Category(str, Enum):
    COOK = "COOK"
    CLEANER = "CLEANER"
    DRIVER = "DRIVER"
    DOG_WALKER = "DOG_WALKER"
    RENT = "RENT"
    ELECTRICITY = "ELECTRICITY"


CATEGORY_KIND = {
    Category.COOK: Kind.SALARY, Category.CLEANER: Kind.SALARY,
    Category.DRIVER: Kind.SALARY, Category.DOG_WALKER: Kind.SALARY,
    Category.RENT: Kind.BILL, Category.ELECTRICITY: Kind.BILL,
}


class Channel(str, Enum):
    PUSH = "PUSH"
    SMS = "SMS"
    WHATSAPP = "WHATSAPP"
    EMAIL = "EMAIL"


MAX_AMOUNT = Decimal("1000000")  # Rs 10 lakh: guards against typos like an extra zero


def _amount(v: Decimal) -> Decimal:
    if v <= 0:
        raise ValueError("must be greater than 0")
    if v > MAX_AMOUNT:
        raise ValueError(f"must be at most {MAX_AMOUNT}")
    if v.as_tuple().exponent < -2:
        raise ValueError("at most 2 decimal places")
    return v


def _days_before(v: list[int]) -> list[int]:
    if len(v) == 0 or len(v) > 3:
        raise ValueError("give 1 to 3 values")
    if any(d < 0 or d > 7 for d in v):
        raise ValueError("each value must be between 0 and 7")
    if len(set(v)) != len(v):
        raise ValueError("values must be unique")
    return sorted(v, reverse=True)


class UserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    phone: str = Field(pattern=r"^\+[1-9]\d{9,14}$", description="E.164, e.g. +919876543210")
    timezone: str = "Asia/Kolkata"
    remind_hour: int = Field(9, ge=6, le=21, description="Local hour; no reminders at night")

    @field_validator("timezone")
    @classmethod
    def valid_tz(cls, v):
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown IANA timezone")
        return v


class ScheduleCreate(BaseModel):
    category: Category
    payee_name: str = Field(min_length=1, max_length=60)
    amount: Decimal
    due_day: int = Field(ge=1, le=31)
    remind_days_before: list[int] = [3, 0]
    channels: list[Channel] = [Channel.PUSH]

    @field_validator("amount")
    @classmethod
    def a(cls, v):
        return _amount(v)

    @field_validator("remind_days_before")
    @classmethod
    def d(cls, v):
        return _days_before(v)

    @field_validator("payee_name")
    @classmethod
    def strip_name(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("cannot be blank")
        return v

    @field_validator("channels")
    @classmethod
    def channels_ok(cls, v):
        if not v:
            raise ValueError("pick at least one channel")
        return list(dict.fromkeys(v))


class ScheduleUpdate(BaseModel):
    """PATCH body: every field optional, but `version` is required (optimistic locking)."""
    version: int
    payee_name: Optional[str] = Field(None, min_length=1, max_length=60)
    amount: Optional[Decimal] = None
    due_day: Optional[int] = Field(None, ge=1, le=31)
    remind_days_before: Optional[list[int]] = None
    channels: Optional[list[Channel]] = None

    @field_validator("amount")
    @classmethod
    def a(cls, v):
        return None if v is None else _amount(v)

    @field_validator("remind_days_before")
    @classmethod
    def d(cls, v):
        return None if v is None else _days_before(v)

    @model_validator(mode="after")
    def something_changes(self):
        if not self.model_fields_set - {"version"}:
            raise ValueError("nothing to update")
        return self


class MarkPaid(BaseModel):
    amount_paid: Optional[Decimal] = None  # defaults to the due amount

    @field_validator("amount_paid")
    @classmethod
    def a(cls, v):
        return None if v is None else _amount(v)
