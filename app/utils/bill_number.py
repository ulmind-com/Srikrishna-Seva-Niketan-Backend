"""Sequential invoice / bill numbering starting from 001 (1, 2, 3...) — 100% DB-backed & concurrency-safe.

Algorithm for General / Monthly Bills (``monthly_bills``):
- Numbers are **strictly scoped per billing period** (``YYYY-MM`` or ``YYYY-MM-DD_YYYY-MM-DD``) so
  viewing/printing Previous Month or a custom date filter NEVER consumes numbers from Current Month.
- Allocation uses **Contiguous Gap-Free Sequence (Smallest Missing Positive Integer / MEX)** backed
  by a per-period atomic counter in ``counters`` (``monthly_bill_period:<period_key>``):
  - When a period has no live bills (or after deletions), the first bill issued is GUARANTEED ``001``,
    the second ``002``, the third ``003``, and so on.
  - Orphan bills (deleted customer/branch or no assignment overlapping that bill's period) are
    automatically pruned and period counters re-synced so stale data never inflates numbers.
"""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import re
from typing import Dict, Optional

from pymongo import ReturnDocument

# Per-counter async locks coalesce high-concurrency requests inside each worker process.
_COUNTER_LOCKS: Dict[str, asyncio.Lock] = {}

_PERIOD_COUNTER_PREFIX = "monthly_bill_period:"
_SEQUENCE_MIGRATION_ID = "monthly_bill_seq_v4_per_period"
_STALE_EMPTY_COUNTER_SECONDS = 3.0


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


def _parse_period_bounds(period_key: Optional[str]) -> Optional[tuple[dt.date, dt.date]]:
    """Parse ``YYYY-MM`` or ``YYYY-MM-DD_YYYY-MM-DD`` into inclusive ``(start_date, end_date)``."""
    if not period_key:
        return None
    s = str(period_key).strip()
    if re.fullmatch(r"\d{4}-\d{2}", s):
        try:
            y_str, m_str = s.split("-")
            y, m = int(y_str), int(m_str)
            last_day = calendar.monthrange(y, m)[1]
            return dt.date(y, m, 1), dt.date(y, m, last_day)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}", s):
        try:
            p1, p2 = s.split("_")
            d1, d2 = dt.date.fromisoformat(p1), dt.date.fromisoformat(p2)
            return (d1, d2) if d2 >= d1 else None
        except ValueError:
            return None
    return None


def _to_date(val) -> Optional[dt.date]:
    if val is None:
        return None
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    try:
        return dt.date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


