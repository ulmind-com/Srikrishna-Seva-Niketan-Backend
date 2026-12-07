"""Assignment / daily-shift document — staff engaged to a customer."""

from __future__ import annotations

import uuid
import datetime as dt
from typing import List, Optional

import pymongo
from beanie import Indexed
from pydantic import BaseModel, Field, field_validator

from app.models.base import TimestampedDocument
from app.utils.ist_time import parse_flexible_date


class ShiftWindow(BaseModel):
    """One worked time window, optional date + "HH:MM" 24-hour (overnight allowed)."""

    date: Optional[dt.date] = None
    start: Optional[str] = None
    end: Optional[str] = None

    @field_validator("date", mode="before")
    @classmethod
    def _parse_win_date(cls, v):
        if v == "" or v is None:
            return None
        parsed = parse_flexible_date(v)
        return parsed if parsed is not None else v


class DutyBreak(BaseModel):
    """Temporary duty pause / break / gap (ছুটি / সাময়িক বন্ধ) within an assignment."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    start_date: dt.date
    end_date: dt.date
    start_time: Optional[str] = None  # e.g. "07:00"
    end_time: Optional[str] = None    # e.g. "19:00"
    reason: Optional[str] = "Customer request / staff leave"
    created_at: dt.datetime = Field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
from app.models.enums import (
    AcceptanceStatus,
    AssignmentPlace,
    AssignmentStatus,
    PaymentStatus,
    PaymentType,
    ShiftType,
)


class Assignment(TimestampedDocument):
    """A staff member engaged to a customer for a shift over a date range."""

    customer_id: Indexed(str)  # type: ignore[valid-type]
    customer_name: str  # denormalised for fast listing
    employee_id: Indexed(str)  # type: ignore[valid-type]
    employee_name: str  # denormalised

    # Multi-location scoping (both staff & customer share this branch).
    location_id: Indexed(str)  # type: ignore[valid-type]

    # Where the staff member is posted — the customer's home, a hospital, a
    # nursing home, etc. ``place_name`` carries the hospital / nursing-home name.
    place_type: AssignmentPlace = AssignmentPlace.HOME
    place_name: Optional[str] = None
    purpose: Optional[str] = None
    address: Optional[str] = None

    shift: ShiftType = ShiftType.FULL_24H
    # Custom shift window as "HH:MM" (24-hour). Used when shift == CUSTOM, e.g.
    # start_time "06:00", end_time "18:00"; an overnight window (end <= start,
    # e.g. 20:00 -> 06:00) is read as finishing the next day. These mirror the
    # first entry of ``shift_windows`` for backward compatibility.
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    # One custom shift can span several windows (e.g. 6 AM-2 PM and 6 PM-10 PM).
    shift_windows: Optional[List[ShiftWindow]] = None
    start_date: dt.date
    end_date: Optional[dt.date] = None

    status: AssignmentStatus = AssignmentStatus.SCHEDULED

    # Nurse's response to the posting (rings in the staff portal until answered).
    acceptance_status: AcceptanceStatus = AcceptanceStatus.PENDING
    accepted_at: Optional[dt.datetime] = None
    declined_at: Optional[dt.datetime] = None
    decline_reason: Optional[str] = None

    # Destination point, snapshotted at create from the customer's pin or a
    # geocode of the address — so routing stays stable even if the customer
    # record is edited later.
    dest_lat: Optional[float] = None
    dest_lng: Optional[float] = None

    # Per-day rates — the admin enters these; the stored totals below are
    # derived as daily_rate × total_days so all existing reports keep working.
    customer_daily_rate: Optional[int] = None  # charged to the customer per day
    employee_daily_rate: Optional[int] = None  # paid to the staff member per day
    daily_other_expense: Optional[int] = None  # daily misc cost (travel, kit…) per day

    # Agreed total contract / package amount entered by admin (kept intact across daily billing).
    contract_amount: Optional[int] = None

    customer_rate: Optional[int] = None  # calculated daily bill — revenue for this engagement
    employee_payout: Optional[int] = None  # paid to the staff member — an expense
    other_expense: Optional[int] = None  # misc cost for this engagement (travel, kit…)

    # Sequential customer-bill number, allocated the first time a bill is
    # generated for this engagement and kept thereafter so the bill is stable.
    bill_no: Optional[int] = None

    payment_type: PaymentType = PaymentType.PREPAID
    payment_status: PaymentStatus = PaymentStatus.PENDING
    payment_received_at: Optional[dt.datetime] = None
    payment_received_by: Optional[str] = None
    work_completed_at: Optional[dt.datetime] = None

    # Staff replacement / duty handover tracking:
    is_replacement: bool = False
    replacement_for_assignment_id: Optional[str] = None
    replacement_for_employee_id: Optional[str] = None
    replacement_for_employee_name: Optional[str] = None
    replaced_by_employee_id: Optional[str] = None
    replaced_by_employee_name: Optional[str] = None
    replacement_reason: Optional[str] = None
    days_worked: Optional[float] = None
    duty_breaks: Optional[List[DutyBreak]] = Field(default_factory=list)

    notes: Optional[str] = None

    class Settings:
        name = "assignments"
        indexes = [
            [("location_id", pymongo.ASCENDING)],
            [("customer_id", pymongo.ASCENDING)],
            [("employee_id", pymongo.ASCENDING)],
            [("status", pymongo.ASCENDING)],
            [("acceptance_status", pymongo.ASCENDING)],
            [("start_date", pymongo.DESCENDING)],
            [("created_at", pymongo.DESCENDING)],
            # High-scale billing & roster compound indexes
            [("status", pymongo.ASCENDING), ("start_date", pymongo.ASCENDING), ("end_date", pymongo.ASCENDING)],
            [("customer_id", pymongo.ASCENDING), ("status", pymongo.ASCENDING), ("start_date", pymongo.ASCENDING)],
            [("location_id", pymongo.ASCENDING), ("status", pymongo.ASCENDING), ("start_date", pymongo.DESCENDING)],
            [("bill_no", pymongo.DESCENDING)],
        ]
