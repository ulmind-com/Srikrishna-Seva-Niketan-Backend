"""Firm & staff operating expense endpoints — location-scoped & synced with Reports and Payments."""

from __future__ import annotations

import datetime as dt
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query, Response

from app.api.helpers import item_response, paginated_response
from app.core.pagination import PaginationParams, pagination_params
from app.core.responses import success_response
from app.dependencies.auth import ActorContext, require_permission
from app.dependencies.scoping import ensure_can_access, resolve_create_location
from app.models.employee import Employee
from app.models.finance import Expense
from app.models.location import Location
from app.schemas.finance import ExpenseCreate, ExpenseResponse, ExpenseUpdate
from app.services import finance_service
from app.services.crud import CrudService
from app.services.dashboard_service import invalidate_dashboard_cache
from app.utils.bill_number import next_expense_voucher_no, sync_all_counters
from app.utils.ist_time import today_ist

router = APIRouter(prefix="/expenses", tags=["Expenses"])

_expenses = CrudService(
    Expense,
    entity="expense",
    search_fields=("category", "note", "voucher_no", "employee_name", "transaction_id"),
)


def _db():
    try:
        from app.database.connection import get_database
        return get_database()
    except Exception:
        return Expense.get_motor_collection().database


def _effective_scope(actor: ActorContext, location_id: Optional[str]) -> dict:
    if location_id and actor.can_access_location(location_id):
        return {"location_id": location_id}
    return actor.scope_filter()


@router.get("/summary", summary="Date-wise & category-wise expense ledger (operating + duty expenses)")
async def expenses_summary(
    start_date: Optional[dt.date] = Query(None),
    end_date: Optional[dt.date] = Query(None),
    category: Optional[str] = Query(None),
    employee_id: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    actor: ActorContext = Depends(require_permission("expenses", "view")),
) -> dict:
    data = await finance_service.compute_expense_ledger(
        scope=_effective_scope(actor, location_id),
        start=start_date,
        end=end_date,
        category=category,
        employee_id=employee_id,
        mode=mode,
        search=search,
    )
    return success_response(data=data)


@router.get("/ledger/pdf", summary="Export date-wise Expense Statement PDF from server")
async def expenses_ledger_pdf(
    start_date: Optional[dt.date] = Query(None),
    end_date: Optional[dt.date] = Query(None),
    category: Optional[str] = Query(None),
    employee_id: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("expenses", "view")),
) -> Response:
    from app.services.document_service import render_expense_statement_pdf

    ledger = await finance_service.compute_expense_ledger(
        scope=_effective_scope(actor, location_id),
        start=start_date,
        end=end_date,
        category=category,
        employee_id=employee_id,
        mode=mode,
        search=search,
    )
    branch_name = "All Branches"
    if location_id and ObjectId.is_valid(location_id):
        loc = await Location.get(location_id)
        if loc:
            branch_name = loc.name
    pdf_bytes = await render_expense_statement_pdf(
        ledger=ledger,
        start=start_date.isoformat() if start_date else "Start",
        end=end_date.isoformat() if end_date else today_ist().isoformat(),
        branch_name=branch_name,
    )
    disp = "inline" if inline else "attachment"
    fname = f"expense_statement_{start_date or 'all'}_to_{end_date or today_ist().isoformat()}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("", summary="List expenses")
async def list_expenses(
    params: PaginationParams = Depends(pagination_params),
    category: Optional[str] = Query(None),
    location_id: Optional[str] = Query(None),
    employee_id: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),
    start_date: Optional[dt.date] = Query(None),
    end_date: Optional[dt.date] = Query(None),
    actor: ActorContext = Depends(require_permission("expenses", "view")),
) -> dict:
    filters: dict = _effective_scope(actor, location_id)
    if category is not None and category != "all":
        filters["category"] = category
    if employee_id is not None and employee_id != "all":
        filters["employee_id"] = employee_id
    if mode is not None and mode != "all":
        filters["mode"] = mode
    if start_date or end_date:
        dr: dict = {}
        if start_date:
            dr["$gte"] = dt.datetime.combine(start_date, dt.time.min)
        if end_date:
            dr["$lte"] = dt.datetime.combine(end_date, dt.time.max)
        filters["date"] = dr
    items, total = await _expenses.paginate(
        page=params.page,
        page_size=params.page_size,
        search=params.search,
        sort_by=params.sort_by or "date",
        sort_order=params.sort_direction,
        filters=filters or None,
    )
    return paginated_response(ExpenseResponse, items, total, params)


