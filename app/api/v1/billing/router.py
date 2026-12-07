"""Monthly & General customer billing routes — powered by ``billing_engine``.

All bill calculation, pro-rata Decimal rounding, payment allocation, sequential
bill numbering, and integrity auditing execute through the single unified
backend billing engine.
"""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from app.core.exceptions import BadRequestException
from app.core.responses import success_response
from app.dependencies.auth import ActorContext, require_permission
from app.models.billing import MonthlyBill
from app.services.billing_engine import (
    audit_billing_integrity,
    compute_customer_bills,
    days_round,
    issue_monthly_bill_atomic,
)
from app.services.document_service import (
    render_general_bill_excel,
    render_general_bill_pdf,
)
from app.utils.bill_number import (
    ensure_clean_monthly_bill_sequence,
    format_bill_no,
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


def _resolve_period(
    month: Optional[str] = None,
    start_date: Optional[dt.date] = None,
    end_date: Optional[dt.date] = None,
) -> tuple[dt.date, dt.date, str, str]:
    """Resolve ``(start_date, end_date, display_label, stable_period_key)``."""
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
    eff_period_key = period_key or f"{start_date.isoformat()}_{end_date.isoformat()}"
    return await compute_customer_bills(
        scope_filter=actor.scope_filter(),
        start_date=start_date,
        end_date=end_date,
        period_key=eff_period_key,
        customer_id=customer_id,
        can_access_loc_fn=actor.can_access_location,
        location_id=location_id,
    )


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
        "total_days": days_round(sum(b["total_days"] for b in bills)),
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


class IssueMonthlyBillRequest(BaseModel):
    month: Optional[str] = None
    start_date: Optional[dt.date] = None
    end_date: Optional[dt.date] = None
    customer_id: str
    employee_id: Optional[str] = None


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

    bill_no, formatted = await issue_monthly_bill_atomic(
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

    for b in bills:
        if b.get("bill_no") is None:
            bn, bf = await issue_monthly_bill_atomic(
                b["customer_id"], b, period_key, b.get("employee_id")
            )
            b["bill_no"] = bn
            b["bill_no_formatted"] = bf

    pdf_bytes = await render_general_bill_pdf(bills)
    if len(bills) == 1:
        b0 = bills[0]
        clean_cust = "".join(
            ch if ch.isalnum() else "_" for ch in str(b0.get("customer_name") or "Client")
        ).strip("_")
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


@router.get("/audit", summary="Audit all billing, assignments, payments, and bill counters")
async def billing_audit(
    actor: ActorContext = Depends(require_permission("assignments", "view")),
) -> dict:
    db = MonthlyBill.get_motor_collection().database
    report = await audit_billing_integrity(db, fix=False)
    return success_response(data=report)


@router.post("/reconcile", summary="Reconcile and repair any billing, payment status, or counter drift")
async def billing_reconcile(
    actor: ActorContext = Depends(require_permission("assignments", "update")),
) -> dict:
    db = MonthlyBill.get_motor_collection().database
    report = await audit_billing_integrity(db, fix=True)
    return success_response(data=report, message="Billing data & counters reconciled cleanly")
