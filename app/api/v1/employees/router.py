"""Operational staff (employee) endpoints — location-scoped HR records."""

from __future__ import annotations

import datetime as dt
import secrets
import string
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Response

from app.api.helpers import item_response, paginated_response, sync_identity_documents
from app.core.exceptions import BadRequestException
from app.core.pagination import PaginationParams, pagination_params
from app.core.responses import success_response
from app.core.permissions import ALL
from app.dependencies.auth import ActorContext, _resolve_permissions, require_permission, require_superuser
from app.dependencies.scoping import ensure_can_access, resolve_create_location
from app.models.employee import Employee
from app.models.enums import EmployeeStatus, Gender, StaffVerificationStatus
from app.models.finance import Payment
from app.models.location import Location


def get_employee_form_options() -> dict:
    """Canonical backend source of truth for staff registration & onboarding options."""
    return {
        "categories": [
            {"label": "Nurse", "value": "nurse"},
            {"label": "Aaya", "value": "aaya"},
            {"label": "Attendant", "value": "attendant"},
            {"label": "Physio", "value": "physio"},
            {"label": "Japa", "value": "japa"},
            {"label": "Nanny", "value": "nanny"},
            {"label": "Other", "value": "other"},
        ],
        "genders": [
            {"label": g.value.replace("_", " ").title(), "value": g.value}
            for g in Gender
        ],
        "statuses": [
            {"label": s.value.replace("_", " ").title(), "value": s.value}
            for s in EmployeeStatus
        ],
        "id_proof_types": [
            {"label": "Aadhaar Card", "value": "Aadhaar", "hint": "e.g. 1234 5678 9012"},
            {"label": "Voter ID Card", "value": "Voter ID", "hint": "e.g. ABC 1234567"},
            {"label": "PAN Card", "value": "PAN", "hint": "e.g. ABCDE 1234 F"},
            {"label": "Driving Licence", "value": "Driving Licence", "hint": "State DL number"},
            {"label": "Passport", "value": "Passport", "hint": "Passport number"},
            {"label": "Other", "value": "Other", "hint": "Document number"},
        ],
        "ratings": [
            {"label": "5.0", "value": "5"},
            {"label": "4.5", "value": "4.5"},
            {"label": "4.0", "value": "4"},
            {"label": "3.5", "value": "3.5"},
            {"label": "3.0", "value": "3"},
        ],
    }
from app.schemas.employee import EmployeeCreate, EmployeeResponse, EmployeeUpdate
from app.schemas.staff_portal import (
    LocationStaffStat,
    StaffRejectRequest,
    StaffVerifyRequest,
)
from app.services.crud import CrudService

router = APIRouter(prefix="/employees", tags=["Employees"])

_employees = CrudService(
    Employee, entity="employee",
    search_fields=("name", "phone", "code", "category", "city"),
)

_ALPHABET = string.ascii_uppercase + string.digits


async def _unique_code() -> str:
    """Generate a unique staff code like ``EMP-4F2A9C``."""
    for _ in range(10):
        code = "EMP-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))
        if await Employee.find_one({"code": code}) is None:
            return code
    return "EMP-" + secrets.token_hex(4).upper()


@router.get("", summary="List employees")
async def list_employees(
    params: PaginationParams = Depends(pagination_params),
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    verification_status: Optional[StaffVerificationStatus] = Query(None),
    is_active: Optional[bool] = Query(None),
    all_branches: bool = Query(
        False,
        description="Include verified staff across all branches for assignment/replacement pickers.",
    ),
    actor: ActorContext = Depends(require_permission("employees", "view")),
) -> dict:
    from app.services.assignment_sync import sync_expired_assignments
    await sync_expired_assignments()
    allow_cross_branch = False
    if all_branches and actor.is_scoped:
        perms = await _resolve_permissions(actor.user)
        allow_cross_branch = any(
            p in perms
            for p in (ALL, "assignments:create", "assignments:update", f"assignments:{ALL}")
        )
    filters: dict = {} if allow_cross_branch else actor.scope_filter()
    if category is not None:
        filters["category"] = category
    if status is not None:
        filters["status"] = status
    if verification_status is not None:
        filters["verification_status"] = verification_status.value
    else:
        # Hide uncompleted / draft registrations from the staff register.
        filters["verification_status"] = {"$ne": StaffVerificationStatus.DRAFT.value}
    if location_id is not None and (allow_cross_branch or actor.can_access_location(location_id)):
        filters["location_id"] = location_id
    if is_active is not None:
        filters["is_active"] = is_active
    items, total = await _employees.paginate(
        page=params.page, page_size=params.page_size, search=params.search,
        sort_by=params.sort_by or "created_at", sort_order=params.sort_direction,
        filters=filters or None,
    )
    return paginated_response(EmployeeResponse, items, total, params)


