"""Comprehensive tests for the Unified Deterministic Billing Algorithm:
- Exact Decimal ROUND_HALF_UP precision (no float / banker's rounding drift)
- Zero double-counting FIFO cash allocation across months
- Concurrency-safe atomic sequential bill numbering (zero duplicates or gaps)
- Cross-endpoint financial consistency & Integrity Audit / Reconcile
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
import pytest
from httpx import AsyncClient

from app.models.assignment import Assignment
from app.models.billing import MonthlyBill
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.enums import (
    AssignmentPlace,
    AssignmentStatus,
    PaymentMode,
    PaymentStatus,
    ShiftType,
    StaffVerificationStatus,
)
from app.models.finance import Payment
from app.models.location import Location
from app.services.billing_engine import (
    calc_pro_rata_amount,
    compute_assignment_financials_exact,
    money_round,
)


def test_decimal_precision_and_no_double_rounding():
    # Standard commercial half-up rounding: 301 * 0.5 = 150.5 -> 151 (Python round() would give 150!)
    assert money_round(Decimal("301") * Decimal("0.5")) == 151
    assert money_round(Decimal("303") * Decimal("0.5")) == 152

    # Pro-rata contract total without double rounding:
    # 10,000 total over 30 days billed for 10 days -> exact 3,333 (not round(10000/30)*10 = 3330!)
    rate, amt = calc_pro_rata_amount(
        daily_rate=None,
        total_ref=10000,
        total_days=30.0,
        period_days=10.0,
        is_full_span=False,
    )
    assert amt == 3333
    assert rate == 333


@pytest.mark.asyncio
async def test_cross_month_fifo_payment_no_double_counting(
    client: AsyncClient, auth_headers: dict
):
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(name="FIFO Branch", code="FIFO01", city="Arambagh", is_active=True)
    await loc.insert()
    cust = Customer(name="FIFO Client", code="C-FIFO", phone="9000012345", location_id=str(loc.id))
    await cust.insert()
    emp = Employee(
        name="FIFO Nurse",
        code="E-FIFO",
        phone="9100012345",
        category="nurse",
        daily_rate=200,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=str(loc.id),
    )
    await emp.insert()

    # Day shift Nov 20 -> Dec 01 (12 calendar days inclusive: Nov has 11 days = 3,300; Dec 01 = 1 day = 300)
    res = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp.id),
            "location_id": str(loc.id),
            "shift": "day",
            "start_date": "2026-11-20",
            "end_date": "2026-12-01",
            "start_time": "08:00",
            "end_time": "20:00",
            "customer_daily_rate": 300,
            "employee_daily_rate": 200,
            "status": "completed",
        },
        headers=auth_headers,
    )
    assert res.status_code == 201, res.text
    asg_data = res.json()["data"]
    assert asg_data["days_worked"] == 12.0
    assert asg_data["customer_rate"] == 3600

    # Record FULL ₹3,600 payment tagged on the assignment (without monthly_bill_id)
    pay = await client.post(
        "/api/v1/payments",
        json={
            "customer_id": str(cust.id),
            "assignment_id": asg_data["id"],
            "amount": 3600,
            "date": "2026-12-02",
            "mode": "cash",
        },
        headers=auth_headers,
    )
    assert pay.status_code == 201, pay.text

    nov = (
        await client.get(
            "/api/v1/billing/monthly?month=2026-11&start_date=2026-11-01&end_date=2026-11-30",
            headers=auth_headers,
        )
    ).json()["data"]["bills"]
    dec = (
        await client.get(
            "/api/v1/billing/monthly?month=2026-12&start_date=2026-12-01&end_date=2026-12-31",
            headers=auth_headers,
        )
    ).json()["data"]["bills"]

    nov_b = next(b for b in nov if b["customer_id"] == str(cust.id))
    dec_b = next(b for b in dec if b["customer_id"] == str(cust.id))

    assert nov_b["total_days"] == 11.0
    assert nov_b["total_amount"] == 3300
    assert nov_b["paid_amount"] == 3300
    assert nov_b["outstanding_amount"] == 0

    assert dec_b["total_days"] == 1.0
    assert dec_b["total_amount"] == 300
    # FIFO ensures Nov consumes 3,300 and Dec gets ONLY remaining 300 — total across months == 3,600!
    assert dec_b["paid_amount"] == 300
    assert dec_b["outstanding_amount"] == 0
    assert nov_b["paid_amount"] + dec_b["paid_amount"] == 3600

    await client.delete(f"/api/v1/locations/{str(loc.id)}", headers=auth_headers)


@pytest.mark.asyncio
async def test_concurrent_bill_issuance_atomic_no_gaps_or_duplicates(
    client: AsyncClient, auth_headers: dict
):
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(name="Race Branch", code="RACE01", city="Tarakeswar", is_active=True)
    await loc.insert()
    loc_id = str(loc.id)

    customers = []
    for idx in range(1, 7):
        c = Customer(name=f"Concurrent Client {idx:02d}", code=f"CC-{idx}", phone=f"98111000{idx:02d}", location_id=loc_id)
        await c.insert()
        e = Employee(
            name=f"Concurrent Staff {idx:02d}",
            code=f"CE-{idx}",
            phone=f"97111000{idx:02d}",
            category="nurse",
            daily_rate=300,
            verification_status=StaffVerificationStatus.VERIFIED,
            is_active=True,
            location_id=loc_id,
        )
        await e.insert()
        a = Assignment(
            customer_id=str(c.id),
            customer_name=c.name,
            employee_id=str(e.id),
            employee_name=e.name,
            location_id=loc_id,
            place_type=AssignmentPlace.HOME,
            shift=ShiftType.DAY,
            start_time="08:00",
            end_time="20:00",
            start_date=dt.date(2026, 12, 1),
            end_date=dt.date(2026, 12, 5),
            status=AssignmentStatus.COMPLETED,
            customer_daily_rate=500,
            employee_daily_rate=300,
            days_worked=5.0,
            customer_rate=2500,
            employee_payout=1500,
        )
        await a.insert()
        customers.append((c, a))

    # Fire 12 concurrent MonthlyBill issue requests (2 simultaneous per customer!)
    async def _issue_monthly(cid: str):
        return await client.post(
            "/api/v1/billing/monthly/issue",
            json={
                "month": "2026-12",
                "start_date": "2026-12-01",
                "end_date": "2026-12-31",
                "customer_id": cid,
            },
            headers=auth_headers,
        )

    tasks = []
    for c, _ in customers:
        tasks.append(_issue_monthly(str(c.id)))
        tasks.append(_issue_monthly(str(c.id)))
    responses = await asyncio.gather(*tasks)

    for r in responses:
        assert r.status_code == 200, r.text

    issued_nos = sorted({r.json()["data"]["bill_no"] for r in responses})
    # Exactly 6 distinct bill numbers, strictly contiguous [1, 2, 3, 4, 5, 6]!
    assert issued_nos == [1, 2, 3, 4, 5, 6]

    # Fire 5 simultaneous issue-bill calls on the SAME single Assignment -> must allocate exact #1 without gap!
    first_asg = customers[0][1]
    second_asg = customers[1][1]
    r_same = await asyncio.gather(
        *[
            client.post(f"/api/v1/assignments/{str(first_asg.id)}/issue-bill", headers=auth_headers)
            for _ in range(5)
        ]
    )
    assert all(r.status_code == 200 for r in r_same)
    first_nos = {r.json()["data"]["bill_no"] for r in r_same}
    assert first_nos == {1}

    r_next = await client.post(
        f"/api/v1/assignments/{str(second_asg.id)}/issue-bill",
        headers=auth_headers,
    )
    assert r_next.status_code == 200
    # Must be strictly 2 (no skipped counter tick from the 5 concurrent requests on #1!)
    assert r_next.json()["data"]["bill_no"] == 2

    await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)


@pytest.mark.asyncio
async def test_billing_audit_and_reconcile_repairs_drift(
    client: AsyncClient, auth_headers: dict
):
    loc = Location(name="Audit Branch", code="AUD01", city="Arambagh", is_active=True)
    await loc.insert()
    cust = Customer(name="Audit Client", code="C-AUD", phone="9000088888", location_id=str(loc.id))
    await cust.insert()
    emp = Employee(
        name="Audit Nurse",
        code="E-AUD",
        phone="9100088888",
        category="nurse",
        daily_rate=300,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=str(loc.id),
    )
    await emp.insert()

    # Deliberately insert an assignment with drifted stored totals (days=5 @ 600 = 3000, corrupted to 999)
    a = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=str(loc.id),
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=dt.date(2026, 12, 1),
        end_date=dt.date(2026, 12, 5),
        status=AssignmentStatus.COMPLETED,
        customer_daily_rate=600,
        employee_daily_rate=300,
        days_worked=9.0,
        customer_rate=999,
        employee_payout=111,
    )
    await a.insert()

    audit_before = (await client.get("/api/v1/billing/audit", headers=auth_headers)).json()["data"]
    assert audit_before["stale_totals_count"] >= 1
    assert audit_before["healthy"] is False

    rec = (await client.post("/api/v1/billing/reconcile", headers=auth_headers)).json()["data"]
    assert rec["repaired"] is True
    assert rec["healthy"] is True

    repaired = await Assignment.get(a.id)
    assert repaired.days_worked == 5.0
    assert repaired.customer_rate == 3000
    assert repaired.employee_payout == 1500

    _, bill, payout, _, _ = compute_assignment_financials_exact(repaired)
    assert bill == 3000
    assert payout == 1500

    audit_after = (await client.get("/api/v1/billing/audit", headers=auth_headers)).json()["data"]
    assert audit_after["stale_totals_count"] == 0
    assert audit_after["healthy"] is True

    await client.delete(f"/api/v1/locations/{str(loc.id)}", headers=auth_headers)
