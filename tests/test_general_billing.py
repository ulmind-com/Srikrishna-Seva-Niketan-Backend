"""Tests for General Bill: ongoing duties, multi-staff/replacement consolidation, and DB-driven sequential bill numbering & reset."""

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
    ShiftType,
    StaffVerificationStatus,
)
from app.models.location import Location


@pytest.mark.asyncio
async def test_general_bill_ongoing_and_consolidated_and_dynamic_bill_no(
    client: AsyncClient, auth_headers: dict
):
    # Ensure clean billing & counter state before testing sequential numbering
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(
        name="Tarakeswar Branch",
        code="TK-BILL",
        city="Tarakeswar",
        pincode="712410",
        phone="9000011111",
        is_active=True,
    )
    await loc.insert()
    loc_id = str(loc.id)

    cust = Customer(
        name="Tamal Roy",
        code="CUST-BILL-1",
        phone="9800011111",
        address="Uttarpara",
        location_id=loc_id,
    )
    await cust.insert()

    emps = []
    for idx, nm in enumerate(("Staff One", "Staff Two", "Staff Three"), start=1):
        e = Employee(
            name=nm,
            code=f"EMP-BL-{idx}",
            phone=f"970001111{idx}",
            category="nurse",
            daily_rate=400,
            verification_status=StaffVerificationStatus.VERIFIED,
            is_active=True,
            location_id=loc_id,
        )
        await e.insert()
        emps.append(e)

    # 3 assignments for the SAME customer in Dec 2026 (including an ONGOING assignment with end_date=None):
    # - Staff One: 01 Dec -> 10 Dec (replaced)
    # - Staff Two: 10 Dec -> 20 Dec (replaced)
    # - Staff Three: 20 Dec -> Ongoing (end_date=None, active)
    a1 = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emps[0].id),
        employee_name=emps[0].name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=dt.date(2026, 12, 1),
        end_date=dt.date(2026, 12, 10),
        status=AssignmentStatus.REPLACED,
        replaced_by_employee_id=str(emps[1].id),
        replaced_by_employee_name=emps[1].name,
        customer_daily_rate=500,
        employee_daily_rate=400,
    )
    a2 = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emps[1].id),
        employee_name=emps[1].name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=dt.date(2026, 12, 10),
        end_date=dt.date(2026, 12, 20),
        status=AssignmentStatus.REPLACED,
        is_replacement=True,
        replacement_for_employee_id=str(emps[0].id),
        replacement_for_employee_name=emps[0].name,
        replaced_by_employee_id=str(emps[2].id),
        replaced_by_employee_name=emps[2].name,
        customer_daily_rate=500,
        employee_daily_rate=400,
    )
    a3 = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emps[2].id),
        employee_name=emps[2].name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=dt.date(2026, 12, 20),
        end_date=None,  # ONGOING!
        status=AssignmentStatus.ACTIVE,
        is_replacement=True,
        replacement_for_employee_id=str(emps[1].id),
        replacement_for_employee_name=emps[1].name,
        customer_daily_rate=600,
        employee_daily_rate=400,
    )
    await a1.insert()
    await a2.insert()
    await a3.insert()

    # 1. Query General Bill for Dec 2026 (01/12/2026 to 31/12/2026):
    # Must return ONE consolidated bill with ALL 3 staff including ongoing Staff Three!
    res = await client.get(
        "/api/v1/billing/monthly?month=2026-12&start_date=2026-12-01&end_date=2026-12-31",
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    bills = res.json()["data"]["bills"]
    cust_bills = [b for b in bills if b["customer_id"] == str(cust.id)]
    assert len(cust_bills) == 1
    b = cust_bills[0]
    assert len(b["line_items"]) == 3
    assert b["line_items"][0]["assignment_start_date"] == "2026-12-01"
    assert b["line_items"][0]["assignment_end_date"] == "2026-12-10"
    assert b["line_items"][0]["assignment_end_time"] == "20:00"
    assert b["line_items"][2]["employee_name"] == "Staff Three"
    assert b["line_items"][2]["is_ongoing"] is True
    assert b["line_items"][2]["from"] == "2026-12-20"
    assert b["line_items"][2]["to"] == "2026-12-31"
    assert b["branch_city"] == "Tarakeswar"
    assert b["branch_phone"] == "9000011111"

    # 2. Issue bill number -> MUST start at 001 (1) dynamically from backend
    issue1 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={
            "month": "2026-12",
            "start_date": "2026-12-01",
            "end_date": "2026-12-31",
            "customer_id": str(cust.id),
        },
        headers=auth_headers,
    )
    assert issue1.status_code == 200, issue1.text
    assert issue1.json()["data"]["bill_no"] == 1
    assert issue1.json()["data"]["bill_no_formatted"] == "001"

    # 3. Same ongoing duty queried for NEXT month (Jan 2027: 01/01/2027 to 31/01/2027):
    # Staff Three is still ongoing -> must appear for 31 days in Jan 2027, and start cleanly at #001 for Jan 2027!
    jan_res = await client.get(
        "/api/v1/billing/monthly?month=2027-01&start_date=2027-01-01&end_date=2027-01-31",
        headers=auth_headers,
    )
    assert jan_res.status_code == 200, jan_res.text
    jan_bills = [b for b in jan_res.json()["data"]["bills"] if b["customer_id"] == str(cust.id)]
    assert len(jan_bills) == 1
    assert jan_bills[0]["total_days"] == 31.0
    assert jan_bills[0]["bill_no"] is None

    issue2 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={
            "month": "2027-01",
            "start_date": "2027-01-01",
            "end_date": "2027-01-31",
            "customer_id": str(cust.id),
        },
        headers=auth_headers,
    )
    assert issue2.status_code == 200, issue2.text
    assert issue2.json()["data"]["bill_no"] == 1
    assert issue2.json()["data"]["bill_no_formatted"] == "001"

    # 4. Delete the branch (cascade delete) -> must wipe all bills and reset counter so a new branch starts at 001 again!
    del_res = await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
    assert del_res.status_code == 200, del_res.text
    assert await MonthlyBill.find({"customer_id": str(cust.id)}).count() == 0

    # Recreate fresh branch + customer + ongoing assignment and issue bill -> MUST be 001 again!
    loc2 = Location(name="Fresh Branch", code="FB01", city="Arambagh", is_active=True)
    await loc2.insert()
    cust2 = Customer(name="Fresh Client", code="CUST-FB-1", phone="9800099999", location_id=str(loc2.id))
    await cust2.insert()
    emp2 = Employee(
        name="Fresh Nurse",
        code="EMP-FB-1",
        phone="9700099999",
        category="nurse",
        daily_rate=400,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=str(loc2.id),
    )
    await emp2.insert()
    a_fresh = Assignment(
        customer_id=str(cust2.id),
        customer_name=cust2.name,
        employee_id=str(emp2.id),
        employee_name=emp2.name,
        location_id=str(loc2.id),
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.FULL_24H,
        start_time="08:00",
        start_date=dt.date(2026, 12, 1),
        end_date=None,
        status=AssignmentStatus.ACTIVE,
        customer_daily_rate=700,
        employee_daily_rate=400,
    )
    await a_fresh.insert()

    issue_after_reset = await client.post(
        "/api/v1/billing/monthly/issue",
        json={
            "month": "2026-12",
            "start_date": "2026-12-01",
            "end_date": "2026-12-31",
            "customer_id": str(cust2.id),
        },
        headers=auth_headers,
    )
    assert issue_after_reset.status_code == 200, issue_after_reset.text
    assert issue_after_reset.json()["data"]["bill_no"] == 1
    assert issue_after_reset.json()["data"]["bill_no_formatted"] == "001"

    await client.delete(f"/api/v1/locations/{str(loc2.id)}", headers=auth_headers)