@router.get("/{expense_id}/voucher-pdf", summary="Download official Expense Payment Voucher PDF from server")
async def expense_voucher_pdf(
    expense_id: str,
    inline: bool = Query(False),
    actor: ActorContext = Depends(require_permission("expenses", "view")),
) -> Response:
    from app.services.document_service import render_expense_voucher_pdf

    doc = await _expenses.get_or_404(expense_id)
    ensure_can_access(actor, doc.location_id)
    loc = await Location.get(doc.location_id) if doc.location_id and ObjectId.is_valid(doc.location_id) else None
    payload = {
        "voucher_no": doc.voucher_no or f"EXP-{str(doc.id)[-5:].upper()}",
        "category": doc.category,
        "amount": doc.amount,
        "date": doc.date.isoformat() if doc.date else today_ist().isoformat(),
        "mode": str(getattr(doc.mode, "value", doc.mode or "cash")),
        "transaction_id": doc.transaction_id,
        "employee_name": doc.employee_name,
        "paid_by": doc.paid_by,
        "location_name": loc.name if loc else "Branch",
        "branch_city": loc.city if loc else None,
        "branch_pincode": loc.pincode if loc else None,
        "branch_phone": loc.phone if loc else None,
        "note": doc.note,
    }
    pdf_bytes = await render_expense_voucher_pdf(payload)
    safe_no = payload["voucher_no"].replace(" ", "-").lower()
    disp = "inline" if inline else "attachment"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{safe_no}.pdf"'},
    )


@router.get("/{expense_id}", summary="Get expense")
async def get_expense(
    expense_id: str,
    actor: ActorContext = Depends(require_permission("expenses", "view")),
) -> dict:
    doc = await _expenses.get_or_404(expense_id)
    ensure_can_access(actor, doc.location_id)
    return item_response(ExpenseResponse, doc)


@router.post("", status_code=201, summary="Record expense")
async def create_expense(
    payload: ExpenseCreate,
    actor: ActorContext = Depends(require_permission("expenses", "create")),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    data["location_id"] = resolve_create_location(actor, data.get("location_id"))
    data.setdefault("date", today_ist())
    data["voucher_no"] = await next_expense_voucher_no(_db())

    emp_id = data.get("employee_id")
    if emp_id and ObjectId.is_valid(emp_id):
        emp = await Employee.get(emp_id)
        if emp:
            data["employee_name"] = emp.name
    else:
        data.pop("employee_id", None)

    if not data.get("paid_by") and actor.user:
        data["paid_by"] = actor.user.name

    doc = await _expenses.create(data, actor)
    invalidate_dashboard_cache()
    return item_response(ExpenseResponse, doc, "Expense recorded")


@router.put("/{expense_id}", summary="Update expense")
async def update_expense(
    expense_id: str,
    payload: ExpenseUpdate,
    actor: ActorContext = Depends(require_permission("expenses", "update")),
) -> dict:
    existing = await _expenses.get_or_404(expense_id)
    ensure_can_access(actor, existing.location_id)
    data = payload.model_dump(exclude_unset=True)
    if "location_id" in data and data["location_id"]:
        ensure_can_access(actor, data["location_id"])
    if "employee_id" in data:
        emp_id = data.get("employee_id")
        if emp_id and ObjectId.is_valid(emp_id):
            emp = await Employee.get(emp_id)
            data["employee_name"] = emp.name if emp else None
        else:
            data["employee_id"] = None
            data["employee_name"] = None
    doc = await _expenses.update(expense_id, data, actor)
    invalidate_dashboard_cache()
    return item_response(ExpenseResponse, doc, "Expense updated")


@router.delete("/{expense_id}", summary="Delete expense")
async def delete_expense(
    expense_id: str,
    actor: ActorContext = Depends(require_permission("expenses", "delete")),
) -> dict:
    existing = await _expenses.get_or_404(expense_id)
    ensure_can_access(actor, existing.location_id)
    await _expenses.delete(expense_id, actor)
    await sync_all_counters(_db())
    invalidate_dashboard_cache()
    return success_response(message="Expense deleted")
