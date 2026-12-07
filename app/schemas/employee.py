"""Schemas for operational staff (employees)."""

from __future__ import annotations

import datetime as dt
from typing import Any, List, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.api.helpers import build_employee_kyc_documents
from app.models.base import IdentityDocument, ImageAsset
from app.models.enums import EmployeeStatus, Gender, StaffVerificationStatus
from app.schemas.common import IdTimestampSchema


class EmployeeCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=4, max_length=20)
    alt_phone: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    city: Optional[str] = Field(None, max_length=80)
    pincode: Optional[str] = Field(None, max_length=12)
    category: str = Field("nurse", max_length=60)
    other_category: Optional[str] = Field(None, max_length=60)
    gender: Optional[Gender] = None
    experience: Optional[str] = Field(None, max_length=100)
    photo: Optional[ImageAsset] = None
    signature: Optional[ImageAsset] = None
    id_proof: Optional[ImageAsset] = None
    id_proof_type: Optional[str] = Field(None, max_length=40)
    id_proof_number: Optional[str] = Field(None, max_length=40)
    voter_number: Optional[str] = Field(None, max_length=40)
    voter_photo: Optional[ImageAsset] = None
    pan_number: Optional[str] = Field(None, max_length=40)
    pan_photo: Optional[ImageAsset] = None
    bank_account_number: Optional[str] = Field(None, max_length=40)
    bank_ifsc: Optional[str] = Field(None, max_length=20)
    bank_photo: Optional[ImageAsset] = None
    documents: Optional[List[IdentityDocument]] = None
    location_id: Optional[str] = None  # required for unscoped users; defaulted for managers
    status: EmployeeStatus = EmployeeStatus.AVAILABLE
    rating: float = Field(5.0, ge=1.0, le=5.0)
    daily_rate: Optional[int] = Field(None, ge=0)
    join_date: Optional[dt.date] = None
    dob: Optional[dt.date] = None
    designation: Optional[str] = Field(None, max_length=80)
    previous_employer: Optional[str] = Field(None, max_length=160)
    work_history: Optional[str] = Field(None, max_length=2000)
    notes: Optional[str] = Field(None, max_length=2000)
    is_active: bool = True
    email: Optional[EmailStr] = None

    @field_validator("email", mode="before")
    @classmethod
    def clean_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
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
        "location_id",
        "designation",
        "previous_employer",
        "work_history",
        "notes",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v if v else None
        return v

    @field_validator("gender", mode="before")
    @classmethod
    def clean_gender(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
            return v if v else None
        return v

    @field_validator("join_date", "dob", mode="before")
    @classmethod
    def clean_join_date(cls, v: Any) -> Any:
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

    @field_validator("rating", mode="before")
    @classmethod
    def clean_rating(cls, v: Any) -> Any:
        if v is None or v == "":
            return 5.0
        return float(v)


class EmployeeUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=120)
    phone: Optional[str] = Field(None, min_length=4, max_length=20)
    alt_phone: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=300)
    city: Optional[str] = Field(None, max_length=80)
    pincode: Optional[str] = Field(None, max_length=12)
    category: Optional[str] = Field(None, max_length=60)
    other_category: Optional[str] = Field(None, max_length=60)
    gender: Optional[Gender] = None
    experience: Optional[str] = Field(None, max_length=100)
    photo: Optional[ImageAsset] = None
    signature: Optional[ImageAsset] = None
    id_proof: Optional[ImageAsset] = None
    id_proof_type: Optional[str] = Field(None, max_length=40)
    id_proof_number: Optional[str] = Field(None, max_length=40)
    voter_number: Optional[str] = Field(None, max_length=40)
    voter_photo: Optional[ImageAsset] = None
    pan_number: Optional[str] = Field(None, max_length=40)
    pan_photo: Optional[ImageAsset] = None
    bank_account_number: Optional[str] = Field(None, max_length=40)
    bank_ifsc: Optional[str] = Field(None, max_length=20)
    bank_photo: Optional[ImageAsset] = None
    documents: Optional[List[IdentityDocument]] = None
    location_id: Optional[str] = None
    status: Optional[EmployeeStatus] = None
    rating: Optional[float] = Field(None, ge=1.0, le=5.0)
    daily_rate: Optional[int] = Field(None, ge=0)
    join_date: Optional[dt.date] = None
    dob: Optional[dt.date] = None
    designation: Optional[str] = Field(None, max_length=80)
    previous_employer: Optional[str] = Field(None, max_length=160)
    work_history: Optional[str] = Field(None, max_length=2000)
    notes: Optional[str] = Field(None, max_length=2000)
    is_active: Optional[bool] = None
    email: Optional[EmailStr] = None

    @field_validator("email", mode="before")
    @classmethod
    def clean_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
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
        "location_id",
        "designation",
        "previous_employer",
        "work_history",
        "notes",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v if v else None
        return v

    @field_validator("gender", mode="before")
    @classmethod
    def clean_gender(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
            return v if v else None
        return v

    @field_validator("join_date", "dob", mode="before")
    @classmethod
    def clean_join_date(cls, v: Any) -> Any:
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

    @field_validator("rating", mode="before")
    @classmethod
    def clean_rating(cls, v: Any) -> Any:
        if v is None or v == "":
            return None
        return float(v)


class EmployeeResponse(IdTimestampSchema):
    code: str
    name: str
    phone: str
    alt_phone: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    category: str
    other_category: Optional[str] = None
    gender: Optional[Gender] = None
    experience: Optional[str] = None
    photo: Optional[ImageAsset] = None
    signature: Optional[ImageAsset] = None
    id_proof: Optional[ImageAsset] = None
    id_proof_type: Optional[str] = None
    id_proof_number: Optional[str] = None
    voter_number: Optional[str] = None
    voter_photo: Optional[ImageAsset] = None
    pan_number: Optional[str] = None
    pan_photo: Optional[ImageAsset] = None
    bank_account_number: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_photo: Optional[ImageAsset] = None
    documents: List[IdentityDocument] = Field(default_factory=list)
    location_id: str
    status: EmployeeStatus
    rating: float
    daily_rate: Optional[int] = None
    join_date: Optional[dt.date] = None
    notes: Optional[str] = None
    is_active: bool

    # ---- Staff-portal fields (null for admin-created employees) ----
    email: Optional[EmailStr] = None
    dob: Optional[dt.date] = None
    designation: Optional[str] = None
    hrms_code: Optional[str] = None
    work_history: Optional[str] = None
    previous_employer: Optional[str] = None
    verification_status: StaffVerificationStatus = StaffVerificationStatus.DRAFT
    submitted_at: Optional[dt.datetime] = None
    verified_at: Optional[dt.datetime] = None
    verified_by: Optional[str] = None
    rejection_reason: Optional[str] = None
    document_verification: Optional[dict] = None
    kyc_documents: List[dict] = Field(default_factory=list)

    @model_validator(mode="after")
    def _populate_kyc_documents(self) -> "EmployeeResponse":
        if not self.kyc_documents:
            self.kyc_documents = build_employee_kyc_documents(self)
        return self
