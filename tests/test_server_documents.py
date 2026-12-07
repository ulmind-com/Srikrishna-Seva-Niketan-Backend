"""Tests verifying all bills, receipts, vouchers, payslips, and reports PDF/Excel are generated on the Backend."""

import datetime as dt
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
from app.models.finance import Payment, StaffPayment
from app.models.location import Location


@pytest.mark.asyncio
async def test_all_pdf_and_excel_endpoints_generated_server_side(
    client: AsyncClient, auth_headers: dict
):
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(
        name="Arambagh HQ",
        code="AR-DOC",
        city="Arambagh",
        pincode="712601",
        phone="9239701265",
        is_active=True,
    )
    await loc.insert()
    loc_id = str(loc.id)

    cust = Customer(
        name="Aviram Pal",
        code="CUST-DOC-1",
        phone="8918000000",
        address="Daulatpur, Word no 15",
        location_id=loc_id,
    )
    await cust.insert()

    emp = Employee(
        name="Sundari Sathi",
        code="EMP-DOC-1",
        phone="9800012345",
        category="nurse",
        daily_rate=450,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=loc_id,
    )
    await emp.insert()

    asg_ongoing = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.FULL_24H,
        start_time="07:00",
        start_date=dt.date(2026, 12, 2),
        end_date=None,
        status=AssignmentStatus.ACTIVE,
        customer_daily_rate=450,
        employee_daily_rate=300,
    )
    asg_closed = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=dt.date(2026, 11, 20),
        end_date=dt.date(2026, 11, 25),
        status=AssignmentStatus.COMPLETED,
        customer_daily_rate=300,
        employee_daily_rate=200,
    )
    await asg_ongoing.insert()
    await asg_closed.insert()

    pay = Payment(
        receipt_no="RCP-001",
        customer_id=str(cust.id),
        customer_name=cust.name,
        assignment_id=str(asg_closed.id),
        location_id=loc_id,
        amount=1000,
        mode=PaymentMode.CASH,
        status=PaymentStatus.PAID,
        date=dt.date(2026, 12, 5),
    )
    await pay.insert()

    sp = StaffPayment(
        voucher_no="PAY-001",
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=loc_id,
        amount=1500,
        mode=PaymentMode.UPI,
        date=dt.date(2026, 12, 6),
        month="2026-12",
    )
    await sp.insert()

    pdf_urls = [
        f"/api/v1/billing/monthly/pdf?month=2026-12&start_date=2026-12-01&end_date=2026-12-31&customer_id={cust.id}&inline=1",
        f"/api/v1/assignments/{asg_closed.id}/bill-pdf?inline=1",
        f"/api/v1/payroll/payslip/pdf?employee_id={emp.id}&month=2026-12",
        f"/api/v1/payroll/attendance/statement/pdf?employee_id={emp.id}&month=2026-12",
        f"/api/v1/payments/{pay.id}/receipt-pdf",
        f"/api/v1/payments/staff/{sp.id}/voucher-pdf",
        f"/api/v1/payments/staff-statement/pdf?employee_id={emp.id}&month=2026-12",
        f"/api/v1/reports/summary-pdf?start=2026-11-01&end=2026-12-31&period_label=Nov-Dec",
        f"/api/v1/reports/duties/pdf?start=2026-11-01&end=2026-12-31",
        "/api/v1/reports/customer-payments/pdf?start=2026-11-01&end=2026-12-31",
        "/api/v1/reports/distribution/pdf",
        "/api/v1/assignments/deployment/pdf",
    ]
    for url in pdf_urls:
        r = await client.get(url, headers=auth_headers)
        assert r.status_code == 200, f"{url} -> {r.status_code}: {r.text}"
        assert r.headers["content-type"].startswith("application/pdf")
        assert r.content.startswith(b"%PDF-"), f"{url} did not return valid PDF bytes"

    xlsx_urls = [
        "/api/v1/billing/monthly/excel?month=2026-12&start_date=2026-12-01&end_date=2026-12-31",
        "/api/v1/reports/duties/excel?start=2026-11-01&end=2026-12-31",
        "/api/v1/reports/customer-payments/excel?start=2026-11-01&end=2026-12-31",
    ]
    for url in xlsx_urls:
        r = await client.get(url, headers=auth_headers)
        assert r.status_code == 200, f"{url} -> {r.status_code}: {r.text}"
        assert "spreadsheetml" in r.headers["content-type"]
        assert r.content.startswith(b"PK"), f"{url} did not return valid XLSX zip bytes"

    for csv_url in (
        "/api/v1/reports/duties/csv?start=2026-11-01&end=2026-12-31",
        "/api/v1/dashboard/activity-logs/export",
    ):
        rc = await client.get(csv_url, headers=auth_headers)
        assert rc.status_code == 200, f"{csv_url} -> {rc.status_code}: {rc.text}"
        assert "text/csv" in rc.headers["content-type"]

    await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
