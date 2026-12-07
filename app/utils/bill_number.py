"""Sequential invoice / bill numbering starting from 001 (1, 2, 3...) — 100% DB-backed & concurrency-safe."""

from __future__ import annotations

import asyncio
import re
from typing import Dict, Optional

from pymongo import ReturnDocument

# Per-counter async locks coalesce high-concurrency requests inside each worker process.
_COUNTER_LOCKS: Dict[str, asyncio.Lock] = {}


def _get_lock(key: str) -> asyncio.Lock:
    lock = _COUNTER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _COUNTER_LOCKS[key] = lock
    return lock


def format_bill_no(bill_no: Optional[int]) -> Optional[str]:
    """Format numeric bill number into zero-padded 3-digit string ('001', '002', ...)."""
    if bill_no is None:
        return None
    return f"{int(bill_no):03d}"


def _counter_spec(counter_kind: str) -> tuple[str, str]:
    if counter_kind == "monthly":
        return "monthly_bill_seq_v2", "monthly_bills"
    return "assignment_bill_seq_v2", "assignments"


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


async def prune_orphan_monthly_bills(db) -> int:
    """Delete MonthlyBill records whose customer, branch, or assignments no longer exist."""
    bills = await db["monthly_bills"].find({}, {"customer_id": 1, "location_id": 1}).to_list(length=None)
    if not bills:
        return 0

    valid_cust_ids = {
        str(c["_id"])
        for c in await db["customers"].find({}, {"_id": 1}).to_list(length=None)
    }
    valid_loc_ids = {
        str(l["_id"])
        for l in await db["locations"].find({}, {"_id": 1}).to_list(length=None)
    }
    active_cust_with_asgs = {
        str(a.get("customer_id"))
        for a in await db["assignments"]
        .find({"status": {"$ne": "cancelled"}}, {"customer_id": 1})
        .to_list(length=None)
        if a.get("customer_id")
    }

    orphan_ids = []
    for mb in bills:
        cid = str(mb.get("customer_id") or "")
        lid = mb.get("location_id")
        if cid not in valid_cust_ids or cid not in active_cust_with_asgs:
            orphan_ids.append(mb["_id"])
        elif lid and str(lid) not in valid_loc_ids:
            orphan_ids.append(mb["_id"])

    if orphan_ids:
        await db["monthly_bills"].delete_many({"_id": {"$in": orphan_ids}})
        await sync_all_counters(db)
    return len(orphan_ids)


async def ensure_clean_monthly_bill_sequence(db) -> None:
    """Prune orphans and compact stale pre-fix gapped bill numbers once so numbering starts from 001.

    Uses an indexed primary-key marker lookup in ``counters`` so repeated hot requests
    execute in <1ms without scanning collections once cleaned.
    """
    if await db["counters"].find_one({"_id": "monthly_bill_seq_v3_clean"}) is not None:
        return

    async with _get_lock("monthly_bill_seq_v3_clean"):
        if await db["counters"].find_one({"_id": "monthly_bill_seq_v3_clean"}) is not None:
            return
        await prune_orphan_monthly_bills(db)
        docs = (
            await db["monthly_bills"]
            .find({})
            .sort([("created_at", 1), ("bill_no", 1)])
            .to_list(length=None)
        )
        nums = [int(d.get("bill_no") or 0) for d in docs]
        if docs and 1 not in nums:
            for idx, d in enumerate(docs, start=1):
                await db["monthly_bills"].update_one(
                    {"_id": d["_id"]},
                    {"$set": {"bill_no": idx}},
                )
        await sync_all_counters(db)
        await db["counters"].update_one(
            {"_id": "monthly_bill_seq_v3_clean"},
            {"$set": {"done": True}},
            upsert=True,
        )