@pytest.mark.asyncio
async def test_orphan_and_gapped_monthly_bills_compact_to_001(
    client: AsyncClient, auth_headers: dict
):
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(name="Arambagh HO", code="AR-COMP", city="Arambagh", is_active=True)
    await loc.insert()
    cust = Customer(name="Aviram Pal", code="CUST-COMP", phone="8918000000", address="Daulatpur, Word no 15", location_id=str(loc.id))
    await cust.insert()
    emp = Employee(
        name="Kamala Malik",
        code="EMP-COMP",
        phone="8900011122",
        category="aaya",
        daily_rate=300,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=str(loc.id),
    )
    await emp.insert()
    asg = Assignment(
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
        end_date=None,
        status=AssignmentStatus.ACTIVE,
        customer_daily_rate=300,
        employee_daily_rate=200,
    )
    await asg.insert()

    # Simulate legacy state: 3 orphan bills (#1..#3 for deleted customer) and live customer stuck on #4
    await MonthlyBill(key="deleted-cust-1:2026-11", customer_id="deleted-cust-1", month="2026-11", bill_no=1).insert()
    await MonthlyBill(key="deleted-cust-2:2026-11", customer_id="deleted-cust-2", month="2026-11", bill_no=2).insert()
    await MonthlyBill(key="deleted-cust-3:2026-11", customer_id="deleted-cust-3", month="2026-11", bill_no=3).insert()
    await MonthlyBill(
        key=f"{cust.id}:2026-12",
        customer_id=str(cust.id),
        employee_id=str(emp.id),
        location_id=str(loc.id),
        month="2026-12",
        bill_no=4,
    ).insert()

    res = await client.get(
        "/api/v1/billing/monthly?month=2026-12&start_date=2026-12-01&end_date=2026-12-31",
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    bills = [b for b in res.json()["data"]["bills"] if b["customer_id"] == str(cust.id)]
    assert len(bills) == 1
    assert bills[0]["bill_no"] == 1
    assert bills[0]["bill_no_formatted"] == "001"
    assert bills[0]["customer_address"] == "Daulatpur, Word no 15"

    await client.delete(f"/api/v1/locations/{str(loc.id)}", headers=auth_headers)


@pytest.mark.asyncio
async def test_per_period_contiguous_sequence_no_cross_period_leaks_and_stale_reset(
    client: AsyncClient, auth_headers: dict
):
    """Exact reproduction & regression guard for 002 / 004 skipping bug."""
    await MonthlyBill.find({}).delete()
    db = MonthlyBill.get_motor_collection().database
    await db["counters"].delete_many({})

    loc = Location(name="Arambagh Seq", code="AR-SEQ", city="Arambagh", is_active=True)
    await loc.insert()
    loc_id = str(loc.id)

    c1 = Customer(name="Aviram Pal", code="C-SEQ-1", phone="9000100001", location_id=loc_id)
    c2 = Customer(name="Tamal Roy", code="C-SEQ-2", phone="9000100002", location_id=loc_id)
    c3 = Customer(name="Third Client", code="C-SEQ-3", phone="9000100003", location_id=loc_id)
    await c1.insert()
    await c2.insert()
    await c3.insert()

    e1 = Employee(
        name="Nurse Seq",
        code="E-SEQ-1",
        phone="9100100001",
        category="nurse",
        daily_rate=300,
        verification_status=StaffVerificationStatus.VERIFIED,
        is_active=True,
        location_id=loc_id,
    )
    await e1.insert()

    for cust_obj, s_date in (
        (c1, dt.date(2026, 11, 20)),
        (c2, dt.date(2026, 12, 1)),
        (c3, dt.date(2026, 12, 5)),
    ):
        await Assignment(
            customer_id=str(cust_obj.id),
            customer_name=cust_obj.name,
            employee_id=str(e1.id),
            employee_name=e1.name,
            location_id=loc_id,
            place_type=AssignmentPlace.HOME,
            shift=ShiftType.FULL_24H,
            start_time="08:00",
            start_date=s_date,
            end_date=None,
            status=AssignmentStatus.ACTIVE,
            customer_daily_rate=400,
            employee_daily_rate=300,
        ).insert()

    # 1. Issuing/viewing Nov 2026 or custom range 1/11-31/12 must NOT affect Dec 2026!
    nov_c1 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-11", "start_date": "2026-11-01", "end_date": "2026-11-30", "customer_id": str(c1.id)},
        headers=auth_headers,
    )
    assert nov_c1.json()["data"]["bill_no_formatted"] == "001"

    custom_c1 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-11", "start_date": "2026-11-01", "end_date": "2026-12-31", "customer_id": str(c1.id)},
        headers=auth_headers,
    )
    assert custom_c1.json()["data"]["bill_no_formatted"] == "001"

    # Now in Dec 2026: 1st client -> 001, 2nd client -> 002, 3rd client -> 003!
    dec_c1 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-12", "start_date": "2026-12-01", "end_date": "2026-12-31", "customer_id": str(c1.id)},
        headers=auth_headers,
    )
    assert dec_c1.json()["data"]["bill_no_formatted"] == "001"

    dec_c2 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-12", "start_date": "2026-12-01", "end_date": "2026-12-31", "customer_id": str(c2.id)},
        headers=auth_headers,
    )
    assert dec_c2.json()["data"]["bill_no_formatted"] == "002"

    # Simulate deleting #001 (customer 1) -> next client reclaims gap #001, not #003!
    del_c1 = await client.delete(f"/api/v1/customers/{str(c1.id)}", headers=auth_headers)
    assert del_c1.status_code == 200
    dec_c3 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-12", "start_date": "2026-12-01", "end_date": "2026-12-31", "customer_id": str(c3.id)},
        headers=auth_headers,
    )
    assert dec_c3.json()["data"]["bill_no_formatted"] == "001"

    # Wipe Dec 2026 bills AND leave a bogus high stale counter -> issuing must still start at 001 -> 002!
    await MonthlyBill.find({"month": "2026-12"}).delete()
    await db["counters"].update_one(
        {"_id": "monthly_bill_period:2026-12"},
        {"$set": {"seq": 99}},
        upsert=True,
    )
    fresh_c2 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-12", "start_date": "2026-12-01", "end_date": "2026-12-31", "customer_id": str(c2.id)},
        headers=auth_headers,
    )
    assert fresh_c2.json()["data"]["bill_no_formatted"] == "001"
    fresh_c3 = await client.post(
        "/api/v1/billing/monthly/issue",
        json={"month": "2026-12", "start_date": "2026-12-01", "end_date": "2026-12-31", "customer_id": str(c3.id)},
        headers=auth_headers,
    )
    assert fresh_c3.json()["data"]["bill_no_formatted"] == "002"

    await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
