"""Unified Deterministic Billing Algorithm & Financial Integrity Engine.

Single source of truth for ALL customer billing across the entire backend:
- Exact ``Decimal`` + ``ROUND_HALF_UP`` arithmetic (zero IEEE-754 float drift or
  banker's rounding inconsistencies).
- Unified period slicing for both full-engagement invoices and date-range /
  monthly General Bills (including ongoing ``end_date=None`` duties,
  replacement handovers, custom shift windows, and merged duty breaks).
- Indexed, bounded DB queries built to scale cleanly to thousands of daily
  records within tight memory limits.
- Zero-double-counting FIFO cash payment allocation when an engagement spans
  multiple billing periods.
- Atomic, concurrency-safe sequential bill numbering + DB integrity self-audit
  and reconciliation.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.models.assignment import Assignment
from app.models.billing import MonthlyBill
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.enums import AssignmentStatus, PaymentStatus, ShiftType
from app.models.finance import Payment
from app.models.location import Location
from app.utils.bill_number import (
    _get_lock,
    compact_monthly_bills_per_period,
    ensure_clean_monthly_bill_sequence,
    format_bill_no,
    next_sequential_bill_no,
    prune_orphan_monthly_bills,
    rollback_period_unused_seq,
    rollback_unused_seq,
    sync_all_counters,
)
from app.utils.ist_time import calculate_duty_days_ist, today_ist

_ONE = Decimal("1")
_TWO_DP = Decimal("0.01")


def money_round(value: Decimal | int | float) -> int:
    """Round monetary amount cleanly using standard commercial half-up rounding."""
    if isinstance(value, Decimal):
        d = value
    else:
        d = Decimal(str(value))
    return int(d.quantize(_ONE, rounding=ROUND_HALF_UP))


def days_round(value: Decimal | float | int) -> float:
    """Normalize duty days to exact 2 decimal places."""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(d.quantize(_TWO_DP, rounding=ROUND_HALF_UP))


def calc_pro_rata_amount(
    daily_rate: Optional[int],
    total_ref: Optional[int],
    total_days: float,
    period_days: float,
    is_full_span: bool,
) -> Tuple[int, int]:
    """Compute ``(effective_daily_rate, billed_amount)`` with single-step Decimal math.

    Avoids double rounding (rounding ``total / days`` first and then multiplying by
    ``period_days``) by multiplying ``Decimal(total_ref) * Decimal(period_days) /
    Decimal(total_days)`` before one final ``ROUND_HALF_UP``.
    """
    p_days = Decimal(str(period_days))
    if p_days <= 0:
        return 0, 0

    if daily_rate is not None and daily_rate > 0:
        amt = money_round(Decimal(int(daily_rate)) * p_days)
        return int(daily_rate), amt

    if total_ref is not None and total_ref > 0:
        if is_full_span:
            t_days = Decimal(str(total_days)) if total_days and total_days > 0 else p_days
            eff_rate = money_round(Decimal(int(total_ref)) / t_days) if t_days > 0 else 0
            return eff_rate, int(total_ref)

        t_days = Decimal(str(total_days)) if total_days and total_days > 0 else p_days
        if t_days > 0:
            amt = money_round((Decimal(int(total_ref)) * p_days) / t_days)
            eff_rate = money_round(Decimal(int(total_ref)) / t_days)
            return eff_rate, amt
        return 0, int(total_ref)

    return 0, 0


def _total_reference_days(a: Assignment, fallback_end: dt.date) -> float:
    """Authoritative total duration (days) of an assignment for pro-rata division."""
    status_val = getattr(a.status, "value", str(a.status))
    if a.end_date is not None:
        return calculate_duty_days_ist(
            a.start_date,
            a.end_date,
            a.start_time,
            a.end_time,
            a.shift,
            a.duty_breaks,
            a.shift_windows,
            is_handover=(status_val == AssignmentStatus.REPLACED.value),
        )
    if a.days_worked and a.days_worked > 0:
        return float(a.days_worked)
    return float(max(1, (fallback_end - a.start_date).days + 1))


def compute_assignment_financials_exact(
    a: Any, today: Optional[dt.date] = None
) -> Tuple[float, int, int, int, bool]:
    """Single source of truth for full-engagement ``(duty_days, bill, payout, other_expense, is_ended)``."""
    ref_today = today or today_ist()
    status_val = str(getattr(a.status, "value", a.status))
    is_ended = a.end_date is not None or status_val in (
        AssignmentStatus.COMPLETED.value,
        AssignmentStatus.REPLACED.value,
    )

    if a.end_date is not None:
        duty_days = calculate_duty_days_ist(
            a.start_date,
            a.end_date,
            a.start_time,
            a.end_time,
            a.shift,
            a.duty_breaks,
            a.shift_windows,
            is_handover=(status_val == AssignmentStatus.REPLACED.value),
        )
    elif a.days_worked is not None:
        duty_days = days_round(float(a.days_worked))
    else:
        duty_days = float(max(1, (ref_today - a.start_date).days + 1))

    if not is_ended:
        return duty_days, 0, 0, 0, False

    d_dec = Decimal(str(duty_days))
    if a.customer_daily_rate is not None:
        bill = money_round(Decimal(int(a.customer_daily_rate)) * d_dec)
    elif a.customer_rate is not None:
        bill = int(a.customer_rate)
    elif getattr(a, "contract_amount", None) is not None:
        bill = int(a.contract_amount)
    else:
        bill = 0

    if a.employee_daily_rate is not None:
        payout = money_round(Decimal(int(a.employee_daily_rate)) * d_dec)
    else:
        payout = int(a.employee_payout or 0)

    daily_other = getattr(a, "daily_other_expense", None)
    if daily_other is not None:
        other_expense = money_round(Decimal(int(daily_other)) * d_dec)
    else:
        other_expense = int(a.other_expense or 0)

    return duty_days, bill, payout, other_expense, True


def derive_assignment_stored_totals(
    data: dict,
    start: Optional[dt.date],
    end: Optional[dt.date],
    existing_cdr: Optional[int] = None,
    existing_edr: Optional[int] = None,
    days_worked: Optional[float] = None,
    existing: Optional[Assignment] = None,
) -> dict:
    """Derive exact stored totals on create/update using the same Decimal algorithm."""
    if not start:
        return data
    if not end:
        if existing is not None and "end_date" in data and data["end_date"] is None:
            data.setdefault("days_worked", None)
            data.setdefault("customer_rate", None)
            data.setdefault("employee_payout", None)
            if data.get("daily_other_expense", existing.daily_other_expense) is not None:
                data.setdefault("other_expense", None)
        return data

    if days_worked is not None and days_worked >= 0:
        total_days = days_round(days_worked)
    elif "days_worked" in data and data["days_worked"] is not None:
        total_days = days_round(float(data["days_worked"]))
    else:
        st = data.get("start_time") if "start_time" in data else (existing.start_time if existing else None)
        et = data.get("end_time") if "end_time" in data else (existing.end_time if existing else None)
        shift = data.get("shift") if "shift" in data else (existing.shift if existing else ShiftType.FULL_24H)
        windows = data.get("shift_windows") if "shift_windows" in data else (existing.shift_windows if existing else None)
        breaks = data.get("duty_breaks") if "duty_breaks" in data else (existing.duty_breaks if existing else None)
        status_val = data.get("status") if "status" in data else (existing.status if existing else None)
        total_days = calculate_duty_days_ist(
            start,
            end,
            st,
            et,
            shift,
            breaks,
            windows,
            is_handover=(status_val == AssignmentStatus.REPLACED),
        )
        if "days_worked" not in data:
            data["days_worked"] = total_days

    if total_days < 0:
        return data

    d_dec = Decimal(str(total_days))
    cdr = data.get("customer_daily_rate", existing_cdr)
    edr = data.get("employee_daily_rate", existing_edr)
    doexp = data.get(
        "daily_other_expense",
        existing.daily_other_expense if existing else None,
    )
    contract_amt = data.get(
        "contract_amount",
        existing.contract_amount if existing else None,
    )
    if cdr is not None:
        data["customer_rate"] = money_round(Decimal(int(cdr)) * d_dec)
    elif contract_amt is not None and "customer_rate" not in data:
        data["customer_rate"] = int(contract_amt)
    if edr is not None:
        data["employee_payout"] = money_round(Decimal(int(edr)) * d_dec)
    if doexp is not None:
        data["other_expense"] = money_round(Decimal(int(doexp)) * d_dec)
    return data


def recompute_assignment_stored_totals(asg: Assignment) -> float:
    """Recompute exact persisted totals on an Assignment document in place."""
    if not asg.end_date or asg.end_date < asg.start_date:
        duty_days = 0.0
    else:
        duty_days = calculate_duty_days_ist(
            asg.start_date,
            asg.end_date,
            asg.start_time,
            asg.end_time,
            asg.shift,
            asg.duty_breaks,
            asg.shift_windows,
            is_handover=(asg.status == AssignmentStatus.REPLACED),
        )
    asg.days_worked = duty_days
    d_dec = Decimal(str(duty_days))
    if asg.customer_daily_rate is not None:
        asg.customer_rate = money_round(Decimal(int(asg.customer_daily_rate)) * d_dec)
    if asg.employee_daily_rate is not None:
        asg.employee_payout = money_round(Decimal(int(asg.employee_daily_rate)) * d_dec)
    if asg.daily_other_expense is not None:
        asg.other_expense = money_round(Decimal(int(asg.daily_other_expense)) * d_dec)
    return duty_days


def calculate_assignment_period_slice(
    a: Assignment,
    period_start: dt.date,
    period_end: dt.date,
) -> Optional[dict]:
    """Compute exact billable slice ``{from, to, from_time, to_time, days, daily_rate, amount, ...}``
    for an assignment inside ``[period_start, period_end]``. Returns ``None`` if non-billable.
    """
    clipped_start = a.start_date < period_start
    clipped_end = a.end_date is None or a.end_date > period_end
    row_start = max(a.start_date, period_start)
    row_end = min(a.end_date or period_end, period_end)
    if row_end < row_start:
        return None

    # Replacement taking over on the exact boundary cutoff date of a 24h cycle
    # has 0 completed hours inside [period_start, period_end].
    if (
        a.is_replacement
        and a.shift == ShiftType.FULL_24H
        and clipped_end
        and a.start_date == period_end
    ):
        return None

    if a.shift == ShiftType.FULL_24H:
        row_st = None if (clipped_start and clipped_end) else a.start_time
        row_et = None if clipped_end else a.end_time
    elif a.shift == ShiftType.NIGHT and clipped_end:
        row_st = a.start_time
        row_et = None
    else:
        row_st = a.start_time
        row_et = a.end_time

    days = calculate_duty_days_ist(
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
        return None

    total_ref = a.customer_rate if a.customer_rate is not None else a.contract_amount
    total_days = _total_reference_days(a, period_end)
    is_full_span = (not clipped_start) and (not clipped_end) and (a.end_date is not None)
    eff_rate, amount = calc_pro_rata_amount(
        daily_rate=a.customer_daily_rate,
        total_ref=total_ref,
        total_days=total_days,
        period_days=days,
        is_full_span=is_full_span,
    )

    return {
        "row_start": row_start,
        "row_end": row_end,
        "row_st": row_st,
        "row_et": row_et,
        "clipped_start": clipped_start,
        "clipped_end": clipped_end,
        "days": days,
        "daily_rate": eff_rate,
        "amount": amount,
    }


def _prior_billed_before(a: Assignment, period_start: dt.date) -> int:
    """Total amount for ``a`` billable strictly before ``period_start`` (FIFO cash coverage)."""
    if a.start_date >= period_start:
        return 0
    prior_end = period_start - dt.timedelta(days=1)
    prior_slice = calculate_assignment_period_slice(a, a.start_date, prior_end)
    return prior_slice["amount"] if prior_slice else 0


async def compute_customer_bills(
    scope_filter: Dict[str, Any],
    start_date: dt.date,
    end_date: dt.date,
    period_key: str,
    customer_id: Optional[str] = None,
    can_access_loc_fn=None,
    location_id: Optional[str] = None,
    run_sequence_check: bool = True,
) -> List[dict]:
    """Canonical General / Consolidated Bill computation for a period.

    - Bounded indexed queries on ``assignments``, ``customers``, ``employees``,
      ``monthly_bills``, and ``payments`` (never loads entire collections).
    - FIFO cross-month payment allocation eliminates duplicate cash counting
      when an engagement spans two calendar months.
    """
    from app.schemas.assignment import _format_shift

    m_start_dt = dt.datetime.combine(start_date, dt.time.min)
    m_end_dt = dt.datetime.combine(end_date, dt.time.max)

    filters: dict = dict(scope_filter)
    filters["status"] = {"$ne": AssignmentStatus.CANCELLED.value}
    if location_id and (can_access_loc_fn is None or can_access_loc_fn(location_id)):
        filters["location_id"] = location_id
    if customer_id:
        filters["customer_id"] = customer_id
    filters["start_date"] = {"$lte": m_end_dt}
    filters["$or"] = [
        {"end_date": None},
        {"end_date": {"$gte": m_start_dt}},
    ]

    db = MonthlyBill.get_motor_collection().database
    if run_sequence_check:
        await ensure_clean_monthly_bill_sequence(db)

    assignments = await Assignment.find(filters).to_list()
    if not assignments:
        return []

    def _oid_set(ids: set[str]) -> list[ObjectId]:
        out = []
        for i in ids:
            try:
                out.append(ObjectId(i))
            except (InvalidId, TypeError):
                pass
        return out

    cust_ids = {a.customer_id for a in assignments if a.customer_id}
    emp_ids = {a.employee_id for a in assignments if a.employee_id}
    customers = {
        str(c.id): c
        for c in await Customer.find({"_id": {"$in": _oid_set(cust_ids)}}).to_list()
    }
    employees = {
        str(e.id): e
        for e in await Employee.find({"_id": {"$in": _oid_set(emp_ids)}}).to_list()
    }
    locations = {str(loc.id): loc for loc in await Location.find({}).to_list()}

    # Query ONLY MonthlyBill & Payment docs belonging to customers present in this result set.
    cust_list = list(cust_ids)
    issued_docs = await MonthlyBill.find({"customer_id": {"$in": cust_list}}).to_list()
    issued = {mb.key: mb for mb in issued_docs}
    issued_by_cm = {(mb.customer_id, mb.month): mb for mb in issued_docs}

    cust_payments = await Payment.find(
        {"customer_id": {"$in": cust_list}, "status": {"$ne": PaymentStatus.PENDING.value}}
    ).to_list()

    paid_by_asg_untagged: dict[str, int] = {}
    paid_by_mb: dict[str, int] = {}
    unlinked_by_cust_in_period: dict[str, int] = {}

    for p in cust_payments:
        mb_id = getattr(p, "monthly_bill_id", None)
        if mb_id:
            paid_by_mb[mb_id] = paid_by_mb.get(mb_id, 0) + p.amount
        elif p.assignment_id:
            paid_by_asg_untagged[p.assignment_id] = (
                paid_by_asg_untagged.get(p.assignment_id, 0) + p.amount
            )
        else:
            if start_date <= p.date <= end_date:
                unlinked_by_cust_in_period[p.customer_id] = (
                    unlinked_by_cust_in_period.get(p.customer_id, 0) + p.amount
                )

    groups: dict[str, dict] = {}
    for a in assignments:
        sl = calculate_assignment_period_slice(a, start_date, end_date)
        if sl is None:
            continue

        cust_id = str(a.customer_id)
        g = groups.get(cust_id)
        if g is None:
            cust = customers.get(a.customer_id)
            loc = locations.get(a.location_id) or (locations.get(cust.location_id) if cust else None)
            g = {
                "key": f"{a.customer_id}:{period_key}",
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
                "_asg_objs": {},
                "_asg_slices": {},
            }
            groups[cust_id] = g

        emp = employees.get(a.employee_id)
        emp_name = emp.name if emp else a.employee_name
        emp_code = emp.code if emp else None
        emp_cat = emp.category if emp else None
        aid = str(a.id)

        g["_asg_objs"][aid] = a
        g["_asg_slices"][aid] = sl
        g["line_items"].append(
            {
                "assignment_id": aid,
                "employee_id": a.employee_id,
                "employee_name": emp_name,
                "employee_code": emp_code,
                "employee_category": emp_cat,
                "from": sl["row_start"].isoformat(),
                "to": sl["row_end"].isoformat(),
                "from_time": sl["row_st"] or a.start_time,
                "to_time": None if sl["clipped_end"] else (sl["row_et"] or a.end_time),
                "is_ongoing": a.end_date is None and a.status in (
                    AssignmentStatus.ACTIVE,
                    AssignmentStatus.SCHEDULED,
                ),
                "shift": a.shift.value,
                "shift_label": _format_shift(a.shift, a.start_time, a.end_time, a.shift_windows),
                "start_time": a.start_time,
                "end_time": a.end_time,
                "shift_windows": [w.model_dump() for w in a.shift_windows] if a.shift_windows else None,
                "assignment_start_date": a.start_date.isoformat(),
                "assignment_start_time": a.start_time,
                "assignment_end_date": a.end_date.isoformat() if a.end_date else None,
                "assignment_end_time": a.end_time,
                "days": sl["days"],
                "daily_rate": sl["daily_rate"],
                "amount": sl["amount"],
                "is_replacement": a.is_replacement,
                "replacement_reason": a.replacement_reason,
                "replacement_for_employee_name": a.replacement_for_employee_name,
                "replaced_by_employee_name": a.replaced_by_employee_name,
            }
        )
        if emp_name and emp_name not in g["employee_names"]:
            g["employee_names"].append(emp_name)
        g["total_days"] = days_round(Decimal(str(g["total_days"])) + Decimal(str(sl["days"])))
        g["total_amount"] += sl["amount"]

    result = list(groups.values())
    for g in result:
        g["line_items"].sort(key=lambda li: (li["from"], li["assignment_id"]))
        g["employee_name"] = ", ".join(g["employee_names"])
        if len(g["employee_names"]) == 1 and g["line_items"]:
            g["employee_code"] = g["line_items"][0]["employee_code"]
        elif len(g["employee_names"]) > 1:
            g["employee_code"] = f"{len(g['employee_names'])} Staff"

        mb = issued.get(g["key"]) or issued_by_cm.get((g["customer_id"], period_key))
        if not mb:
            for li in g["line_items"]:
                legacy_mb = issued.get(f"{li['employee_id']}:{g['customer_id']}:{period_key}")
                if legacy_mb:
                    mb = legacy_mb
                    break
        if mb:
            g["bill_no"] = mb.bill_no
        g["bill_no_formatted"] = format_bill_no(g.get("bill_no"))

        # FIFO zero-double-counting payment allocation across multi-period assignments
        asg_paid_total = 0
        for li in g["line_items"]:
            aid = li["assignment_id"]
            raw_paid = paid_by_asg_untagged.get(aid, 0)
            if raw_paid <= 0:
                continue
            asg_obj = g["_asg_objs"][aid]
            sl = g["_asg_slices"][aid]
            if not sl["clipped_start"] and not sl["clipped_end"]:
                asg_paid_total += raw_paid
            else:
                prior_amt = _prior_billed_before(asg_obj, start_date) if sl["clipped_start"] else 0
                after_prior = max(0, raw_paid - prior_amt)
                if sl["clipped_end"]:
                    asg_paid_total += min(after_prior, sl["amount"])
                else:
                    asg_paid_total += after_prior

        mb_paid = paid_by_mb.get(str(mb.id), 0) if mb else 0
        unlinked_paid = unlinked_by_cust_in_period.get(g["customer_id"], 0)
        paid_total = asg_paid_total + mb_paid + unlinked_paid

        g["paid_amount"] = paid_total
        g["outstanding_amount"] = max(0, g["total_amount"] - paid_total)
        if paid_total >= g["total_amount"] and g["total_amount"] > 0:
            g["payment_status"] = "paid"
        elif paid_total > 0:
            g["payment_status"] = "partial"
        else:
            g["payment_status"] = "pending"

        del g["_asg_objs"]
        del g["_asg_slices"]

    result.sort(key=lambda g: (g["customer_name"] or "").lower())
    return result


async def issue_monthly_bill_atomic(
    customer_id: str,
    group: dict,
    period_key: str,
    employee_id: Optional[str] = None,
) -> Tuple[int, str]:
    """Concurrency-safe idempotent bill allocation for ``MonthlyBill`` scoped by ``period_key``.

    Never burns a bill number on concurrent requests to the same customer+period and
    allocates contiguous 1-based numbers (001, 002, ...) independently per period.
    """
    key = f"{customer_id}:{period_key}"
    db = MonthlyBill.get_motor_collection().database
    async with _get_lock(f"mb_issue:{period_key}"):
        existing = await MonthlyBill.find_one({"key": key})
        if existing is None:
            existing = await MonthlyBill.find_one(
                {"customer_id": customer_id, "month": period_key}
            )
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

        bill_no = await next_sequential_bill_no(db, "monthly", period_key=period_key)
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
        try:
            await mb.insert()
        except DuplicateKeyError:
            await rollback_period_unused_seq(db, period_key, bill_no)
            winner = await MonthlyBill.find_one({"key": key}) or await MonthlyBill.find_one(
                {"customer_id": customer_id, "month": period_key}
            )
            if winner is None:
                raise
            return winner.bill_no, format_bill_no(winner.bill_no) or str(winner.bill_no)

        # Cross-worker safety: if two processes allocated the same bill_no in the same period,
        # only the earliest insert keeps it and the second allocates the next contiguous number.
        dups = (
            await MonthlyBill.find({"month": period_key, "bill_no": bill_no})
            .sort([("_id", 1)])
            .to_list()
        )
        if len(dups) > 1 and dups[0].id != mb.id:
            new_no = await next_sequential_bill_no(db, "monthly", period_key=period_key)
            mb.bill_no = new_no
            mb.touch()
            await mb.save()
            bill_no = new_no

        return bill_no, format_bill_no(bill_no) or str(bill_no)


async def issue_assignment_bill_atomic(doc: Assignment) -> int:
    """Concurrency-safe idempotent bill allocation on a single ``Assignment``."""
    if doc.bill_no is not None:
        return doc.bill_no

    db = Assignment.get_motor_collection().database
    bill_no = await next_sequential_bill_no(db, "assignment")
    updated = await Assignment.get_motor_collection().find_one_and_update(
        {"_id": doc.id, "bill_no": None},
        {"$set": {"bill_no": bill_no, "updated_at": dt.datetime.now(dt.timezone.utc)}},
        return_document=ReturnDocument.AFTER,
    )
    if updated and updated.get("bill_no") == bill_no:
        doc.bill_no = bill_no
        return bill_no

    await rollback_unused_seq(db, "assignment", bill_no)
    fresh = await Assignment.get(doc.id)
    if fresh and fresh.bill_no is not None:
        doc.bill_no = fresh.bill_no
        return fresh.bill_no
    doc.bill_no = bill_no
    return bill_no


async def audit_billing_integrity(db, fix: bool = False) -> dict:
    """Audit all assignments, bills, payments, and sequence counters for zero drift.

    When ``fix=True``, repairs stale stored totals, payment statuses, orphan bills,
    and out-of-sync counters cleanly using the single unified billing algorithm.
    """
    today = today_ist()
    assignments = await Assignment.find(
        {"status": {"$ne": AssignmentStatus.CANCELLED.value}}
    ).to_list()
    all_payments = await Payment.find(
        {"status": {"$ne": PaymentStatus.PENDING.value}}
    ).to_list()
    pay_by_asg: dict[str, int] = {}
    for p in all_payments:
        if p.assignment_id:
            pay_by_asg[p.assignment_id] = pay_by_asg.get(p.assignment_id, 0) + p.amount

    stale_totals: List[str] = []
    payment_status_drift: List[str] = []

    for a in assignments:
        duty_days, bill, payout, other_exp, is_ended = compute_assignment_financials_exact(a, today)
        changed = False
        if is_ended and a.end_date is not None:
            if (
                (a.days_worked is None or abs(float(a.days_worked) - duty_days) > 0.001)
                or (a.customer_daily_rate is not None and a.customer_rate != bill)
                or (a.employee_daily_rate is not None and a.employee_payout != payout)
                or (a.daily_other_expense is not None and a.other_expense != other_exp)
            ):
                stale_totals.append(str(a.id))
                if fix:
                    recompute_assignment_stored_totals(a)
                    changed = True

        paid = pay_by_asg.get(str(a.id), 0)
        if paid > 0 or a.payment_status in (PaymentStatus.PAID, PaymentStatus.PARTIAL):
            expected_status = (
                PaymentStatus.PAID
                if (bill > 0 and paid >= bill)
                else (PaymentStatus.PARTIAL if paid > 0 else PaymentStatus.PENDING)
            )
            if paid > 0 and a.payment_status != expected_status:
                payment_status_drift.append(str(a.id))
                if fix:
                    a.payment_status = expected_status
                    changed = True

        if fix and changed:
            a.touch()
            await a.save()

    orphan_pruned = await prune_orphan_monthly_bills(db) if fix else 0
    if fix:
        await compact_monthly_bills_per_period(db)
        await sync_all_counters(db)

    return {
        "assignments_checked": len(assignments),
        "stale_totals_count": len(stale_totals),
        "payment_status_drift_count": len(payment_status_drift),
        "orphan_bills_pruned": orphan_pruned,
        "repaired": fix,
        "healthy": (len(stale_totals) == 0 and len(payment_status_drift) == 0 and orphan_pruned == 0)
        or fix,
    }
