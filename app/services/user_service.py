"""Shared user account creation helper."""

from __future__ import annotations

from typing import List, Optional

from app.core.exceptions import ConflictException
from app.core.security import hash_password
from app.dependencies.auth import ActorContext
from app.models.enums import ActivityAction
from app.models.user import User
from app.services.activity_service import activity_service


async def create_user_account(
    *,
    name: str,
    email: str,
    password: str,
    phone: Optional[str] = None,
    role: str = "admin",
    extra_permissions: Optional[List[str]] = None,
    location_ids: Optional[List[str]] = None,
    is_active: bool = True,
    is_superuser: bool = False,
    actor: ActorContext,
    description: Optional[str] = None,
) -> User:
    """Create a user account, enforcing unique email and recording an audit log."""
    normalized_email = email.lower().strip()
    if await User.find_one({"email": normalized_email}) is not None:
        raise ConflictException("Email already registered")

    user = User(
        name=name.strip(),
        email=normalized_email,
        hashed_password=hash_password(password),
        phone=phone.strip() if phone else None,
        role=role,
        extra_permissions=list(extra_permissions or []),
        location_ids=list(location_ids or []),
        is_active=is_active,
        is_superuser=is_superuser,
    )
    await user.insert()

    await activity_service.log(
        ActivityAction.CREATE,
        "users",
        user_id=actor.user_id,
        user_email=actor.email,
        entity_id=str(user.id),
        description=description or f"Created user {normalized_email}",
        ip_address=actor.ip_address,
        user_agent=actor.user_agent,
    )
    return user
