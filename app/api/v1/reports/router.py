"""Reporting endpoints — profit & loss, distribution, payments, daily summary."""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, Response

from app.core.responses import success_response
from app.dependencies.auth import ActorContext, require_permission
from app.models.location import Location
from app.services import report_service
from app.services.document_service import (
    render_customer_payments_report_excel,
    render_customer_payments_report_pdf,
    render_duty_report_csv,
    render_duty_report_excel,
    render_duty_report_pdf,
    render_reports_summary_pdf,
    render_staff_distribution_pdf,
)

router = APIRouter(prefix="/reports", tags=["Reports"])


def _effective_scope(actor: ActorContext, location_id: Optional[str]) -> Dict[str, Any]:
    """Narrow the actor's branch scope to a single branch when requested."""
    if location_id and actor.can_access_location(location_id):
        return {"location_id": location_id}
    return actor.scope_filter()


@router.get("/profit-loss", summary="Firm profit & loss report")
async def report_profit_loss(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    data = await report_service.profit_loss(_effective_scope(actor, location_id), start, end)
    return success_response(data=data)


@router.get("/distribution", summary="Staff-to-customer distribution report")
async def report_distribution(
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    data = await report_service.distribution(_effective_scope(actor, location_id))
    return success_response(data=data)


@router.get("/customer-payments", summary="Customer payment & collection report")
async def report_customer_payments(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    data = await report_service.customer_payments(_effective_scope(actor, location_id), start, end)
    return success_response(data=data)


@router.get("/daily-summary", summary="Daily summary & vacancies")
async def report_daily_summary(
    on: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    data = await report_service.daily_summary(_effective_scope(actor, location_id), on)
    return success_response(data=data)


@router.get("/duties", summary="Comprehensive duty and payment details report")
async def report_duties(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    payment_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    data = await report_service.duty_report(
        _effective_scope(actor, location_id),
        start=start,
        end=end,
        payment_type=payment_type,
        status=status,
    )
    return success_response(data=data)


@router.post("/daily-email", summary="Send today's daily report email now")
async def send_daily_email_now(
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> dict:
    """Trigger the daily report email immediately (same as the nightly job)."""
    from app.services.scheduler import send_daily_report

    await send_daily_report()
    return success_response(message="Daily report emailed to the super admins")


async def _branch_label(actor: ActorContext, location_id: Optional[str]) -> str:
    if location_id and actor.can_access_location(location_id):
        loc = await Location.get(location_id)
        if loc:
            return loc.name
    if actor.is_scoped and actor.location_ids:
        locs = await Location.find({}).to_list()
        names = [l.name for l in locs if str(l.id) in actor.location_ids]
        if names:
            return ", ".join(names)
    return "All Branches"


@router.get("/summary-pdf", summary="Download P&L, payments & deployment summary PDF from server")
async def report_summary_pdf(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    period_label: str = Query("Period"),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    pnl = await report_service.profit_loss(scope, start, end)
    payments = await report_service.customer_payments(scope, start, end)
    distribution = await report_service.distribution(scope)
    b_name = await _branch_label(actor, location_id)
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    pdf_bytes = await render_reports_summary_pdf(
        period_label=period_label,
        start=s_str,
        end=e_str,
        branch_name=b_name,
        pnl=pnl,
        payments=payments,
        distribution=distribution,
    )
    safe_period = "".join(ch if ch.isalnum() else "-" for ch in period_label.lower()).strip("-")
    disp = "inline" if inline else "attachment"
    fname = f"report-{safe_period}-{s_str}_{e_str}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/duties/pdf", summary="Download detailed duty & payment ledger PDF from server")
async def report_duties_pdf(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    payment_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.duty_report(
        scope, start=start, end=end, payment_type=payment_type, status=status
    )
    b_name = await _branch_label(actor, location_id)
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    pdf_bytes = await render_duty_report_pdf(
        items=data.get("items", []),
        summary=data.get("summary"),
        start=s_str,
        end=e_str,
        branch_name=b_name,
        operating_expenses_items=data.get("operating_expenses_items"),
    )
    disp = "inline" if inline else "attachment"
    fname = f"detailed_duty_report_{s_str}_to_{e_str}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/duties/excel", summary="Download detailed duty & payment ledger Excel (.xlsx) from server")
async def report_duties_excel(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    payment_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.duty_report(
        scope, start=start, end=end, payment_type=payment_type, status=status
    )
    b_name = await _branch_label(actor, location_id)
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    xlsx_bytes = await render_duty_report_excel(
        items=data.get("items", []),
        summary=data.get("summary"),
        start=s_str,
        end=e_str,
        branch_name=b_name,
        operating_expenses_items=data.get("operating_expenses_items"),
    )
    fname = f"detailed_duty_report_{s_str}_to_{e_str}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/duties/csv", summary="Download detailed duty & payment ledger CSV from server")
async def report_duties_csv(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    payment_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.duty_report(
        scope, start=start, end=end, payment_type=payment_type, status=status
    )
    csv_bytes = render_duty_report_csv(data.get("items", []))
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    fname = f"duty_report_{s_str}_to_{e_str}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/customer-payments/pdf", summary="Download Customer Collection Report PDF from server")
async def report_customer_payments_pdf(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.customer_payments(scope, start, end)
    b_name = await _branch_label(actor, location_id)
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    pdf_bytes = await render_customer_payments_report_pdf(data, s_str, e_str, b_name)
    disp = "inline" if inline else "attachment"
    fname = f"customer_payments_{s_str}_to_{e_str}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/customer-payments/excel", summary="Download Customer Collection Report Excel from server")
async def report_customer_payments_excel(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.customer_payments(scope, start, end)
    b_name = await _branch_label(actor, location_id)
    s_str = start.isoformat() if start else "all"
    e_str = end.isoformat() if end else "all"
    xlsx_bytes = render_customer_payments_report_excel(data, s_str, e_str, b_name)
    fname = f"customer_payments_{s_str}_to_{e_str}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/distribution/pdf", summary="Download Staff Distribution & Vacancy Report PDF from server")
async def report_distribution_pdf(
    location_id: Optional[str] = Query(None),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("reports", "view")),
) -> Response:
    scope = _effective_scope(actor, location_id)
    data = await report_service.distribution(scope)
    b_name = await _branch_label(actor, location_id)
    pdf_bytes = await render_staff_distribution_pdf(data, b_name)
    disp = "inline" if inline else "attachment"
    fname = "staff_distribution_report.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )
