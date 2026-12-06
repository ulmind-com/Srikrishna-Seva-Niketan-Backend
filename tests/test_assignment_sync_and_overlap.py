"""E2E tests for auto-completing expired assignments & blocking duplicate/overlapping duties."""

import datetime as dt
import pytest
from httpx import AsyncClient

from app.models.assignment import Assignment
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.enums import (
    AssignmentPlace,
    AssignmentStatus,
    EmployeeStatus,
    ShiftType,
    StaffVerificationStatus,
)
from app.models.location import Location
from app.utils.ist_time import today_ist


@pytest.mark.asyncio
async def test_expired_active_assignment_auto_completes_and_releases_staff(
    client: AsyncClient, auth_headers: dict
):
    loc = Location(name="Salt Lake Branch", code="SL01", city="Kolkata", is_active=True)
    await loc.insert()
    loc_id = str(loc.id)

    cust = Customer(
        name="Samiran M",
        code="CUST-EXP-1",
        phone="9800000111",
        location_id=loc_id,
    )
    await cust.insert()

    emp = Employee(
        name="Sagnik M",
        code="EMP-EXP-1",
        phone="9700000111",
        category="nurse",
        daily_rate=350,
        verification_status=StaffVerificationStatus.VERIFIED,
        status=EmployeeStatus.ASSIGNED,
        is_active=True,
        location_id=loc_id,
    )
    await emp.insert()

    today = today_ist()
    past_start = today - dt.timedelta(days=7)
    past_end = today - dt.timedelta(days=2)

    asg = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.DAY,
        start_time="08:00",
        end_time="20:00",
        start_date=past_start,
        end_date=past_end,
        status=AssignmentStatus.ACTIVE,
        customer_daily_rate=500,
        employee_daily_rate=350,
    )
    await asg.insert()

    # Listing assignments or employees auto-completes expired assignments & frees staff
    res_asg = await client.get("/api/v1/assignments", headers=auth_headers)
    assert res_asg.status_code == 200
    items = res_asg.json()["data"]["items"]
    row = next(x for x in items if x["id"] == str(asg.id))
    assert row["status"] == "completed"

    res_emp = await client.get("/api/v1/employees", headers=auth_headers)
    assert res_emp.status_code == 200
    emp_row = next(x for x in res_emp.json()["data"]["items"] if x["id"] == str(emp.id))
    assert emp_row["status"] == "available"


@pytest.mark.asyncio
async def test_prevent_duplicate_overlapping_assignment_even_against_replaced_or_completed(
    client: AsyncClient, auth_headers: dict
):
    loc = Location(name="Salt Lake Branch 2", code="SL02", city="Kolkata", is_active=True)
    await loc.insert()
    loc_id = str(loc.id)

    cust = Customer(
        name="Samiran Ghosh",
        code="CUST-DUP-1",
        phone="9800000222",
        location_id=loc_id,
    )
    await cust.insert()

    emp = Employee(
        name="Arnab Se",
        code="EMP-DUP-1",
        phone="9700000222",
        category="nurse",
        daily_rate=300,
        verification_status=StaffVerificationStatus.VERIFIED,
        status=EmployeeStatus.AVAILABLE,
        is_active=True,
        location_id=loc_id,
    )
    await emp.insert()

    # Existing REPLACED 24h assignment: 01 Nov 07:00 AM -> 15 Nov 07:00 AM
    existing = Assignment(
        customer_id=str(cust.id),
        customer_name=cust.name,
        employee_id=str(emp.id),
        employee_name=emp.name,
        location_id=loc_id,
        place_type=AssignmentPlace.HOME,
        shift=ShiftType.FULL_24H,
        start_time="07:00",
        end_time="07:00",
        start_date=dt.date(2026, 11, 1),
        end_date=dt.date(2026, 11, 15),
        status=AssignmentStatus.REPLACED,
        customer_daily_rate=500,
        employee_daily_rate=300,
    )
    await existing.insert()

    # Attempt to create an overlapping Night/Day/Ongoing duty on 10 Nov for the SAME customer -> MUST FAIL
    dup = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp.id),
            "shift": "night",
            "start_time": "20:00",
            "end_time": "08:00",
            "start_date": "2026-11-10",
            "customer_daily_rate": 500,
            "employee_daily_rate": 300,
        },
        headers=auth_headers,
    )
    assert dup.status_code == 400
    assert "Samiran Ghosh" in dup.text
    assert "Arnab Se" in dup.text

    # Exact handover start at 15 Nov 07:00 AM (after 15 Nov 07:00 AM end) -> ALLOWED
    ok_handover = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp.id),
            "shift": "full_24h",
            "start_time": "07:00",
            "end_time": "07:00",
            "start_date": "2026-11-15",
            "end_date": "2026-11-20",
            "customer_daily_rate": 500,
            "employee_daily_rate": 300,
        },
        headers=auth_headers,
    )
    assert ok_handover.status_code == 201, ok_handover.text

    # Backdated start date 05 Oct 2026 (before 01 Nov 2026) even with End Schedule OFF (Ongoing) -> ALLOWED
    ok_backdated = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust.id),
            "employee_id": str(emp.id),
            "shift": "night",
            "start_time": "19:00",
            "end_time": "07:00",
            "start_date": "2026-10-05",
            "customer_daily_rate": 500,
            "employee_daily_rate": 300,
        },
        headers=auth_headers,
    )
    assert ok_backdated.status_code == 201, ok_backdated.text


