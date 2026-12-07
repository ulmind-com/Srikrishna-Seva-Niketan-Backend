"""End-to-end tests for Operating & Assignment Expenses synced across Expenses, Payments History, and Reports (with Voucher & Statement PDFs)."""

from __future__ import annotations

import datetime as dt
import pytest
from httpx import AsyncClient

from app.models.customer import Customer
from app.models.employee import Employee
from app.models.enums import EmployeeStatus, StaffVerificationStatus
from app.models.finance import Expense
from app.models.location import Location


@pytest.mark.asyncio
async def test_expenses_voucher_datewise_reports_and_payments_sync(
    client: AsyncClient, auth_headers: dict
):
    await Expense.find({}).delete()
    db = Expense.get_motor_collection().database
    await db["counters"].delete_many({"_id": "expense_voucher_seq"})

    loc = Location(name="Expense Test Branch", code="EXP-BR", city="Arambagh", pincode="712601", phone="9000012345", is_active=True)
    await loc.insert()
    loc_id = str(loc.id)

    cust = Customer(name="Expense Client", code="C-EXP", phone="9800055555", location_id=loc_id)
    await cust.insert()

    emp = Employee(
        name="Travel Nurse",
        code="EMP-EXP",
        phone="9700055555",
        category="nurse",
        daily_rate=500,
        status=EmployeeStatus.AVAILABLE,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=loc_id,
    )
    await emp.insert()

    # 1. Create a 10-day closed assignment with Customer=1000/d (10,000), Staff=500/d (5,000), Duty Exp=50/d (500)
    asg = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp.id),
            "location_id": loc_id,
            "shift": "day",
            "start_date": "2026-12-01",
            "end_date": "2026-12-10",
            "start_time": "08:00",
            "end_time": "20:00",
            "customer_daily_rate": 1000,
            "employee_daily_rate": 500,
            "daily_other_expense": 50,
            "status": "completed",
        },
        headers=auth_headers,
    )
    assert asg.status_code == 201, asg.text

    # 2. Record two standalone expenses: Office Rent (Rs 1,000) & Staff Bus Fare (Rs 500)
    e1 = await client.post(
        "/api/v1/expenses",
        json={
            "category": "Office Rent",
            "amount": 1000,
            "date": "2026-12-02",
            "mode": "bank_transfer",
            "transaction_id": "NEFT-900",
            "location_id": loc_id,
            "note": "December branch office rent",
        },
        headers=auth_headers,
    )
    assert e1.status_code == 201, e1.text
    e1_data = e1.json()["data"]
    assert e1_data["voucher_no"] == "EXP-001"
    assert e1_data["mode"] == "bank_transfer"

    e2 = await client.post(
        "/api/v1/expenses",
        json={
            "category": "Bus Fare / Travel",
            "amount": 500,
            "date": "2026-12-05",
            "mode": "upi",
            "employee_id": str(emp.id),
            "location_id": loc_id,
            "note": "Bus fare for patient shift",
        },
        headers=auth_headers,
    )
    assert e2.status_code == 201, e2.text
    e2_data = e2.json()["data"]
    assert e2_data["voucher_no"] == "EXP-002"
    assert e2_data["employee_name"] == "Travel Nurse"

    # 3. Voucher PDF & Date-wise Statement PDF render cleanly on backend
    v_pdf = await client.get(f"/api/v1/expenses/{e2_data['id']}/voucher-pdf", headers=auth_headers)
    assert v_pdf.status_code == 200
    assert v_pdf.content.startswith(b"%PDF-")

    s_pdf = await client.get(
        f"/api/v1/expenses/ledger/pdf?start_date=2026-12-01&end_date=2026-12-10&location_id={loc_id}",
        headers=auth_headers,
    )
    assert s_pdf.status_code == 200
    assert s_pdf.content.startswith(b"%PDF-")

    # 4. Date-wise Expenses Summary combines Operating (1,500) + Assignment Duty Exp (500) = 2,000
    exp_sum = (
        await client.get(
            f"/api/v1/expenses/summary?start_date=2026-12-01&end_date=2026-12-10&location_id={loc_id}",
            headers=auth_headers,
        )
    ).json()["data"]
    assert exp_sum["summary"]["operating_total"] == 1500
    assert exp_sum["summary"]["duty_expense_total"] == 500
    assert exp_sum["summary"]["combined_total"] == 2000
    assert len(exp_sum["daily_breakdown"]) == 3  # Dec 01 (duty exp), Dec 02 (rent), Dec 05 (bus fare)

    # 5. BOTH Reports (Duty & Payment Details AND Profit & Loss) agree to the rupee!
    duties = (
        await client.get(
            f"/api/v1/reports/duties?start=2026-12-01&end=2026-12-10&location_id={loc_id}",
            headers=auth_headers,
        )
    ).json()["data"]
    assert duties["summary"]["total_billed"] == 10000
    assert duties["summary"]["total_staff_payout"] == 5000
    assert duties["summary"]["duty_expenses"] == 500
    assert duties["summary"]["operating_expenses"] == 1500
    assert duties["summary"]["total_expenses"] == 2000
    assert duties["summary"]["total_profit"] == 3000  # 10000 - 5000 - 2000

    pnl = (
        await client.get(
            f"/api/v1/reports/profit-loss?start=2026-12-01&end=2026-12-10&location_id={loc_id}",
            headers=auth_headers,
        )
    ).json()["data"]
    assert pnl["revenue"] == 10000
    assert pnl["staff_payout"] == 5000
    assert pnl["assignment_expense"] == 500
    assert pnl["general_expense"] == 1500
    assert pnl["expense"] == 7000
    assert pnl["profit"] == 3000

    # Duty PDF & Excel include operating expenses cleanly
    duty_pdf = await client.get(
        f"/api/v1/reports/duties/pdf?start=2026-12-01&end=2026-12-10&location_id={loc_id}",
        headers=auth_headers,
    )
    assert duty_pdf.status_code == 200 and duty_pdf.content.startswith(b"%PDF-")

    duty_xlsx = await client.get(
        f"/api/v1/reports/duties/excel?start=2026-12-01&end=2026-12-10&location_id={loc_id}",
        headers=auth_headers,
    )
    assert duty_xlsx.status_code == 200 and duty_xlsx.content[:2] == b"PK"

    # 6. Payment History shows EXP-001 & EXP-002 and respects mode filtering
    hist = (
        await client.get(
            f"/api/v1/payments/history?start=2026-12-01&end=2026-12-10&location_id={loc_id}&direction=expense",
            headers=auth_headers,
        )
    ).json()["data"]
    assert hist["summary"]["total_expenses"] == 1500
    refs = {it["ref_no"] for it in hist["items"]}
    assert refs == {"EXP-001", "EXP-002"}

    upi_hist = (
        await client.get(
            f"/api/v1/payments/history?start=2026-12-01&end=2026-12-10&location_id={loc_id}&direction=expense&mode=upi",
            headers=auth_headers,
        )
    ).json()["data"]
    assert len(upi_hist["items"]) == 1
    assert upi_hist["items"][0]["ref_no"] == "EXP-002"

    # 7. Unified expenses summary includes operating vouchers AND assignment duty rows (plus ongoing elapsed duty expenses)
    all_sources = {it["source"] for it in exp_sum["items"]}
    assert "operating" in all_sources
    assert "assignment" in all_sources

    # Create a 2nd employee + ongoing duty starting 2 days ago with ₹50/day expense -> must show in unified expenses!
    emp2 = Employee(
        name="Ongoing Exp Nurse",
        code="EMP-EXP-2",
        phone="9700066666",
        category="nurse",
        daily_rate=300,
        status=EmployeeStatus.AVAILABLE,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=loc_id,
    )
    await emp2.insert()
    from app.utils.ist_time import today_ist

    today = today_ist()
    two_days_ago = today - dt.timedelta(days=2)
    ongoing_asg = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp2.id),
            "location_id": loc_id,
            "shift": "full_24h",
            "start_date": two_days_ago.isoformat(),
            "start_time": "08:00",
            "customer_daily_rate": 500,
            "employee_daily_rate": 300,
            "daily_other_expense": 50,
        },
        headers=auth_headers,
    )
    assert ongoing_asg.status_code == 201, ongoing_asg.text

    wide_end = max(today + dt.timedelta(days=20), dt.date(2026, 12, 31))
    wide_start = min(two_days_ago - dt.timedelta(days=5), dt.date(2026, 11, 1))
    wide_sum = (
        await client.get(
            f"/api/v1/expenses/summary?start_date={wide_start.isoformat()}&end_date={wide_end.isoformat()}&location_id={loc_id}",
            headers=auth_headers,
        )
    ).json()["data"]
    assert wide_sum["summary"]["ongoing_duty_expense_total"] >= 100
    assert any(it.get("source") == "assignment_ongoing" for it in wide_sum["items"])

    await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