async def _max_int_bill_no(db, collection: str, query: Optional[dict] = None) -> int:
    flt = dict(query or {})
    flt["bill_no"] = {"$type": "number"}
    docs = (
        await db[collection]
        .find(flt, {"bill_no": 1})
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
    """Delete orphan or non-overlapping MonthlyBill records and deduplicate per (customer, period)."""
    bills = (
        await db["monthly_bills"]
        .find({}, {"key": 1, "customer_id": 1, "location_id": 1, "month": 1, "created_at": 1})
        .to_list(length=None)
    )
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

    asg_ranges_by_cust: dict[str, list[tuple[dt.date, Optional[dt.date]]]] = {}
    async for a in db["assignments"].find(
        {"status": {"$ne": "cancelled"}},
        {"customer_id": 1, "start_date": 1, "end_date": 1},
    ):
        cid = str(a.get("customer_id") or "")
        sd = _to_date(a.get("start_date"))
        ed = _to_date(a.get("end_date"))
        if cid and sd:
            asg_ranges_by_cust.setdefault(cid, []).append((sd, ed))

    orphan_ids = []
    seen_cm: dict[tuple[str, str], dict] = {}

    for mb in bills:
        cid = str(mb.get("customer_id") or "")
        lid = mb.get("location_id")
        period_key = str(mb.get("month") or "")
        bounds = _parse_period_bounds(period_key)

        if cid not in valid_cust_ids or bounds is None:
            orphan_ids.append(mb["_id"])
            continue
        if lid and str(lid) not in valid_loc_ids:
            orphan_ids.append(mb["_id"])
            continue

        p_start, p_end = bounds
        cust_asgs = asg_ranges_by_cust.get(cid, [])
        has_overlap = any(
            sd <= p_end and (ed is None or ed >= p_start)
            for sd, ed in cust_asgs
        )
        if not has_overlap:
            orphan_ids.append(mb["_id"])
            continue

        cm_key = (cid, period_key)
        canonical_key = f"{cid}:{period_key}"
        prev = seen_cm.get(cm_key)
        if prev is None:
            seen_cm[cm_key] = mb
        else:
            prev_is_canon = prev.get("key") == canonical_key
            curr_is_canon = mb.get("key") == canonical_key
            if curr_is_canon and not prev_is_canon:
                orphan_ids.append(prev["_id"])
                seen_cm[cm_key] = mb
            else:
                orphan_ids.append(mb["_id"])

    if orphan_ids:
        await db["monthly_bills"].delete_many({"_id": {"$in": orphan_ids}})
        await sync_all_counters(db)
    return len(orphan_ids)


async def compact_monthly_bills_per_period(db) -> int:
    """Re-index each billing period's live ``monthly_bills`` contiguously starting at 1 (001, 002...)."""
    docs = (
        await db["monthly_bills"]
        .find({}, {"month": 1, "bill_no": 1, "created_at": 1})
        .sort([("created_at", 1), ("bill_no", 1), ("_id", 1)])
        .to_list(length=None)
    )
    by_period: dict[str, list[dict]] = {}
    for d in docs:
        pkey = str(d.get("month") or "")
        by_period.setdefault(pkey, []).append(d)

    updated = 0
    for pkey, p_docs in by_period.items():
        for idx, d in enumerate(p_docs, start=1):
            if int(d.get("bill_no") or 0) != idx:
                await db["monthly_bills"].update_one(
                    {"_id": d["_id"]},
                    {"$set": {"bill_no": idx}},
                )
                updated += 1
    return updated


async def ensure_clean_monthly_bill_sequence(db) -> None:
    """One-time per-period normalization so every billing period starts cleanly at 001 with no gaps.

    Uses an indexed primary-key marker lookup in ``counters`` so hot requests skip scanning (<1ms).
    """
    if await db["counters"].find_one({"_id": _SEQUENCE_MIGRATION_ID}) is not None:
        return

    async with _get_lock(_SEQUENCE_MIGRATION_ID):
        if await db["counters"].find_one({"_id": _SEQUENCE_MIGRATION_ID}) is not None:
            return
        await prune_orphan_monthly_bills(db)
        await compact_monthly_bills_per_period(db)
        await db["counters"].delete_many(
            {"_id": {"$in": ["monthly_bill_no", "monthly_bill_seq_v3_clean", "assignment_bill_no"]}}
        )
        await sync_all_counters(db)
        await db["counters"].update_one(
            {"_id": _SEQUENCE_MIGRATION_ID},
            {"$set": {"done": True}},
            upsert=True,
        )


async def sync_all_counters(db) -> None:
    """Reconcile all per-period and global sequential counters with live MongoDB collections."""
    # 1. Per-period monthly bill counters
    period_maxes: dict[str, int] = {}
    async for d in db["monthly_bills"].find({"bill_no": {"$type": "number"}}, {"month": 1, "bill_no": 1}):
        pkey = str(d.get("month") or "")
        bn = int(d.get("bill_no") or 0)
        if pkey and bn > period_maxes.get(pkey, 0):
            period_maxes[pkey] = bn

    now = dt.datetime.now(dt.timezone.utc)
    active_counter_ids = set()
    for pkey, max_no in period_maxes.items():
        cid = f"{_PERIOD_COUNTER_PREFIX}{pkey}"
        active_counter_ids.add(cid)
        await db["counters"].update_one(
            {"_id": cid},
            {"$set": {"seq": max_no, "updated_at": now}},
            upsert=True,
        )

    # Reset/remove any stale period counters that no longer have live bills
    existing_period_counters = await db["counters"].find(
        {"_id": {"$regex": f"^{re.escape(_PERIOD_COUNTER_PREFIX)}"}},
        {"_id": 1},
    ).to_list(length=None)
    stale_ids = [c["_id"] for c in existing_period_counters if c["_id"] not in active_counter_ids]
    if stale_ids:
        await db["counters"].delete_many({"_id": {"$in": stale_ids}})

    # 2. Global counters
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
            {"$set": {"seq": target_seq, "updated_at": now}},
            upsert=True,
        )