@pytest.mark.asyncio
async def test_cross_branch_assignment_preserves_independent_branches(
    client: AsyncClient, auth_headers: dict
):
    from app.core.security import create_access_token, hash_password
    from app.models.rbac import Role
    from app.models.user import User

    loc_arambagh = Location(name="Arambagh", code="AR01", city="Arambagh", is_active=True)
    loc_tarakeswar = Location(name="Tarakeswar", code="TK01", city="Tarakeswar", is_active=True)
    await loc_arambagh.insert()
    await loc_tarakeswar.insert()
    ar_id = str(loc_arambagh.id)
    tk_id = str(loc_tarakeswar.id)

    cust_tk = Customer(
        name="Tarakeswar Patient",
        code="CUST-TK-1",
        phone="9811111001",
        location_id=tk_id,
    )
    cust_ar = Customer(
        name="Arambagh Patient",
        code="CUST-AR-1",
        phone="9811111002",
        location_id=ar_id,
    )
    await cust_tk.insert()
    await cust_ar.insert()

    emp_ar = Employee(
        name="Abhiram Staff",
        code="EMP-AR-DEC",
        phone="9711111001",
        category="nurse",
        daily_rate=400,
        verification_status=StaffVerificationStatus.VERIFIED,
        status=EmployeeStatus.AVAILABLE,
        is_active=True,
        location_id=ar_id,
        join_date=dt.date(2026, 12, 5),
    )
    emp_tk = Employee(
        name="Nov Staff",
        code="EMP-TK-NOV",
        phone="9711111002",
        category="nurse",
        daily_rate=400,
        verification_status=StaffVerificationStatus.VERIFIED,
        status=EmployeeStatus.AVAILABLE,
        is_active=True,
        location_id=tk_id,
        join_date=dt.date(2026, 11, 10),
    )
    await emp_ar.insert()
    await emp_tk.insert()

    # 1. Super-admin assigns Arambagh staff to Tarakeswar customer -> succeeds,
    # assignment takes customer's branch (Tarakeswar), and NEITHER customer NOR staff branch is mutated.
    res1 = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust_tk.id),
            "employee_id": str(emp_ar.id),
            "shift": "day",
            "start_time": "08:00",
            "end_time": "20:00",
            "start_date": "2026-12-10",
            "end_date": "2026-12-12",
            "customer_daily_rate": 700,
            "employee_daily_rate": 400,
        },
        headers=auth_headers,
    )
    assert res1.status_code == 201, res1.text
    asg1 = res1.json()["data"]
    assert asg1["location_id"] == tk_id

    refreshed_cust_tk = await Customer.get(cust_tk.id)
    refreshed_emp_ar = await Employee.get(emp_ar.id)
    assert refreshed_cust_tk.location_id == tk_id
    assert refreshed_emp_ar.location_id == ar_id

    # 2. Check deployment overview: Arambagh staff currently assigned in Tarakeswar
    # must NOT appear as free/available in Arambagh.
    dep_res = await client.get("/api/v1/assignments/deployment", headers=auth_headers)
    assert dep_res.status_code == 200, dep_res.text
    dep_branches = {b["location_id"]: b for b in dep_res.json()["data"]["branches"]}
    ar_free_ids = {s["id"] for s in dep_branches[ar_id]["available_staff"]}
    assert str(emp_ar.id) not in ar_free_ids

    # 3. Scoped Tarakeswar branch manager can see cross-branch staff with all_branches=true
    # and assign an Arambagh staff member to a Tarakeswar customer.
    mgr_role = await Role.find_one({"slug": "manager"})
    if mgr_role is None:
        mgr_role = Role(
            name="Manager",
            slug="manager",
            permissions=["employees:view", "customers:view", "assignments:view", "assignments:create", "assignments:update"],
        )
        await mgr_role.insert()
    mgr = User(
        name="TK Manager",
        email="tk.manager.cross@example.com",
        hashed_password=hash_password("ManagerPass123"),
        role="manager",
        location_ids=[tk_id],
        is_active=True,
    )
    await mgr.insert()
    tok, _, _ = create_access_token(str(mgr.id), {"email": mgr.email})
    mgr_headers = {"Authorization": f"Bearer {tok}"}

    scoped_emp_res = await client.get("/api/v1/employees", headers=mgr_headers)
    assert scoped_emp_res.status_code == 200
    scoped_ids = {e["id"] for e in scoped_emp_res.json()["data"]["items"]}
    assert str(emp_ar.id) not in scoped_ids

    all_emp_res = await client.get("/api/v1/employees?all_branches=true", headers=mgr_headers)
    assert all_emp_res.status_code == 200
    all_ids = {e["id"] for e in all_emp_res.json()["data"]["items"]}
    assert str(emp_ar.id) in all_ids
    assert str(emp_tk.id) in all_ids

    res2 = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust_tk.id),
            "employee_id": str(emp_ar.id),
            "shift": "night",
            "start_time": "20:00",
            "end_time": "08:00",
            "start_date": "2026-12-15",
            "end_date": "2026-12-16",
            "customer_daily_rate": 700,
            "employee_daily_rate": 400,
        },
        headers=mgr_headers,
    )
    assert res2.status_code == 201, res2.text
    assert res2.json()["data"]["location_id"] == tk_id

    # Same manager still cannot create an assignment for an out-of-scope Arambagh customer
    res_forbidden = await client.post(
        "/api/v1/assignments",
        json={
            "customer_id": str(cust_ar.id),
            "employee_id": str(emp_ar.id),
            "shift": "day",
            "start_time": "08:00",
            "end_time": "20:00",
            "start_date": "2026-12-18",
            "end_date": "2026-12-19",
        },
        headers=mgr_headers,
    )
    assert res_forbidden.status_code == 404

    await mgr.delete()
