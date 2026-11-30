"""Tests for branch / location management (create, update, delete, seeding resilience)."""

import pytest
from httpx import AsyncClient

from app.models.location import Location
from app.models.employee import Employee
from app.models.customer import Customer
from app.database.seed import seed_locations


@pytest.mark.asyncio
async def test_location_crud_and_seed_resilience(
    client: AsyncClient,
    auth_headers: dict,
):
    # 1. Create a new branch
    create_payload = {
        "name": "Burdwan Branch",
        "city": "Burdwan",
        "address": "Grand Trunk Rd, Burdwan",
        "phone": "+91 9876543210",
        "order": 10,
        "is_active": True,
    }
    res = await client.post("/api/v1/locations", json=create_payload, headers=auth_headers)
    assert res.status_code == 201, res.text
    created = res.json()["data"]
    loc_id = created["id"]
    assert created["name"] == "Burdwan Branch"
    assert created["code"].startswith("SSN-")

    # 2. Get the branch
    res = await client.get(f"/api/v1/locations/{loc_id}", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["data"]["name"] == "Burdwan Branch"

    # 3. Update the branch
    res = await client.put(
        f"/api/v1/locations/{loc_id}",
        json={"name": "Burdwan Main Branch", "pincode": "713101"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    assert res.json()["data"]["name"] == "Burdwan Main Branch"
    assert res.json()["data"]["pincode"] == "713101"

    # 4. Attach an employee and customer to this branch to test cascade on delete
    emp = await Employee(
        code="EMP-BURDWAN-1",
        name="Test Burdwan Staff",
        category="nurse",
        location_id=loc_id,
        phone="9999988888",
    ).insert()

    cust = await Customer(
        code="CUST-BURDWAN-1",
        name="Test Burdwan Customer",
        location_id=loc_id,
        phone="8888877777",
    ).insert()

    # 5. Delete the branch
    res = await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["success"] is True

    # 6. Verify branch is gone from GET
    res = await client.get(f"/api/v1/locations/{loc_id}", headers=auth_headers)
    assert res.status_code == 404

    # 7. Verify seed_locations() does NOT resurrect deleted branches
    await seed_locations()
    deleted_check = await Location.get(loc_id)
    assert deleted_check is None

    # 8. Clean up test emp and cust
    await emp.delete()
    await cust.delete()


@pytest.mark.asyncio
async def test_assign_branch_manager_creates_user_sends_email_and_allows_login(
    client: AsyncClient,
    auth_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.models.user import User
    from app.services.email_service import email_service

    # 1. Create a branch
    loc_res = await client.post(
        "/api/v1/locations",
        json={"name": "Siliguri Branch", "city": "Siliguri", "is_active": True},
        headers=auth_headers,
    )
    assert loc_res.status_code == 201, loc_res.text
    loc = loc_res.json()["data"]
    loc_id = loc["id"]

    sent_calls = []

    async def fake_send_credentials(to: str, **kwargs):
        sent_calls.append({"to": to, **kwargs})
        return True

    monkeypatch.setattr(
        email_service, "send_branch_manager_credentials", fake_send_credentials
    )

    manager_email = "siliguri.manager@example.com"
    manager_pw = "BranchPass123"

    # 2. Assign Branch Manager
    assign_res = await client.post(
        "/api/v1/locations/assign-manager",
        json={
            "location_id": loc_id,
            "name": "Rohan Das",
            "email": manager_email,
            "password": manager_pw,
            "phone": "9876501234",
            "login_url": "https://srikrishna-seva-niketan-admin.vercel.app/login",
        },
        headers=auth_headers,
    )
    assert assign_res.status_code == 201, assign_res.text
    payload = assign_res.json()["data"]
    assert payload["email_sent"] is True
    assert payload["user"]["email"] == manager_email
    assert payload["user"]["role"] == "manager"
    assert payload["user"]["location_ids"] == [loc_id]
    assert len(payload["location"]["managers"]) == 1
    assert payload["location"]["managers"][0]["email"] == manager_email

    # 3. Verify credential email spy received exact details
    assert len(sent_calls) == 1
    assert sent_calls[0]["to"] == manager_email
    assert sent_calls[0]["login_email"] == manager_email
    assert sent_calls[0]["password"] == manager_pw
    assert sent_calls[0]["branch_name"] == "Siliguri Branch"

    # 4. Duplicate email must fail with 409 Conflict
    dup_res = await client.post(
        "/api/v1/locations/assign-manager",
        json={
            "location_id": loc_id,
            "name": "Another Manager",
            "email": manager_email,
            "password": "AnotherPassword9",
        },
        headers=auth_headers,
    )
    assert dup_res.status_code == 409

    # 4b. Creating a branch manager via generic /users endpoint must be rejected
    legacy_res = await client.post(
        "/api/v1/users",
        json={
            "name": "Legacy Attempt",
            "email": "legacy.manager@example.com",
            "password": "StrongPassword1!",
            "role": "manager",
        },
        headers=auth_headers,
    )
    assert legacy_res.status_code == 400

    # 5. Verify new Branch Manager can log in immediately and see scoped branch
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": manager_email, "password": manager_pw},
    )
    assert login_res.status_code == 200, login_res.text
    token = login_res.json()["data"]["access_token"]
    mgr_headers = {"Authorization": f"Bearer {token}"}

    list_res = await client.get("/api/v1/locations", headers=mgr_headers)
    assert list_res.status_code == 200
    items = list_res.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["id"] == loc_id
    assert items[0]["managers"][0]["name"] == "Rohan Das"

    # Cleanup
    user_doc = await User.find_one({"email": manager_email})
    if user_doc:
        await user_doc.delete()
    await client.delete(f"/api/v1/locations/{loc_id}", headers=auth_headers)
