"""Sequential invoice / bill numbering starting from 001 (1, 2, 3...) — 100% DB-backed."""

from __future__ import annotations

import re
from typing import Optional

from pymongo import ReturnDocument


def format_bill_no(bill_no: Optional[int]) -> Optional[str]:
    """Format numeric bill number into zero-padded 3-digit string ('001', '002', ...)."""
    if bill_no is None:
        return None
    return f"{int(bill_no):03d}"


async def _max_int_bill_no(db, collection: str) -> int:
    docs = (
        await db[collection]
        .find({"bill_no": {"$type": "number"}}, {"bill_no": 1})
        .sort("bill_no", -1)
        .limit(1)
        .to_list(length=1)
    )
    if not docs:
        return 0
    return int(docs[0].get("bill_no") or 0)


async def _max_prefixed_seq(db, collection: str, field: str, prefix: str) -> int:
    cursor = db[collection].find(
        {field: {"$regex": f"^{re.escape(prefix)}\\d+$"}},
        {field: 1},
    )
    docs = await cursor.to_list(length=None)
    best = 0
    for d in docs:
        val = str(d.get(field) or "")
        suffix = val[len(prefix):]
        if suffix.isdigit():
            best = max(best, int(suffix))
    return best


async def sync_all_counters(db) -> None:
    """Reconcile sequential counters with live MongoDB collections.

    Ensures deleting branches/customers/bills resets empty counters back to 0
    so new bills/receipts start cleanly from 001 again.
    """
    monthly_max = await _max_int_bill_no(db, "monthly_bills")
    asg_max = await _max_int_bill_no(db, "assignments")
    rcp_max = await _max_prefixed_seq(db, "payments", "receipt_no", "RCP-")
    pay_max = await _max_prefixed_seq(db, "staff_payments", "voucher_no", "PAY-")

    for counter_id, target_seq in (
        ("monthly_bill_seq_v2", monthly_max),
        ("assignment_bill_seq_v2", asg_max),
        ("payment_receipt_seq", rcp_max),
        ("staff_payment_seq", pay_max),
    ):
        await db["counters"].update_one(
            {"_id": counter_id},
            {"$set": {"seq": target_seq}},
            upsert=True,
        )


async def next_sequential_bill_no(db, counter_kind: str) -> int:
    """Allocate sequential 1-based bill number ('monthly' or 'assignment') from DB."""
    if counter_kind == "monthly":
        v2_id = "monthly_bill_seq_v2"
        live_max = await _max_int_bill_no(db, "monthly_bills")
    else:
        v2_id = "assignment_bill_seq_v2"
        live_max = await _max_int_bill_no(db, "assignments")

    if live_max == 0:
        await db["counters"].update_one(
            {"_id": v2_id},
            {"$set": {"seq": 0}},
            upsert=True,
        )
    else:
        await db["counters"].update_one(
            {"_id": v2_id},
            {"$max": {"seq": live_max}},
            upsert=True,
        )

    res = await db["counters"].find_one_and_update(
        {"_id": v2_id},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(res["seq"])


async def next_receipt_no(db) -> str:
    """Allocate sequential client receipt number ('RCP-001', 'RCP-002', ...)."""
    live_max = await _max_prefixed_seq(db, "payments", "receipt_no", "RCP-")
    if live_max == 0:
        await db["counters"].update_one(
            {"_id": "payment_receipt_seq"},
            {"$set": {"seq": 0}},
            upsert=True,
        )
    else:
        await db["counters"].update_one(
            {"_id": "payment_receipt_seq"},
            {"$max": {"seq": live_max}},
            upsert=True,
        )

    res = await db["counters"].find_one_and_update(
        {"_id": "payment_receipt_seq"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return f"RCP-{int(res['seq']):03d}"


async def next_staff_voucher_no(db) -> str:
    """Allocate sequential staff payout voucher number ('PAY-001', 'PAY-002', ...)."""
    live_max = await _max_prefixed_seq(db, "staff_payments", "voucher_no", "PAY-")
    if live_max == 0:
        await db["counters"].update_one(
            {"_id": "staff_payment_seq"},
            {"$set": {"seq": 0}},
            upsert=True,
        )
    else:
        await db["counters"].update_one(
            {"_id": "staff_payment_seq"},
            {"$max": {"seq": live_max}},
            upsert=True,
        )

    res = await db["counters"].find_one_and_update(
        {"_id": "staff_payment_seq"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return f"PAY-{int(res['seq']):03d}"
