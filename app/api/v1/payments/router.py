"""Customer receipts, partial payments, staff salary payouts & unified transaction history."""

from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response

from app.api.helpers import item_response, paginated_response
from app.core.exceptions import BadRequestException
from app.core.pagination import PaginationParams, pagination_params
from app.core.responses import success_response
from app.dependencies.auth import ActorContext, require_permission
from app.dependencies.scoping import ensure_can_access
from app.models.assignment import Assignment
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.finance import Payment, StaffPayment
from app.repositories.base import BaseRepository
from app.schemas.finance import (
    PaymentCreate,
    PaymentResponse,
    PaymentUpdate,
    StaffPaymentCreate,
    StaffPaymentResponse,
)
from app.services import finance_service
from app.services.crud import CrudService
from app.utils.bill_number import format_bill_no, next_receipt_no, next_staff_voucher_no, sync_all_counters
from app.utils.ist_time import today_ist

router = APIRouter(prefix="/payments", tags=["Payments"])

_payments = CrudService(Payment, entity="payment", search_fields=("customer_name", "note", "receipt_no", "transaction_id"))
_staff_payments = CrudService(StaffPayment, entity="staff_payment", search_fields=("employee_name", "note", "voucher_no", "transaction_id"))
_customers: BaseRepository[Customer] = BaseRepository(Customer)
_employees: BaseRepository[Employee] = BaseRepository(Employee)


def _db():
    try:
        from app.database.connection import get_database
        return get_database()
    except Exception:
        return Payment.get_motor_collection().database


def _effective_scope(actor: ActorContext, location_id: Optional[str]) -> dict:
    if location_id and actor.can_access_location(location_id):
        return {"location_id": location_id}
    return actor.scope_filter()


# ---- Ledger & History endpoints (defined BEFORE /{payment_id}) ----


