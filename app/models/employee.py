"""Operational staff member (nurse / aaya / attendant) — HR record.

Distinct from :class:`app.models.staff.StaffMember`, which is the public
website's marketing catalogue. This is the internal, location-scoped HR record
used for assignments, ID cards, billing and reports.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, List, Optional

import pymongo
from beanie import Indexed
from pydantic import EmailStr, Field, field_validator

from app.models.base import IdentityDocument, ImageAsset, TimestampedDocument
from app.models.enums import EmployeeStatus, Gender, StaffVerificationStatus


class Employee(TimestampedDocument):
    """A registered field staff member belonging to a branch.

    An employee may be created two ways:

    * **By an admin** through ``POST /employees`` (the classic HR flow), or
    * **By the staff member themselves** through the staff portal
      (``/staff-portal/register``), which creates the account in
      ``verification_status=DRAFT``, collects an onboarding profile, and then
      waits for a super-admin to verify it before the ID card and application
      forms become available.
    """

    code: Indexed(str, unique=True)  # type: ignore[valid-type]  # e.g. EMP-20260728-A1B2
    name: str
    phone: str = ""  # collected during onboarding for self-registered staff
    alt_phone: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None

    category: str = "nurse"  # nurse / aaya / attendant / physio / japa / other
    other_category: Optional[str] = None  # user-entered custom role when category == "other"
    gender: Optional[Gender] = None
    experience: Optional[str] = None  # e.g. "3 years"

    photo: Optional[ImageAsset] = None
    signature: Optional[ImageAsset] = None
    id_proof: Optional[ImageAsset] = None
    id_proof_type: Optional[str] = None  # Aadhaar / Voter / PAN ...
    id_proof_number: Optional[str] = None

    # ---- Additional KYC documents (number + photo for each) ----
    voter_number: Optional[str] = None
    voter_photo: Optional[ImageAsset] = None
    pan_number: Optional[str] = None
    pan_photo: Optional[ImageAsset] = None
    bank_account_number: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_photo: Optional[ImageAsset] = None
    documents: List[IdentityDocument] = Field(default_factory=list)

    # Multi-location scoping.
    location_id: Indexed(str)  # type: ignore[valid-type]

    status: EmployeeStatus = EmployeeStatus.AVAILABLE
    rating: float = Field(default=5.0, ge=1.0, le=5.0)

    # Last known GPS, captured when the nurse opens a duty route in the portal.
    # Enables a future admin "live staff map"; written only to the nurse's own record.
    last_lat: Optional[float] = None
    last_lng: Optional[float] = None
    located_at: Optional[dt.datetime] = None
    daily_rate: Optional[int] = None  # payout to the staff member (expense)
    join_date: Optional[dt.date] = None
    notes: Optional[str] = None
    is_active: bool = True

    # ---- Staff-portal account -------------------------------------------
    # Only present for self-registered staff. ``email`` carries a *sparse*
    # unique index so the many admin-created employees without one do not
    # collide on null.
    email: Optional[EmailStr] = None
    hashed_password: Optional[str] = None
    auth_provider: str = "password"  # "password" | "google"
    google_sub: Optional[str] = None  # Google account subject id
    last_login_at: Optional[dt.datetime] = None

    # ---- Onboarding profile ---------------------------------------------
    dob: Optional[dt.date] = None
    designation: Optional[str] = None  # printed on the ID card
    hrms_code: Optional[str] = None  # E-HRMS code printed on the ID card
    work_history: Optional[str] = None  # "ki kaj koreche" — past work summary
    previous_employer: Optional[str] = None

    # ---- Verification workflow ------------------------------------------
    verification_status: StaffVerificationStatus = StaffVerificationStatus.VERIFIED
    submitted_at: Optional[dt.datetime] = None
    verified_at: Optional[dt.datetime] = None
    verified_by: Optional[str] = None  # admin user id
    rejection_reason: Optional[str] = None
    document_verification: Optional[dict] = None

    @field_validator("email", mode="before")
    @classmethod
    def clean_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
            return v if v else None
        return v

    @field_validator("gender", mode="before")
    @classmethod
    def clean_gender(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
            return v if v else None
        return v

    @field_validator("dob", "join_date", mode="before")
    @classmethod
    def clean_optional_date(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v if v else None
        return v

    @field_validator(
        "alt_phone",
        "address",
        "city",
        "pincode",
        "other_category",
        "experience",
        "id_proof_type",
        "id_proof_number",
        "voter_number",
        "pan_number",
        "bank_account_number",
        "bank_ifsc",
        "designation",
        "work_history",
        "previous_employer",
        "notes",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v if v else None
        return v

    @field_validator("daily_rate", mode="before")
    @classmethod
    def clean_daily_rate(cls, v: Any) -> Any:
        if v is None or v == "":
            return None
        if isinstance(v, (int, float)):
            import math
            if math.isnan(v):
                return None
            return int(v)
        if isinstance(v, str):
            v = v.strip()
            return int(v) if v else None
        return v

    class Settings:
        name = "employees"
        indexes = [
            [("code", pymongo.ASCENDING)],
            [("location_id", pymongo.ASCENDING)],
            [("status", pymongo.ASCENDING)],
            [("category", pymongo.ASCENDING)],
            [("is_active", pymongo.ASCENDING)],
            [("verification_status", pymongo.ASCENDING)],
            [("name", pymongo.TEXT), ("phone", pymongo.TEXT)],
            pymongo.IndexModel(
                [("email", pymongo.ASCENDING)],
                name="uniq_employee_email",
                unique=True,
                sparse=True,
                partialFilterExpression={"email": {"$type": "string", "$gt": ""}},
            ),
        ]
