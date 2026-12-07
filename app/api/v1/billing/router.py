"""Monthly customer billing — one bill per (nurse + customer) per calendar month.

The amount is computed live from the assignments that overlap the month
(daily_rate × days-in-month), grouped by nurse + customer. A bill number is
allocated on demand and kept stable thereafter (idempotent per month).
"""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from app.core.exceptions import BadRequestException
from app.core.responses import success_response
from app.dependencies.auth import ActorContext, require_permission
from app.models.assignment import Assignment
from app.models.billing import MonthlyBill
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.enums import AssignmentStatus, ShiftType
from app.models.location import Location
from app.schemas.assignment import _format_shift, calculate_duty_days
from app.services.document_service import (
    render_general_bill_excel,
    render_general_bill_pdf,
)
from app.utils.bill_number import (
    ensure_clean_monthly_bill_sequence,
    format_bill_no,
    next_sequential_bill_no,
    prune_orphan_monthly_bills,
)
from app.utils.ist_time import today_ist

router = APIRouter(prefix="/billing", tags=["Billing"])


def _month_bounds(month: str) -> tuple[dt.date, dt.date]:
    try:
        y_str, m_str = month.split("-")
        y, m = int(y_str), int(m_str)
        start = dt.date(y, m, 1)
    except (ValueError, AttributeError):
        raise BadRequestException("month must be in YYYY-MM format")
    last_day = calendar.monthrange(y, m)[1]
    return start, dt.date(y, m, last_day)


def _overlap_days(
    a_start: dt.date, a_end: Optional[dt.date], m_start: dt.date, m_end: dt.date
) -> int:
    """Days of an engagement that fall inside the month (inclusive)."""
    s = max(a_start, m_start)
    e = min(a_end or m_end, m_end)
    if e < s:
        return 0
    return (e - s).days + 1


def _daily_rate(a: Assignment) -> int:
    """Per-day customer charge — explicit daily rate, else derived from the total."""
    if a.customer_daily_rate is not None and a.customer_daily_rate > 0:
        return a.customer_daily_rate
    total_ref = a.customer_rate or a.contract_amount
    if total_ref:
        duty_days = a.days_worked
        if not duty_days and a.end_date:
            duty_days = calculate_duty_days(
                a.start_date, a.end_date, a.start_time, a.end_time, a.shift, a.duty_breaks
            )
        if duty_days and duty_days > 0:
            return round(total_ref / duty_days)
    return 0


def _resolve_period(
    month: Optional[str] = None,
    start_date: Optional[dt.date] = None,
    end_date: Optional[dt.date] = None,
) -> tuple[dt.date, dt.date, str, str]:
    """Resolve (start_date, end_date, display_label, stable_period_key)."""
    if start_date and end_date:
        if end_date < start_date:
            raise BadRequestException("End date cannot be earlier than start date")
        ym = f"{start_date.year:04d}-{start_date.month:02d}"
        m_first, m_last = _month_bounds(ym)
        if start_date == m_first and end_date == m_last:
            return start_date, end_date, ym, ym
        span_key = f"{start_date.isoformat()}_{end_date.isoformat()}"
        return start_date, end_date, f"{start_date.isoformat()} to {end_date.isoformat()}", span_key
    if month:
        m_start, m_end = _month_bounds(month)
        return m_start, m_end, month, month
    today = today_ist()
    ym = f"{today.year:04d}-{today.month:02d}"
    m_start, m_end = _month_bounds(ym)
    return m_start, m_end, ym, ym


