"""Branch / office location endpoints (multi-location staff management)."""

from __future__ import annotations

import secrets
import string
from typing import Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query

from app.api.helpers import item_response, paginated_response
from app.core.exceptions import ConflictException, NotFoundException
from app.core.pagination import PaginationParams, pagination_params
from app.core.responses import success_response
from app.core.security import hash_password
from app.dependencies.auth import ActorContext, require_permission
from app.models.enums import ActivityAction
from app.models.location import Location
from app.models.user import User
from app.schemas.location import (
    BranchManagerAssignRequest,
    BranchManagerAssignResponse,
    BranchManagerSummary,
    LocationCreate,
    LocationResponse,
    LocationUpdate,
)
from app.schemas.user import UserResponse
from app.services.activity_service import activity_service
from app.services.crud import CrudService
from app.services.email_service import email_service

router = APIRouter(prefix="/locations", tags=["Locations"])

_locations = CrudService(
    Location, entity="location", search_fields=("name", "code", "city", "address"),
)

_CODE_ALPHABET = string.ascii_uppercase + string.digits


async def _unique_code(seed: str = "") -> str:
    """Generate a unique branch code like ``SSN-KOL-4F2A``."""
    base = "".join(c for c in seed.upper() if c.isalnum())[:3] or "BR"
    for _ in range(10):
        suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
        code = f"SSN-{base}-{suffix}"
        if await Location.find_one({"code": code}) is None:
            return code
    return f"SSN-{secrets.token_hex(4).upper()}"


def _scope(actor: ActorContext) -> dict:
    """Restrict a location query to the actor's own branches (by ``_id``)."""
    if not actor.is_scoped:
        return {}
    ids = [ObjectId(x) for x in actor.location_ids if ObjectId.is_valid(x)]
    return {"_id": {"$in": ids}}


async def _attach_managers(items: List[Location]) -> List[LocationResponse]:
    """Attach assigned non-superuser branch managers to each LocationResponse."""
    loc_ids = [str(doc.id) for doc in items]
    managers_by_loc: Dict[str, List[BranchManagerSummary]] = {lid: [] for lid in loc_ids}
    if loc_ids:
        users = await User.find(
            {"location_ids": {"$in": loc_ids}, "is_superuser": False}
        ).to_list()
        for user in users:
            summary = BranchManagerSummary(
                id=str(user.id),
                name=user.name,
                email=user.email,
                phone=user.phone,
                is_active=user.is_active,
            )
            for lid in user.location_ids:
                if lid in managers_by_loc:
                    managers_by_loc[lid].append(summary)
    return [
        LocationResponse.model_validate(doc).model_copy(
            update={"managers": managers_by_loc.get(str(doc.id), [])}
        )
        for doc in items
    ]


@router.get("", summary="List locations")
async def list_locations(
    params: PaginationParams = Depends(pagination_params),
    is_active: Optional[bool] = Query(None),
    actor: ActorContext = Depends(require_permission("locations", "view")),
) -> dict:
    filters: dict = _scope(actor)
    if is_active is not None:
        filters["is_active"] = is_active
    items, total = await _locations.paginate(
        page=params.page, page_size=params.page_size, search=params.search,
        sort_by=params.sort_by or "order", sort_order=params.sort_direction,
        filters=filters or None,
    )
    enriched = await _attach_managers(items)
    return paginated_response(LocationResponse, enriched, total, params)


@router.post("/assign-manager", status_code=201, summary="Create and assign a branch manager")
async def assign_branch_manager(
    payload: BranchManagerAssignRequest,
    actor: ActorContext = Depends(require_permission("users", "create")),
) -> dict:
    """Create a branch-scoped ``manager`` user for a branch and email their login details."""
    loc = await _locations.get_or_404(payload.location_id)
    if not actor.can_access_location(str(loc.id)):
        raise NotFoundException("Location not found")

    email = payload.email.lower().strip()
    if await User.find_one({"email": email}):
        raise ConflictException("Email already registered")

    user = User(
        name=payload.name.strip(),
        email=email,
        hashed_password=hash_password(payload.password),
        phone=payload.phone.strip() if payload.phone else None,
        role="manager",
        location_ids=[str(loc.id)],
        is_active=True,
        is_superuser=False,
    )
    await user.insert()

    await activity_service.log(
        ActivityAction.CREATE,
        "users",
        user_id=actor.user_id,
        user_email=actor.email,
        entity_id=str(user.id),
        description=f"Assigned branch manager {email} to {loc.name} ({loc.code})",
        ip_address=actor.ip_address,
        user_agent=actor.user_agent,
    )

    login_url = (payload.login_url or "").strip() or "https://srikrishna-seva-niketan-admin.vercel.app/login"
    email_sent = await email_service.send_branch_manager_credentials(
        email,
        manager_name=user.name,
        login_email=email,
        password=payload.password,
        branch_name=loc.name,
        branch_code=loc.code,
        login_url=login_url,
    )

    enriched_loc = (await _attach_managers([loc]))[0]
    resp = BranchManagerAssignResponse(
        user=UserResponse.model_validate(user),
        location=enriched_loc,
        email_sent=email_sent,
    )
    return success_response(
        data=resp.model_dump(mode="json"),
        message=f"Branch manager assigned to {loc.name}",
    )


@router.get("/{location_id}", summary="Get location")
async def get_location(
    location_id: str,
    actor: ActorContext = Depends(require_permission("locations", "view")),
) -> dict:
    doc = await _locations.get_or_404(location_id)
    if not actor.can_access_location(str(doc.id)):
        raise NotFoundException("Location not found")
    enriched = (await _attach_managers([doc]))[0]
    return item_response(LocationResponse, enriched)


def _invalidate_caches():
    try:
        from app.api.v1.staff_portal.router import _BRANCHES_CACHE, _BRANCH_MAP_CACHE
        import app.api.v1.staff_portal.router as sp
        sp._BRANCHES_CACHE = (0.0, [])
        sp._BRANCH_MAP_CACHE.clear()
    except Exception:
        pass


@router.post("", status_code=201, summary="Create location")
async def create_location(
    payload: LocationCreate,
    actor: ActorContext = Depends(require_permission("locations", "create")),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    if not data.get("code"):
        data["code"] = await _unique_code(data.get("city") or data.get("name", ""))
    doc = await _locations.create(data, actor)
    _invalidate_caches()

    from app.dependencies.scoping import get_default_location_id, set_default_location_id

    if not get_default_location_id():
        set_default_location_id(str(doc.id))

    return item_response(LocationResponse, doc, "Location created")


@router.put("/{location_id}", summary="Update location")
async def update_location(
    location_id: str,
    payload: LocationUpdate,
    actor: ActorContext = Depends(require_permission("locations", "update")),
) -> dict:
    existing = await _locations.get_or_404(location_id)
    if not actor.can_access_location(str(existing.id)):
        raise NotFoundException("Location not found")
    doc = await _locations.update(
        location_id, payload.model_dump(exclude_unset=True), actor
    )
    _invalidate_caches()
    return item_response(LocationResponse, doc, "Location updated")


@router.delete("/{location_id}", summary="Delete location")
async def delete_location(
    location_id: str,
    actor: ActorContext = Depends(require_permission("locations", "delete")),
) -> dict:
    existing = await _locations.get_or_404(location_id)
    if not actor.can_access_location(str(existing.id)):
        raise NotFoundException("Location not found")
    await _locations.delete(location_id, actor)
    _invalidate_caches()

    from app.services.cascade_delete import cascade_delete_location

    await cascade_delete_location(location_id)
    return success_response(message="Location and all branch data deleted")