async def sync_all_counters(db) -> None:
    """Reconcile sequential counters with live MongoDB collections."""
    monthly_max = await _max_int_bill_no(db, "monthly_bills")
    asg_max = await _max_int_bill_no(db, "assignments")
    rcp_max = await _max_prefixed_seq(db, "payments", "receipt_no", "RCP-")
    pay_max = await _max_prefixed_seq(db, "staff_payments", "voucher_no", "PAY-")
    exp_max = await _max_prefixed_seq(db, "expenses", "voucher_no", "EXP-")

    for counter_id, target_seq in (
        ("monthly_bill_seq_v2", monthly_max),
        ("assignment_bill_seq_v2", asg_max),
        ("payment_receipt_seq", rcp_max),
        ("staff_payment_seq", pay_max),
        ("expense_voucher_seq", exp_max),
    ):
        await db["counters"].update_one(
            {"_id": counter_id},
            {"$set": {"seq": target_seq}},
            upsert=True,
        )


async def next_sequential_bill_no(db, counter_kind: str) -> int:
    """Atomically allocate sequential 1-based bill number ('monthly' or 'assignment') from DB."""
    v2_id, coll = _counter_spec(counter_kind)
    async with _get_lock(v2_id):
        live_max = await _max_int_bill_no(db, coll)
        await db["counters"].update_one(
            {"_id": v2_id},
            {"$setOnInsert": {"seq": live_max}},
            upsert=True,
        )
        if live_max > 0:
            await db["counters"].update_one(
                {"_id": v2_id, "seq": {"$lt": live_max}},
                {"$set": {"seq": live_max}},
            )
        res = await db["counters"].find_one_and_update(
            {"_id": v2_id},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(res["seq"])


async def rollback_unused_seq(db, counter_kind: str, allocated_no: int) -> None:
    """Roll back an unconsumed sequence increment after a concurrent race lost on insert."""
    v2_id, _ = _counter_spec(counter_kind)
    async with _get_lock(v2_id):
        await db["counters"].update_one(
            {"_id": v2_id, "seq": allocated_no},
            {"$inc": {"seq": -1}},
        )


async def next_receipt_no(db) -> str:
    """Allocate sequential client receipt number ('RCP-001', 'RCP-002', ...)."""
    async with _get_lock("payment_receipt_seq"):
        live_max = await _max_prefixed_seq(db, "payments", "receipt_no", "RCP-")
        await db["counters"].update_one(
            {"_id": "payment_receipt_seq"},
            {"$setOnInsert": {"seq": live_max}},
            upsert=True,
        )
        if live_max > 0:
            await db["counters"].update_one(
                {"_id": "payment_receipt_seq", "seq": {"$lt": live_max}},
                {"$set": {"seq": live_max}},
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
    async with _get_lock("staff_payment_seq"):
        live_max = await _max_prefixed_seq(db, "staff_payments", "voucher_no", "PAY-")
        await db["counters"].update_one(
            {"_id": "staff_payment_seq"},
            {"$setOnInsert": {"seq": live_max}},
            upsert=True,
        )
        if live_max > 0:
            await db["counters"].update_one(
                {"_id": "staff_payment_seq", "seq": {"$lt": live_max}},
                {"$set": {"seq": live_max}},
            )
        res = await db["counters"].find_one_and_update(
            {"_id": "staff_payment_seq"},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return f"PAY-{int(res['seq']):03d}"


async def next_expense_voucher_no(db) -> str:
    """Allocate sequential expense voucher number ('EXP-001', 'EXP-002', ...)."""
    async with _get_lock("expense_voucher_seq"):
        live_max = await _max_prefixed_seq(db, "expenses", "voucher_no", "EXP-")
        await db["counters"].update_one(
            {"_id": "expense_voucher_seq"},
            {"$setOnInsert": {"seq": live_max}},
            upsert=True,
        )
        if live_max > 0:
            await db["counters"].update_one(
                {"_id": "expense_voucher_seq", "seq": {"$lt": live_max}},
                {"$set": {"seq": live_max}},
            )
        res = await db["counters"].find_one_and_update(
            {"_id": "expense_voucher_seq"},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return f"EXP-{int(res['seq']):03d}"