def _is_stale_counter(counter_doc: Optional[dict], now: dt.datetime) -> bool:
    if not counter_doc:
        return True
    updated_at = counter_doc.get("updated_at")
    if not isinstance(updated_at, dt.datetime):
        return True
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=dt.timezone.utc)
    return (now - updated_at).total_seconds() >= _STALE_EMPTY_COUNTER_SECONDS


async def next_period_sequential_bill_no(db, period_key: str) -> int:
    """Allocate the next contiguous 1-based bill number for ``period_key`` using MEX + atomic counter.

    - Empty period (no live bills) -> always starts at ``1`` (001).
    - Period with ``{1}`` -> allocates ``2`` (002).
    - Period with a gap like ``{2}`` -> allocates ``1`` (001) to reclaim the gap cleanly.
    """
    counter_id = f"{_PERIOD_COUNTER_PREFIX}{period_key}"
    async with _get_lock(counter_id):
        existing_docs = (
            await db["monthly_bills"]
            .find({"month": period_key, "bill_no": {"$type": "number"}}, {"bill_no": 1})
            .to_list(length=None)
        )
        used_nums = {
            int(d["bill_no"])
            for d in existing_docs
            if int(d.get("bill_no") or 0) > 0
        }
        max_used = max(used_nums, default=0)

        mex = 1
        while mex in used_nums:
            mex += 1

        now = dt.datetime.now(dt.timezone.utc)
        counter_doc = await db["counters"].find_one({"_id": counter_id})

        # Gap inside live numbers (e.g., bill #001 deleted while #002 remains): reclaim gap cleanly
        if mex <= max_used:
            await db["counters"].update_one(
                {"_id": counter_id},
                {"$set": {"seq": max_used, "updated_at": now}},
                upsert=True,
            )
            return mex

        # Contiguous tail (including empty period max_used == 0 -> mex == 1)
        if counter_doc is None:
            await db["counters"].update_one(
                {"_id": counter_id},
                {"$setOnInsert": {"seq": max_used, "updated_at": now}},
                upsert=True,
            )
        else:
            cur_seq = int(counter_doc.get("seq") or 0)
            # Only preserve a +1 in-flight lead if updated within the last 3 seconds;
            # any larger lead or stale counter is always clamped back to max_used.
            if (
                cur_seq < max_used
                or cur_seq > max_used + 1
                or (cur_seq > max_used and _is_stale_counter(counter_doc, now))
            ):
                await db["counters"].update_one(
                    {"_id": counter_id, "seq": cur_seq},
                    {"$set": {"seq": max_used, "updated_at": now}},
                )

        res = await db["counters"].find_one_and_update(
            {"_id": counter_id},
            {"$inc": {"seq": 1}, "$set": {"updated_at": now}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(res["seq"])


async def rollback_period_unused_seq(db, period_key: str, allocated_no: int) -> None:
    """Roll back an unconsumed per-period bill sequence increment after a lost race."""
    counter_id = f"{_PERIOD_COUNTER_PREFIX}{period_key}"
    async with _get_lock(counter_id):
        await db["counters"].update_one(
            {"_id": counter_id, "seq": allocated_no},
            {"$inc": {"seq": -1}},
        )


async def next_sequential_bill_no(
    db,
    counter_kind: str,
    period_key: Optional[str] = None,
) -> int:
    """Atomically allocate sequential 1-based bill number ('monthly' or 'assignment') from DB."""
    if counter_kind == "monthly" and period_key:
        return await next_period_sequential_bill_no(db, period_key)

    v2_id, coll = _counter_spec(counter_kind)
    async with _get_lock(v2_id):
        live_max = await _max_int_bill_no(db, coll)
        now = dt.datetime.now(dt.timezone.utc)
        counter_doc = await db["counters"].find_one({"_id": v2_id})
        if counter_doc is None:
            await db["counters"].update_one(
                {"_id": v2_id},
                {"$setOnInsert": {"seq": live_max, "updated_at": now}},
                upsert=True,
            )
        else:
            cur_seq = int(counter_doc.get("seq") or 0)
            if (
                cur_seq < live_max
                or cur_seq > live_max + 1
                or (cur_seq > live_max and _is_stale_counter(counter_doc, now))
            ):
                await db["counters"].update_one(
                    {"_id": v2_id, "seq": cur_seq},
                    {"$set": {"seq": live_max, "updated_at": now}},
                )
        res = await db["counters"].find_one_and_update(
            {"_id": v2_id},
            {"$inc": {"seq": 1}, "$set": {"updated_at": now}},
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
