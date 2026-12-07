"""Tests for operational staff (employee) endpoints."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from app.models.location import Location


@pytest.mark.asyncio
async def test_create_employee_minimal(client, auth_headers):
    loc = await Location.find_one({})
    assert loc is not None
    payload = {
        "name": "Nurse Simple",
        "phone": "9876543201",
        "location_id": str(loc.id),
        "category": "nurse",
    }
    resp = await client.post("/api/v1/employees", json=payload, headers=auth_headers)
    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["name"] == "Nurse Simple"
    assert data["code"].startswith("EMP-")
    assert data["location_id"] == str(loc.id)
    assert data["verification_status"] == "verified"


@pytest.mark.asyncio
async def test_create_multiple_employees_without_email_no_duplicate_error(client, auth_headers):
    """Ensure multiple staff can be registered without email without unique index collision."""
    loc = await Location.find_one({})
    assert loc is not None

    for i in range(1, 4):
        payload = {
            "name": f"Nurse Batch {i}",
            "phone": f"987654321{i}",
            "location_id": str(loc.id),
            "category": "nurse",
        }
        resp = await client.post("/api/v1/employees", json=payload, headers=auth_headers)
        assert resp.status_code == 201, f"Failed on employee {i}: {resp.json()}"
        assert resp.json()["success"] is True


@pytest.mark.asyncio
async def test_create_employee_with_frontend_empty_fields(client, auth_headers):
    """Ensure empty strings from frontend form are converted and don't fail validation or server."""
    loc = await Location.find_one({})
    assert loc is not None

    fe_payload = {
        "name": "Staff Form Values",
        "phone": "9876500001",
        "alt_phone": "",
        "category": "aaya",
        "gender": "",
        "experience": "",
        "location_id": str(loc.id),
        "address": "",
        "city": "",
        "pincode": "",
        "id_proof_type": "",
        "id_proof_number": "",
        "id_proof": None,
        "photo": None,
        "signature": None,
        "status": "available",
        "daily_rate": None,
        "join_date": "",
        "rating": "5",
        "notes": "",
        "is_active": True,
        "email": "",
    }
    resp = await client.post("/api/v1/employees", json=fe_payload, headers=auth_headers)
    assert resp.status_code == 201
    data = resp.json()["data"]

    assert data["name"] == "Staff Form Values"
    assert data["gender"] is None
    assert data["join_date"] == dt.datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    assert data["email"] is None
    assert data["rating"] == 5.0


@pytest.mark.asyncio
async def test_create_employee_duplicate_email_handled(client, auth_headers):
    loc = await Location.find_one({})
    assert loc is not None

    p1 = {
        "name": "Nurse With Email",
        "phone": "9876500002",
        "location_id": str(loc.id),
        "email": "unique.nurse@ssn.com",
    }
    r1 = await client.post("/api/v1/employees", json=p1, headers=auth_headers)
    assert r1.status_code == 201

    p2 = {
        "name": "Nurse Dup Email",
        "phone": "9876500003",
        "location_id": str(loc.id),
        "email": "unique.nurse@ssn.com",
    }
    r2 = await client.post("/api/v1/employees", json=p2, headers=auth_headers)
    assert r2.status_code == 409
    assert r2.json()["success"] is False


@pytest.mark.asyncio
async def test_employee_kyc_fields_returned(client, auth_headers):
    loc = await Location.find_one({})
    assert loc is not None

    payload = {
        "name": "Nurse KYC Check",
        "phone": "9876500004",
        "location_id": str(loc.id),
        "id_proof_type": "Aadhaar",
        "id_proof_number": "1234-5678-9012",
        "voter_number": "VTR9876543",
        "pan_number": "ABCDE1234F",
        "bank_account_number": "9182736450",
        "bank_ifsc": "SBIN0001234",
    }
    resp = await client.post("/api/v1/employees", json=payload, headers=auth_headers)
    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["voter_number"] == "VTR9876543"
    assert data["pan_number"] == "ABCDE1234F"
    assert data["bank_account_number"] == "9182736450"
    assert data["bank_ifsc"] == "SBIN0001234"


@pytest.mark.asyncio
async def test_staff_create_with_empty_strings(client, auth_headers):
    payload = {
        "name": "Attendant Ram",
        "category": "Health Attendant",
        "service_label": "24h attendant",
        "rating": "4.5",
        "price_7_days": "",
        "price_15_days": "",
        "price_30_days": "",
        "order": "",
        "experience": "",
        "bio": "",
    }
    resp = await client.post("/api/v1/staff", json=payload, headers=auth_headers)
    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["name"] == "Attendant Ram"
    assert data["rating"] == 4.5
    assert data["price_7_days"] is None
    assert data["order"] == 0


