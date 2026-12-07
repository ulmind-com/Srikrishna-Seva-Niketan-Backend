"""Router-level helpers for building consistent responses."""

from __future__ import annotations

from typing import Any, List, Sequence, Type

from pydantic import BaseModel, ValidationError

from app.core.logging import get_logger
from app.core.pagination import PaginationParams
from app.core.responses import build_pagination_meta, success_response

logger = get_logger(__name__)


def serialize_list(schema: Type[BaseModel], items: Sequence[Any]) -> List[dict]:
    """Convert a list of documents to JSON-ready dicts via a response schema.

    A single malformed document must not take down the whole list endpoint, so
    items that fail validation are skipped (and logged) instead of raising —
    the endpoint still returns every valid record rather than a 500.
    """
    out: List[dict] = []
    for item in items:
        try:
            out.append(schema.model_validate(item).model_dump(mode="json"))
        except ValidationError as exc:
            logger.warning(
                "Skipping document that failed %s validation: %s",
                schema.__name__,
                exc,
                extra={"doc_id": str(getattr(item, "id", None))},
            )
    return out


def paginated_response(
    schema: Type[BaseModel],
    items: Sequence[Any],
    total: int,
    params: PaginationParams,
    message: str = "Fetched successfully",
) -> dict:
    """Build the standard envelope for a paginated list endpoint."""
    meta = build_pagination_meta(total, params.page, params.page_size)
    return success_response(
        data={
            "items": serialize_list(schema, items),
            "pagination": meta.model_dump(),
        },
        message=message,
    )


def item_response(
    schema: Type[BaseModel],
    item: Any,
    message: str = "Fetched successfully",
) -> dict:
    """Build the standard envelope for a single-item endpoint."""
    return success_response(
        data=schema.model_validate(item).model_dump(mode="json"), message=message
    )


def sync_identity_documents(data: dict, *, sync_kyc: bool = False) -> dict:
    """Normalise ``documents`` array and mirror primary/Voter/PAN fields for backwards compat."""
    if "documents" not in data or data["documents"] is None:
        return data

    cleaned = []
    for raw in data["documents"]:
        if not isinstance(raw, dict):
            continue
        doc_type = (raw.get("doc_type") or "").strip()
        doc_num = (raw.get("doc_number") or "").strip() or None
        file_val = raw.get("file") or None
        if doc_type and (doc_num or file_val):
            cleaned.append({"doc_type": doc_type, "doc_number": doc_num, "file": file_val})

    data["documents"] = cleaned
    if cleaned:
        target_type = str(data.get("id_proof_type") or "").strip().lower()
        primary = next(
            (d for d in cleaned if target_type and d["doc_type"].lower() == target_type),
            cleaned[0],
        )
        if not data.get("id_proof_type"):
            data["id_proof_type"] = primary["doc_type"]
        if not data.get("id_proof_number"):
            data["id_proof_number"] = primary["doc_number"]
        if not data.get("id_proof") and primary["doc_type"].lower() == str(data.get("id_proof_type") or "").strip().lower():
            data["id_proof"] = primary["file"]
    else:
        # Preserve explicitly entered ID proof type / number when no file documents were uploaded.
        if "id_proof_type" not in data:
            data["id_proof_type"] = None
        if "id_proof_number" not in data:
            data["id_proof_number"] = None
        if "id_proof" not in data:
            data["id_proof"] = None

    if sync_kyc:
        voter = next((d for d in cleaned if "voter" in d["doc_type"].lower()), None)
        pan = next((d for d in cleaned if "pan" in d["doc_type"].lower().split()), None)
        bank = next((d for d in cleaned if "bank" in d["doc_type"].lower()), None)
        data["voter_number"] = voter["doc_number"] if voter else None
        data["voter_photo"] = voter["file"] if voter else None
        data["pan_number"] = pan["doc_number"] if pan else None
        data["pan_photo"] = pan["file"] if pan else None
        if bank is not None:
            if bank.get("doc_number"):
                data["bank_account_number"] = bank["doc_number"]
            data["bank_photo"] = bank["file"]

    return data