@router.get("/options", summary="Get dynamic employee form & filter options")
async def employee_options(
    response: Response,
    actor: ActorContext = Depends(require_permission("employees", "view")),
) -> dict:
    """Serve all dropdown/select options from backend (no frontend hardcoding)."""
    response.headers["Cache-Control"] = "private, max-age=300, stale-while-revalidate=600"
    return success_response(data=get_employee_form_options())


@router.get("/{employee_id}", summary="Get employee")
async def get_employee(
    employee_id: str,
    actor: ActorContext = Depends(require_permission("employees", "view")),
) -> dict:
    doc = await _employees.get_or_404(employee_id)
    ensure_can_access(actor, doc.location_id)
    return item_response(EmployeeResponse, doc)


@router.post("", status_code=201, summary="Register employee")
async def create_employee(
    payload: EmployeeCreate,
    actor: ActorContext = Depends(require_permission("employees", "create")),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    sync_identity_documents(data, sync_kyc=True)
    data["location_id"] = resolve_create_location(actor, data.get("location_id"))
    data["code"] = await _unique_code()
    data.setdefault("verification_status", StaffVerificationStatus.VERIFIED.value)
    if data.get("verification_status") == StaffVerificationStatus.VERIFIED.value:
        if not data.get("verified_at"):
            data["verified_at"] = dt.datetime.now(dt.timezone.utc)
        if not data.get("verified_by"):
            data["verified_by"] = actor.user_id
    if not data.get("join_date"):
        data["join_date"] = dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()
    doc = await _employees.create(data, actor)
    return item_response(EmployeeResponse, doc, "Employee registered")


@router.put("/{employee_id}", summary="Update employee")
async def update_employee(
    employee_id: str,
    payload: EmployeeUpdate,
    actor: ActorContext = Depends(require_permission("employees", "update")),
) -> dict:
    existing = await _employees.get_or_404(employee_id)
    ensure_can_access(actor, existing.location_id)
    data = payload.model_dump(exclude_unset=True)
    sync_identity_documents(data, sync_kyc=True)
    if (
        data.get("verification_status") == StaffVerificationStatus.VERIFIED.value
        and existing.verified_at is None
    ):
        data.setdefault("verified_at", dt.datetime.now(dt.timezone.utc))
        data.setdefault("verified_by", actor.user_id)
    if "location_id" in data and data["location_id"]:
        ensure_can_access(actor, data["location_id"])
    doc = await _employees.update(employee_id, data, actor)
    return item_response(EmployeeResponse, doc, "Employee updated")


@router.delete("/{employee_id}", summary="Delete employee")
async def delete_employee(
    employee_id: str,
    actor: ActorContext = Depends(require_permission("employees", "delete")),
) -> dict:
    existing = await _employees.get_or_404(employee_id)
    ensure_can_access(actor, existing.location_id)
    await _employees.delete(employee_id, actor)

    from app.services.cascade_delete import cascade_delete_employee

    await cascade_delete_employee(employee_id)
    return success_response(message="Employee and related records deleted")


# ---------------------------------------------------------------------------
# Staff-portal verification (super-admin only)
# ---------------------------------------------------------------------------


async def _unique_hrms_code() -> str:
    """Generate an unused 6-digit E-HRMS code for the printed ID card."""
    for _ in range(10):
        code = "".join(secrets.choice(string.digits) for _ in range(6))
        if await Employee.find_one({"hrms_code": code}) is None:
            return code
    return secrets.token_hex(3).upper()


@router.post("/{employee_id}/verify", summary="Verify a staff profile")
async def verify_employee(
    employee_id: str,
    payload: StaffVerifyRequest,
    actor: ActorContext = Depends(require_superuser),
) -> dict:
    """Approve a submitted staff profile.

    On approval the record gets its printed-document identifiers (E-HRMS code,
    designation, join date), which unlocks the ID card and the two application
    forms for that staff member.
    """
    doc = await _employees.get_or_404(employee_id)
    if doc.verification_status == StaffVerificationStatus.VERIFIED:
        raise BadRequestException("This profile is already verified")

    data = payload.model_dump(exclude_unset=True, exclude_none=True)
    for field, value in data.items():
        setattr(doc, field, value)

    if not doc.hrms_code:
        doc.hrms_code = await _unique_hrms_code()
    if not doc.designation:
        doc.designation = doc.category.replace("_", " ").title()
    if not doc.join_date:
        doc.join_date = dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()

    doc.verification_status = StaffVerificationStatus.VERIFIED
    doc.verified_at = dt.datetime.now(dt.timezone.utc)
    doc.verified_by = actor.user_id
    doc.rejection_reason = None
    # A verified staff member is active (shows up in attendance / rosters).
    doc.is_active = True
    doc.touch()
    await doc.save()

    return item_response(EmployeeResponse, doc, "Staff verified — documents are ready")


@router.post("/{employee_id}/reject", summary="Reject a staff profile")
async def reject_employee(
    employee_id: str,
    payload: StaffRejectRequest,
    actor: ActorContext = Depends(require_superuser),
) -> dict:
    """Send a submitted profile back to the staff member with a reason."""
    doc = await _employees.get_or_404(employee_id)
    if doc.verification_status == StaffVerificationStatus.VERIFIED:
        raise BadRequestException("Cannot reject an already-verified profile")

    doc.verification_status = StaffVerificationStatus.REJECTED
    doc.rejection_reason = payload.reason.strip()
    doc.verified_by = actor.user_id
    doc.verified_at = None
    doc.touch()
    await doc.save()

    return item_response(EmployeeResponse, doc, "Staff profile rejected")


@router.get("/stats/by-location", summary="Staff counts per branch")
async def staff_stats_by_location(
    actor: ActorContext = Depends(require_permission("employees", "view")),
) -> dict:
    """Branch-wise staff counts.

    Super-admins get every branch; a branch-scoped manager gets only the
    branches assigned to them, so the same screen serves both roles.
    """
    locations = await Location.find({"is_active": True}).sort("order").to_list()
    if actor.is_scoped:
        locations = [loc for loc in locations if str(loc.id) in actor.location_ids]

    # Roll up every per-branch count in two server-side aggregations instead of
    # ~8 count queries + a full payments load per branch (the old N+1 that took
    # tens of seconds and blocked the single worker's event loop).
    V = StaffVerificationStatus
    emp_rows = await Employee.aggregate(
        [
            {
                "$group": {
                    "_id": "$location_id",
                    "total": {"$sum": 1},
                    "working": {"$sum": {"$cond": [{"$eq": ["$status", "assigned"]}, 1, 0]}},
                    "available": {"$sum": {"$cond": [{"$eq": ["$status", "available"]}, 1, 0]}},
                    "verified": {"$sum": {"$cond": [{"$eq": ["$verification_status", V.VERIFIED.value]}, 1, 0]}},
                    "pending": {"$sum": {"$cond": [{"$eq": ["$verification_status", V.PENDING.value]}, 1, 0]}},
                    "rejected": {"$sum": {"$cond": [{"$eq": ["$verification_status", V.REJECTED.value]}, 1, 0]}},
                    "draft": {"$sum": {"$cond": [{"$eq": ["$verification_status", V.DRAFT.value]}, 1, 0]}},
                    "active": {"$sum": {"$cond": ["$is_active", 1, 0]}},
                }
            }
        ]
    ).to_list()
    emp_map = {r["_id"]: r for r in emp_rows if r.get("_id")}

    pay_rows = await Payment.aggregate(
        [
            {"$match": {"status": {"$ne": "pending"}}},
            {"$group": {"_id": "$location_id", "revenue": {"$sum": "$amount"}}},
        ]
    ).to_list()
    rev_map = {r["_id"]: r.get("revenue", 0) for r in pay_rows if r.get("_id")}

    stats: list[dict] = []
    for loc in locations:
        loc_id = str(loc.id)
        e = emp_map.get(loc_id, {})
        stats.append(
            LocationStaffStat(
                location_id=loc_id,
                location_name=loc.name,
                location_code=loc.code,
                city=loc.city,
                total=e.get("total", 0),
                verified=e.get("verified", 0),
                pending=e.get("pending", 0),
                rejected=e.get("rejected", 0),
                draft=e.get("draft", 0),
                active=e.get("active", 0),
                working=e.get("working", 0),
                available=e.get("available", 0),
                revenue=float(rev_map.get(loc_id, 0)),
            ).model_dump(mode="json")
        )

    return success_response(data=stats)