@pytest.mark.asyncio
async def test_employee_optional_profile_fields_and_backend_options(client, auth_headers):
    """Backend serves employee options dynamically and persists optional profile fields."""
    loc = await Location.find_one({})
    assert loc is not None

    opt_resp = await client.get("/api/v1/employees/options", headers=auth_headers)
    assert opt_resp.status_code == 200, opt_resp.text
    opts = opt_resp.json()["data"]
    assert any(c["value"] == "nurse" for c in opts["categories"])
    assert any(g["value"] == "female" for g in opts["genders"])
    assert any(d["value"] == "Aadhaar" for d in opts["id_proof_types"])
    assert any(s["value"] == "available" for s in opts["statuses"])

    portal_opt_resp = await client.get("/api/v1/staff-portal/options")
    assert portal_opt_resp.status_code == 200
    assert portal_opt_resp.json()["data"] == opts

    # 1. All 7 requested fields filled cleanly (no documents uploaded) -> preserved!
    create_payload = {
        "name": "Susmita Das",
        "phone": "9876540001",
        "alt_phone": "9876540002",
        "email": "susmita.das@example.com",
        "dob": "1994-05-14",
        "location_id": str(loc.id),
        "category": "nurse",
        "previous_employer": "Apollo Gleneagles",
        "work_history": "ICU & post-operative elderly patient care",
        "id_proof_type": "Aadhaar",
        "id_proof_number": "1234 5678 9012",
        "documents": [],
    }
    res1 = await client.post("/api/v1/employees", json=create_payload, headers=auth_headers)
    assert res1.status_code == 201, res1.text
    emp1 = res1.json()["data"]
    assert emp1["dob"] == "1994-05-14"
    assert emp1["alt_phone"] == "9876540002"
    assert emp1["email"] == "susmita.das@example.com"
    assert emp1["previous_employer"] == "Apollo Gleneagles"
    assert emp1["work_history"] == "ICU & post-operative elderly patient care"
    assert emp1["id_proof_type"] == "Aadhaar"
    assert emp1["id_proof_number"] == "1234 5678 9012"

    # Update optional fields cleanly
    upd = await client.put(
        f"/api/v1/employees/{emp1['id']}",
        json={
            "previous_employer": "AMRI Hospital",
            "work_history": "24h home bedside nursing",
            "dob": "1994-05-15",
            "id_proof_type": "PAN",
            "id_proof_number": "ABCDE1234F",
            "documents": [],
        },
        headers=auth_headers,
    )
    assert upd.status_code == 200, upd.text
    upd_data = upd.json()["data"]
    assert upd_data["previous_employer"] == "AMRI Hospital"
    assert upd_data["work_history"] == "24h home bedside nursing"
    assert upd_data["dob"] == "1994-05-15"
    assert upd_data["id_proof_type"] == "PAN"
    assert upd_data["id_proof_number"] == "ABCDE1234F"

    # 2. All optional fields submitted as empty strings -> still succeeds (none mandatory)
    empty_payload = {
        "name": "Minimal Staff",
        "phone": "9876540003",
        "alt_phone": "",
        "email": "",
        "dob": "",
        "location_id": str(loc.id),
        "category": "aaya",
        "previous_employer": "",
        "work_history": "",
        "id_proof_type": "",
        "id_proof_number": "",
        "documents": [],
    }
    res2 = await client.post("/api/v1/employees", json=empty_payload, headers=auth_headers)
    assert res2.status_code == 201, res2.text
    emp2 = res2.json()["data"]
    assert emp2["dob"] is None
    assert emp2["previous_employer"] is None
    assert emp2["work_history"] is None
    assert emp2["id_proof_type"] is None
    assert emp2["id_proof_number"] is None


@pytest.mark.asyncio
async def test_employee_kyc_documents_projection_and_pdf_flag(client, auth_headers):
    """All uploaded KYC docs (images and PDFs) surface in kyc_documents without dropping."""
    loc = await Location.find_one({})
    assert loc is not None

    payload = {
        "name": "Kamala Test",
        "phone": "9876540099",
        "location_id": str(loc.id),
        "id_proof_type": "Aadhaar",
        "id_proof_number": "12345678910",
        "documents": [
            {
                "doc_type": "Aadhaar",
                "doc_number": "12345678910",
                "file": {"url": "https://res.cloudinary.com/demo/aadhaar.jpg", "format": "jpg"},
            },
            {
                "doc_type": "Voter ID",
                "doc_number": "snv1234566",
                "file": {
                    "url": "https://res.cloudinary.com/demo/voter.pdf",
                    "format": "pdf",
                    "original_filename": "Mamoni Voter.pdf",
                },
            },
            {
                "doc_type": "Bank Passbook",
                "doc_number": "9988776655",
                "file": {"url": "https://res.cloudinary.com/demo/bank.pdf", "format": "pdf"},
            },
        ],
    }
    res = await client.post("/api/v1/employees", json=payload, headers=auth_headers)
    assert res.status_code == 201, res.text
    emp = res.json()["data"]
    assert emp["voter_number"] == "snv1234566"
    assert emp["voter_photo"]["format"] == "pdf"
    assert emp["bank_account_number"] == "9988776655"
    assert emp["bank_photo"]["format"] == "pdf"

    kyc_docs = emp["kyc_documents"]
    voter_item = next((d for d in kyc_docs if d["key"] == "voter"), None)
    assert voter_item is not None
    assert voter_item["is_pdf"] is True
    assert voter_item["url"] == "https://res.cloudinary.com/demo/voter.pdf"
    assert voter_item["original_filename"] == "Mamoni Voter.pdf"

    primary_item = next((d for d in kyc_docs if d["key"] == "primary_id"), None)
    assert primary_item is not None
    assert primary_item["is_pdf"] is False
    assert primary_item["url"] == "https://res.cloudinary.com/demo/aadhaar.jpg"

    bank_item = next((d for d in kyc_docs if d["key"] == "bank"), None)
    assert bank_item is not None
    assert bank_item["is_pdf"] is True