def _asset_dict(asset: Any) -> dict:
    if asset is None:
        return {}
    if isinstance(asset, dict):
        return asset
    if hasattr(asset, "model_dump"):
        return asset.model_dump(mode="json")
    return {}


def _is_pdf_asset(asset: Any) -> bool:
    d = _asset_dict(asset)
    fmt = str(d.get("format") or "").lower()
    if fmt == "pdf":
        return True
    url = str(d.get("url") or "").lower().split("?")[0]
    return url.endswith(".pdf")


def build_employee_kyc_documents(emp: Any) -> List[dict]:
    """Assemble the unified list of all submitted KYC/identity documents on an employee record."""
    items: List[dict] = []
    seen_urls: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()

    def _add(
        key: str,
        title: str,
        badge: str,
        doc_type: str,
        number: Optional[str],
        asset: Any,
        verification: Any = None,
    ) -> None:
        ad = _asset_dict(asset)
        url = ad.get("url")
        clean_num = (number or "").strip() or None
        if not url and not clean_num:
            return
        if url and url in seen_urls:
            return
        norm_key = (doc_type.lower().strip(), (clean_num or "").lower())
        if not url and norm_key in seen_keys:
            return
        if url:
            seen_urls.add(url)
        seen_keys.add(norm_key)
        items.append(
            {
                "key": key,
                "title": title,
                "badge": badge,
                "doc_type": doc_type,
                "number": clean_num,
                "url": url,
                "format": ad.get("format"),
                "resource_type": ad.get("resource_type"),
                "original_filename": ad.get("original_filename"),
                "is_pdf": _is_pdf_asset(ad) if url else False,
                "verification": verification,
            }
        )

    id_type = getattr(emp, "id_proof_type", None)
    id_num = getattr(emp, "id_proof_number", None)
    id_asset = getattr(emp, "id_proof", None)
    _add(
        "primary_id",
        id_type or "Primary Government ID",
        "Primary ID",
        id_type or "Primary ID",
        id_num,
        id_asset,
        verification=getattr(emp, "document_verification", None),
    )

    _add(
        "voter",
        "Voter ID Card",
        "Voter Card",
        "Voter ID",
        getattr(emp, "voter_number", None),
        getattr(emp, "voter_photo", None),
    )

    _add(
        "pan",
        "PAN Card",
        "PAN Card",
        "PAN",
        getattr(emp, "pan_number", None),
        getattr(emp, "pan_photo", None),
    )

    bank_ac = getattr(emp, "bank_account_number", None)
    bank_ifsc = getattr(emp, "bank_ifsc", None)
    bank_num = (
        f"A/C: {bank_ac}" + (f" | IFSC: {bank_ifsc}" if bank_ifsc else "")
        if bank_ac
        else None
    )
    _add(
        "bank",
        "Bank Account & Passbook / Cheque",
        "Bank Details",
        "Bank Passbook",
        bank_num,
        getattr(emp, "bank_photo", None),
    )

    for idx, d in enumerate(getattr(emp, "documents", None) or []):
        dt_str = (getattr(d, "doc_type", None) or (d.get("doc_type") if isinstance(d, dict) else "") or "Document").strip()
        dn_str = getattr(d, "doc_number", None) if not isinstance(d, dict) else d.get("doc_number")
        df_obj = getattr(d, "file", None) if not isinstance(d, dict) else d.get("file")
        _add(f"doc_{idx}_{dt_str}", dt_str, dt_str, dt_str, dn_str, df_obj)

    _add("photo", "Applicant Photo (Current)", "Profile Photo", "Photo", None, getattr(emp, "photo", None))
    _add(
        "signature",
        "Applicant Signature / Thumb Impression",
        "Signature",
        "Signature",
        None,
        getattr(emp, "signature", None),
    )

    return items