async def _compute_bills(
    actor: ActorContext,
    start_date: dt.date,
    end_date: dt.date,
    location_id: Optional[str] = None,
    customer_id: Optional[str] = None,
    period_key: Optional[str] = None,
) -> list[dict]:
    """Group date-range-overlapping assignments (both ended and ongoing) by customer into one consolidated bill."""
    m_start_dt = dt.datetime.combine(start_date, dt.time.min)
    m_end_dt = dt.datetime.combine(end_date, dt.time.max)

    filters: dict = actor.scope_filter()
    filters["status"] = {"$ne": AssignmentStatus.CANCELLED.value}
    if location_id and actor.can_access_location(location_id):
        filters["location_id"] = location_id
    if customer_id:
        filters["customer_id"] = customer_id
    filters["start_date"] = {"$lte": m_end_dt}
    filters["$or"] = [
        {"end_date": None},
        {"end_date": {"$gte": m_start_dt}},
    ]

    assignments = await Assignment.find(filters).to_list()

    # Resolve display details.
    def _oid_set(ids: set[str]) -> list[ObjectId]:
        out = []
        for i in ids:
            try:
                out.append(ObjectId(i))
            except (InvalidId, TypeError):
                pass
        return out

    cust_ids = {a.customer_id for a in assignments}
    emp_ids = {a.employee_id for a in assignments}
    customers = {
        str(c.id): c
        for c in await Customer.find({"_id": {"$in": _oid_set(cust_ids)}}).to_list()
    }
    employees = {
        str(e.id): e
        for e in await Employee.find({"_id": {"$in": _oid_set(emp_ids)}}).to_list()
    }
    locations = {str(loc.id): loc for loc in await Location.find({}).to_list()}

    eff_period_key = period_key or f"{start_date.isoformat()}_{end_date.isoformat()}"
    db = MonthlyBill.get_motor_collection().database
    await ensure_clean_monthly_bill_sequence(db)
    issued = {mb.key: mb for mb in await MonthlyBill.find({}).to_list()}

    from app.models.finance import Payment
    all_paid_rows = await Payment.find(
        {"status": {"$ne": "pending"}}
    ).to_list()
    paid_by_asg: dict[str, int] = {}
    paid_by_mb: dict[str, int] = {}
    for p in all_paid_rows:
        if p.assignment_id:
            paid_by_asg[p.assignment_id] = paid_by_asg.get(p.assignment_id, 0) + p.amount
        if getattr(p, "monthly_bill_id", None):
            paid_by_mb[p.monthly_bill_id] = paid_by_mb.get(p.monthly_bill_id, 0) + p.amount

    # Group by customer so one customer receives ONE consolidated bill,
    # even when duty was split across multiple staff members or replacements,
    # and include ongoing duties billed for the selected date range.
    groups: dict[str, dict] = {}
    for a in assignments:
        clipped_start = a.start_date < start_date
        clipped_end = a.end_date is None or a.end_date > end_date
        row_start = max(a.start_date, start_date)
        row_end = min(a.end_date or end_date, end_date)
        if row_end < row_start:
            continue

        # Replacement staff taking over on the exact boundary cutoff date of a 24h cycle
        # has 0 completed hours inside [start_date, end_date].
        if a.is_replacement and a.shift == ShiftType.FULL_24H and clipped_end and a.start_date == end_date:
            continue

        if a.shift == ShiftType.FULL_24H:
            row_st = None if (clipped_start and clipped_end) else a.start_time
            row_et = None if clipped_end else a.end_time
        elif a.shift == ShiftType.NIGHT and clipped_end:
            row_st = a.start_time
            row_et = None
        else:
            row_st = a.start_time
            row_et = a.end_time

        days = calculate_duty_days(
            row_start,
            row_end,
            row_st,
            row_et,
            a.shift,
            a.duty_breaks,
            a.shift_windows,
            is_handover=(not clipped_end and a.status == AssignmentStatus.REPLACED),
        )

        if days <= 0:
            continue

        rate = _daily_rate(a)
        if a.customer_daily_rate is not None and a.customer_daily_rate > 0:
            amount = int(round(a.customer_daily_rate * days))
        elif not clipped_start and not clipped_end and a.customer_rate is not None:
            amount = a.customer_rate
        else:
            amount = int(round(rate * days))

        cust_id = str(a.customer_id)
        g = groups.get(cust_id)
        if g is None:
            cust = customers.get(a.customer_id)
            loc = locations.get(a.location_id) or (locations.get(cust.location_id) if cust else None)
            g = {
                "key": f"{a.customer_id}:{eff_period_key}",
                "customer_id": a.customer_id,
                "customer_name": cust.name if cust else a.customer_name,
                "customer_phone": cust.phone if cust else None,
                "customer_alt_phone": cust.alt_phone if cust else None,
                "customer_address": (cust.address if cust else None) or a.address,
                "location_id": a.location_id,
                "location_name": loc.name if loc else None,
                "branch_phone": loc.phone if loc else None,
                "branch_city": loc.city if loc else None,
                "branch_pincode": loc.pincode if loc else None,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "employee_id": a.employee_id,
                "employee_name": "",
                "employee_code": None,
                "employee_names": [],
                "line_items": [],
                "total_days": 0.0,
                "total_amount": 0,
                "bill_no": None,
            }
            groups[cust_id] = g

        emp = employees.get(a.employee_id)
        emp_name = emp.name if emp else a.employee_name
        emp_code = emp.code if emp else None
        emp_cat = emp.category if emp else None

        g["line_items"].append(
            {
                "assignment_id": str(a.id),
                "employee_id": a.employee_id,
                "employee_name": emp_name,
                "employee_code": emp_code,
                "employee_category": emp_cat,
                "from": row_start.isoformat(),
                "to": row_end.isoformat(),
                "from_time": row_st or a.start_time,
                "to_time": None if clipped_end else (row_et or a.end_time),
                "is_ongoing": a.end_date is None and a.status in (AssignmentStatus.ACTIVE, AssignmentStatus.SCHEDULED),
                "shift": a.shift.value,
                "shift_label": _format_shift(a.shift, a.start_time, a.end_time, a.shift_windows),
                "start_time": a.start_time,
                "end_time": a.end_time,
                "shift_windows": [w.model_dump() for w in a.shift_windows] if a.shift_windows else None,
                "assignment_start_date": a.start_date.isoformat(),
                "assignment_start_time": a.start_time,
                "assignment_end_date": a.end_date.isoformat() if a.end_date else None,
                "assignment_end_time": a.end_time,
                "days": days,
                "daily_rate": rate,
                "amount": amount,
                "is_replacement": a.is_replacement,
                "replacement_reason": a.replacement_reason,
                "replacement_for_employee_name": a.replacement_for_employee_name,
                "replaced_by_employee_name": a.replaced_by_employee_name,
            }
        )
        if emp_name and emp_name not in g["employee_names"]:
            g["employee_names"].append(emp_name)
        g["total_days"] = round(g["total_days"] + days, 2)
        g["total_amount"] += amount

    result = list(groups.values())
    for g in result:
        # Sort line items chronologically
        g["line_items"].sort(key=lambda li: li["from"])
        g["employee_name"] = ", ".join(g["employee_names"])
        if len(g["employee_names"]) == 1 and g["line_items"]:
            g["employee_code"] = g["line_items"][0]["employee_code"]
        elif len(g["employee_names"]) > 1:
            g["employee_code"] = f"{len(g['employee_names'])} Staff"

        # Match issued MonthlyBill solely by customer + period (never copy unrelated assignment bill_no)
        mb = issued.get(g["key"])
        if not mb:
            for li in g["line_items"]:
                legacy_mb = issued.get(f"{li['employee_id']}:{g['customer_id']}:{eff_period_key}")
                if legacy_mb:
                    mb = legacy_mb
                    break
        if mb:
            g["bill_no"] = mb.bill_no
        g["bill_no_formatted"] = format_bill_no(g.get("bill_no"))
        paid_total = sum(
            paid_by_asg.get(li["assignment_id"], 0) for li in g["line_items"]
        ) + (paid_by_mb.get(str(mb.id), 0) if mb else 0)
        g["paid_amount"] = paid_total
        g["outstanding_amount"] = max(0, g["total_amount"] - paid_total)
        if paid_total >= g["total_amount"] and g["total_amount"] > 0:
            g["payment_status"] = "paid"
        elif paid_total > 0:
            g["payment_status"] = "partial"
        else:
            g["payment_status"] = "pending"

    result.sort(key=lambda g: (g["customer_name"] or "").lower())
    return result


@router.get("/monthly", summary="General & Monthly customer bills")
@router.get("/general", summary="General customer statement bills")
async def monthly_bills(
    month: Optional[str] = Query(None, description="Billing month, YYYY-MM"),
    start_date: Optional[dt.date] = Query(None, description="Custom start date (inclusive)"),
    end_date: Optional[dt.date] = Query(None, description="Custom end date (inclusive)"),
    location_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("assignments", "view")),
) -> dict:
    m_start, m_end, label, period_key = _resolve_period(month, start_date, end_date)
    bills = await _compute_bills(actor, m_start, m_end, location_id, customer_id, period_key)
    totals = {
        "bills": len(bills),
        "total_days": round(sum(b["total_days"] for b in bills), 2),
        "total_amount": sum(b["total_amount"] for b in bills),
        "total_paid": sum(b.get("paid_amount", 0) for b in bills),
        "total_outstanding": sum(b.get("outstanding_amount", b["total_amount"]) for b in bills),
    }
    return success_response(
        data={
            "month": period_key,
            "period": {"start": m_start.isoformat(), "end": m_end.isoformat(), "label": label},
            "totals": totals,
            "bills": bills,
        }
    )


async def _next_monthly_bill_no() -> int:
    try:
        from app.database.connection import get_database
        db = get_database()
    except Exception:
        db = MonthlyBill.get_motor_collection().database

    return await next_sequential_bill_no(db, "monthly")


class IssueMonthlyBillRequest(BaseModel):
    month: Optional[str] = None
    start_date: Optional[dt.date] = None
    end_date: Optional[dt.date] = None
    customer_id: str
    employee_id: Optional[str] = None


async def _issue_or_reuse_bill(
    customer_id: str,
    group: dict,
    period_key: str,
    employee_id: Optional[str] = None,
) -> tuple[int, str]:
    """Allocate or reuse a sequential bill number for one customer+period."""
    key = f"{customer_id}:{period_key}"
    existing = await MonthlyBill.find_one({"key": key})
    if existing is None and employee_id:
        existing = await MonthlyBill.find_one(
            {"key": f"{employee_id}:{customer_id}:{period_key}"}
        )
    if existing is not None:
        if (
            existing.total_days != group.get("total_days")
            or existing.total_amount != group.get("total_amount")
        ):
            existing.total_days = group.get("total_days")
            existing.total_amount = group.get("total_amount")
            existing.touch()
            await existing.save()
        return existing.bill_no, format_bill_no(existing.bill_no) or str(existing.bill_no)

    bill_no = await _next_monthly_bill_no()
    mb = MonthlyBill(
        key=key,
        employee_id=employee_id or group.get("employee_id") or "multiple",
        customer_id=customer_id,
        location_id=group.get("location_id"),
        month=period_key,
        bill_no=bill_no,
        total_days=group.get("total_days"),
        total_amount=group.get("total_amount"),
    )
    await mb.insert()
    return bill_no, format_bill_no(bill_no) or str(bill_no)


@router.post("/monthly/issue", summary="Allocate a monthly bill number")
@router.post("/issue", summary="Allocate a general bill number")
async def issue_monthly_bill(
    payload: IssueMonthlyBillRequest,
    actor: ActorContext = Depends(require_permission("assignments", "view")),
) -> dict:
    """Allocate (or reuse) one consolidated bill number for a customer and period."""
    db = MonthlyBill.get_motor_collection().database
    await ensure_clean_monthly_bill_sequence(db)
    await prune_orphan_monthly_bills(db)

    m_start, m_end, _, period_key = _resolve_period(
        payload.month, payload.start_date, payload.end_date
    )

    bills = await _compute_bills(actor, m_start, m_end, None, payload.customer_id, period_key)
    group = next((b for b in bills if b["customer_id"] == payload.customer_id), None)
    if group is None:
        raise BadRequestException("No billable duty for this customer in this period")

    bill_no, formatted = await _issue_or_reuse_bill(
        payload.customer_id, group, period_key, payload.employee_id
    )
    return success_response(data={"bill_no": bill_no, "bill_no_formatted": formatted})


@router.get("/monthly/pdf", summary="Generate official General / Monthly Bill PDF on server")
@router.get("/general/pdf", summary="Generate General Bill PDF on server")
async def monthly_bills_pdf(
    month: Optional[str] = Query(None, description="Billing month, YYYY-MM"),
    start_date: Optional[dt.date] = Query(None, description="Custom start date (inclusive)"),
    end_date: Optional[dt.date] = Query(None, description="Custom end date (inclusive)"),
    location_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    inline: bool = Query(False, description="Render inline for iframe preview instead of download"),
    actor: ActorContext = Depends(require_permission("assignments", "view")),
) -> Response:
    db = MonthlyBill.get_motor_collection().database
    await ensure_clean_monthly_bill_sequence(db)
    await prune_orphan_monthly_bills(db)

    m_start, m_end, label, period_key = _resolve_period(month, start_date, end_date)
    bills = await _compute_bills(actor, m_start, m_end, location_id, customer_id, period_key)
    if not bills:
        raise BadRequestException("No billable duty found for this period")

    # Ensure every rendered bill carries an issued sequential DB bill number
    for b in bills:
        if b.get("bill_no") is None:
            bn, bf = await _issue_or_reuse_bill(
                b["customer_id"], b, period_key, b.get("employee_id")
            )
            b["bill_no"] = bn
            b["bill_no_formatted"] = bf

    pdf_bytes = await render_general_bill_pdf(bills)
    if len(bills) == 1:
        b0 = bills[0]
        clean_cust = "".join(ch if ch.isalnum() else "_" for ch in str(b0.get("customer_name") or "Client")).strip("_")
        tag = b0.get("bill_no_formatted") or format_bill_no(b0.get("bill_no")) or "bill"
        fname = f"Bill_{clean_cust}_{tag}.pdf"
    else:
        fname = f"General_Bills_{period_key}.pdf"
    disp = "inline" if inline else "attachment"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/monthly/excel", summary="Export General / Monthly Bills Excel (.xlsx) from server")
@router.get("/general/excel", summary="Export General Bills Excel (.xlsx) from server")
async def monthly_bills_excel(
    month: Optional[str] = Query(None, description="Billing month, YYYY-MM"),
    start_date: Optional[dt.date] = Query(None, description="Custom start date (inclusive)"),
    end_date: Optional[dt.date] = Query(None, description="Custom end date (inclusive)"),
    location_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("assignments", "view")),
) -> Response:
    m_start, m_end, label, period_key = _resolve_period(month, start_date, end_date)
    bills = await _compute_bills(actor, m_start, m_end, location_id, customer_id, period_key)
    if not bills:
        raise BadRequestException("No billable duty found for this period")

    xlsx_bytes = render_general_bill_excel(label, bills)
    fname = f"general_bills_{period_key}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