@router.get("/client-ledger", summary="Client-wise Billed vs Received vs Outstanding ledger")
async def client_ledger(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    data = await finance_service.compute_client_ledger(
        _effective_scope(actor, location_id), start=start, end=end, customer_id=customer_id
    )
    return success_response(data=data)


@router.get("/staff-ledger", summary="Staff-wise Salary Due vs Paid vs Remaining ledger")
async def staff_ledger(
    month: Optional[str] = Query(None),
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    employee_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    if start and end and end < start:
        raise BadRequestException("End date cannot be before start date")
    data = await finance_service.compute_staff_ledger(
        _effective_scope(actor, location_id),
        month=month,
        start=start,
        end=end,
        location_id=location_id if (location_id and actor.can_access_location(location_id)) else None,
        employee_id=employee_id,
    )
    return success_response(data=data)


@router.get("/staff-statement", summary="Bank-statement style salary & payment statement for one staff member")
async def staff_statement(
    employee_id: str = Query(..., description="Staff member ID"),
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    month: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    if start and end and end < start:
        raise BadRequestException("End date cannot be before start date")
    emp = await _employees.get(employee_id)
    if emp is None:
        raise BadRequestException("Staff member not found")
    ensure_can_access(actor, emp.location_id)
    data = await finance_service.compute_staff_statement(
        emp, start=start, end=end, month=month
    )
    return success_response(data=data)


@router.get("/staff-statement/pdf", summary="Download staff payment statement PDF from server")
async def staff_statement_pdf(
    employee_id: str = Query(..., description="Staff member ID"),
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    month: Optional[str] = Query(None),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> Response:
    from app.models.location import Location
    from app.services.document_service import render_staff_payment_statement_pdf

    if start and end and end < start:
        raise BadRequestException("End date cannot be before start date")
    emp = await _employees.get(employee_id)
    if emp is None:
        raise BadRequestException("Staff member not found")
    ensure_can_access(actor, emp.location_id)
    stmt = await finance_service.compute_staff_statement(emp, start=start, end=end, month=month)
    loc = await Location.get(emp.location_id) if emp.location_id else None
    branch_info = {"city": loc.city, "pincode": loc.pincode, "phone": loc.phone} if loc else None
    pdf_bytes = await render_staff_payment_statement_pdf(stmt, branch_info=branch_info)
    clean_name = "".join(ch if ch.isalnum() else "_" for ch in emp.name).strip("_")
    p = stmt["period"]
    disp = "inline" if inline else "attachment"
    fname = f"staff_statement_{clean_name}_{p['start']}_to_{p['end']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/staff", summary="List staff salary payouts")
async def list_staff_payments(
    params: PaginationParams = Depends(pagination_params),
    employee_id: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    filters = _effective_scope(actor, location_id)
    if employee_id:
        filters["employee_id"] = employee_id
    if month:
        filters["month"] = month
    items, total = await _staff_payments.paginate(
        page=params.page,
        page_size=params.page_size,
        search=params.search,
        sort_by=params.sort_by or "date",
        sort_order=params.sort_direction,
        filters=filters or None,
    )
    return paginated_response(StaffPaymentResponse, items, total, params)


@router.post("/staff", status_code=201, summary="Record staff salary payment (supports partial)")
async def create_staff_payment(
    payload: StaffPaymentCreate,
    actor: ActorContext = Depends(require_permission("payments", "create")),
) -> dict:
    emp = await _employees.get(payload.employee_id)
    if emp is None:
        raise BadRequestException("Staff member not found")
    ensure_can_access(actor, emp.location_id)

    data = payload.model_dump(exclude_unset=True)
    pay_date = data.get("date") or today_ist()
    data["date"] = pay_date
    data.setdefault("month", f"{pay_date.year:04d}-{pay_date.month:02d}")
    data["location_id"] = emp.location_id
    data["employee_name"] = emp.name
    data["voucher_no"] = await next_staff_voucher_no(_db())
    if not data.get("paid_by") and actor.user:
        data["paid_by"] = actor.user.name

    doc = await _staff_payments.create(data, actor)
    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()
    return item_response(StaffPaymentResponse, doc, "Staff salary payment recorded")


@router.delete("/staff/{payout_id}", summary="Delete a staff salary payment")
async def delete_staff_payment(
    payout_id: str,
    actor: ActorContext = Depends(require_permission("payments", "delete")),
) -> dict:
    existing = await _staff_payments.get_or_404(payout_id)
    ensure_can_access(actor, existing.location_id)
    await _staff_payments.delete(payout_id, actor)
    await sync_all_counters(_db())
    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()
    return success_response(message="Staff payment deleted")


@router.get("/staff/{payout_id}/voucher-pdf", summary="Download official staff salary payout voucher PDF from server")
async def staff_voucher_pdf(
    payout_id: str,
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> Response:
    from app.services import payroll_service
    from app.services.document_service import render_staff_voucher_pdf

    payout = await _staff_payments.get_or_404(payout_id)
    ensure_can_access(actor, payout.location_id)
    emp = await _employees.get(payout.employee_id)

    eff_month = payout.month or f"{payout.date.year:04d}-{payout.date.month:02d}"
    salary_due = None
    total_paid = None
    remaining_amount = None
    if emp is not None:
        try:
            first, last, days = payroll_service.parse_month(eff_month)
            slip = await payroll_service.build_payslip(emp, first, last, days)
            salary_due = slip["summary"]["net_payable"]
            total_paid = slip["summary"]["paid_amount"]
            remaining_amount = slip["summary"]["remaining_amount"]
        except Exception:
            pass

    payload = {
        "voucher_no": payout.voucher_no,
        "employee_name": emp.name if emp else payout.employee_name,
        "code": emp.code if emp else None,
        "category": emp.category if emp else None,
        "month": eff_month,
        "amount": payout.amount,
        "date": payout.date.isoformat(),
        "mode": str(getattr(payout.mode, "value", payout.mode)),
        "transaction_id": payout.transaction_id,
        "paid_by": payout.paid_by,
        "note": payout.note,
        "salary_due": salary_due,
        "total_paid": total_paid,
        "remaining_amount": remaining_amount,
    }
    pdf_bytes = await render_staff_voucher_pdf(payload)
    safe_no = (payout.voucher_no or "voucher").replace(" ", "-").lower()
    safe_name = "".join(ch if ch.isalnum() else "-" for ch in str(payload["employee_name"] or "staff")).strip("-").lower()
    disp = "inline" if inline else "attachment"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{safe_no}-{safe_name}.pdf"'},
    )


@router.get("/history", summary="Unified incoming & outgoing transaction history")
async def payment_history(
    start: Optional[dt.date] = Query(None),
    end: Optional[dt.date] = Query(None),
    location_id: Optional[str] = Query(None),
    direction: str = Query("all"),
    mode: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    data = await finance_service.get_payment_history(
        _effective_scope(actor, location_id),
        start=start,
        end=end,
        direction=direction,
        mode=mode,
        search=search,
    )
    return success_response(data=data)


# ---- Client Payment Receipts CRUD ----


@router.get("", summary="List payments")
async def list_payments(
    params: PaginationParams = Depends(pagination_params),
    status: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    assignment_id: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    filters: dict = actor.scope_filter()
    if status is not None:
        filters["status"] = status
    if customer_id is not None:
        filters["customer_id"] = customer_id
    if assignment_id is not None:
        filters["assignment_id"] = assignment_id
    if location_id is not None and actor.can_access_location(location_id):
        filters["location_id"] = location_id
    items, total = await _payments.paginate(
        page=params.page,
        page_size=params.page_size,
        search=params.search,
        sort_by=params.sort_by or "date",
        sort_order=params.sort_direction,
        filters=filters or None,
    )
    return paginated_response(PaymentResponse, items, total, params)


@router.get("/{payment_id}", summary="Get payment / receipt")
async def get_payment(
    payment_id: str,
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> dict:
    doc = await _payments.get_or_404(payment_id)
    ensure_can_access(actor, doc.location_id)
    payload = PaymentResponse.model_validate(doc).model_dump(mode="json")
    payload["bill_no_formatted"] = format_bill_no(doc.bill_no)
    return success_response(data=payload)


@router.post("", status_code=201, summary="Record client payment & generate receipt")
async def create_payment(
    payload: PaymentCreate,
    actor: ActorContext = Depends(require_permission("payments", "create")),
) -> dict:
    customer = await _customers.get(payload.customer_id)
    if customer is None:
        raise BadRequestException("Customer not found")
    ensure_can_access(actor, customer.location_id)

    data = payload.model_dump(exclude_unset=True)
    data["location_id"] = customer.location_id
    data["customer_name"] = customer.name
    data.setdefault("date", today_ist())
    data["receipt_no"] = await next_receipt_no(_db())
    if not data.get("received_by") and actor.user:
        data["received_by"] = actor.user.name

    if payload.assignment_id and not data.get("bill_no"):
        asg = await Assignment.get(payload.assignment_id)
        if asg and asg.bill_no is not None:
            data["bill_no"] = asg.bill_no

    doc = await _payments.create(data, actor)
    if doc.assignment_id:
        await finance_service.sync_assignment_payment_status(doc.assignment_id)

    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()

    resp_data = PaymentResponse.model_validate(doc).model_dump(mode="json")
    resp_data["bill_no_formatted"] = format_bill_no(doc.bill_no)
    return success_response(data=resp_data, message="Payment receipt recorded")


@router.put("/{payment_id}", summary="Update payment")
async def update_payment(
    payment_id: str,
    payload: PaymentUpdate,
    actor: ActorContext = Depends(require_permission("payments", "update")),
) -> dict:
    existing = await _payments.get_or_404(payment_id)
    ensure_can_access(actor, existing.location_id)
    doc = await _payments.update(payment_id, payload.model_dump(exclude_unset=True), actor)
    if doc.assignment_id:
        await finance_service.sync_assignment_payment_status(doc.assignment_id)
    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()
    return item_response(PaymentResponse, doc, "Payment updated")


@router.delete("/{payment_id}", summary="Delete payment")
async def delete_payment(
    payment_id: str,
    actor: ActorContext = Depends(require_permission("payments", "delete")),
) -> dict:
    existing = await _payments.get_or_404(payment_id)
    ensure_can_access(actor, existing.location_id)
    asg_id = existing.assignment_id
    await _payments.delete(payment_id, actor)
    await sync_all_counters(_db())
    if asg_id:
        await finance_service.sync_assignment_payment_status(asg_id)
    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()
    return success_response(message="Payment deleted")


@router.get("/{payment_id}/receipt-pdf", summary="Download official client payment receipt PDF from server")
async def client_receipt_pdf(
    payment_id: str,
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("payments", "view")),
) -> Response:
    from app.models.location import Location
    from app.services.document_service import render_client_receipt_pdf

    doc = await _payments.get_or_404(payment_id)
    ensure_can_access(actor, doc.location_id)
    cust = await _customers.get(doc.customer_id)
    loc = await Location.get(doc.location_id) if doc.location_id else None

    ledger = await finance_service.compute_client_ledger(
        {"location_id": doc.location_id} if doc.location_id else {},
        customer_id=doc.customer_id,
    )
    cust_row = next((c for c in ledger.get("customers", []) if c["customer_id"] == doc.customer_id), None)

    payload = {
        "receipt_no": doc.receipt_no,
        "customer_name": cust.name if cust else doc.customer_name,
        "phone": cust.phone if cust else None,
        "location_name": loc.name if loc else None,
        "branch_city": loc.city if loc else None,
        "branch_pincode": loc.pincode if loc else None,
        "branch_phone": loc.phone if loc else None,
        "bill_no": doc.bill_no,
        "bill_no_formatted": format_bill_no(doc.bill_no),
        "amount": doc.amount,
        "date": doc.date.isoformat(),
        "mode": str(getattr(doc.mode, "value", doc.mode)),
        "transaction_id": doc.transaction_id,
        "note": doc.note,
        "received_by": doc.received_by,
        "invoiced_amount": cust_row.get("invoiced_amount") if cust_row else None,
        "total_received": cust_row.get("received_amount") if cust_row else None,
        "outstanding_amount": cust_row.get("outstanding_amount") if cust_row else None,
    }
    pdf_bytes = await render_client_receipt_pdf(payload)
    safe_no = (doc.receipt_no or "receipt").replace(" ", "-").lower()
    safe_cust = "".join(ch if ch.isalnum() else "-" for ch in str(payload["customer_name"] or "client")).strip("-").lower()
    disp = "inline" if inline else "attachment"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{safe_no}-{safe_cust}.pdf"'},
    )
