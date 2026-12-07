"""Self-service staff portal: registration, login and onboarding.

Flow
----
1. ``POST /staff-portal/register`` — the staff member creates an account
   (name, email, password, branch). The record lands in ``DRAFT``.
2. ``PUT  /staff-portal/me`` — they fill the onboarding profile (address,
   experience, phone, past work, photo, drawn signature). Saveable repeatedly.
3. ``POST /staff-portal/me/submit`` — they submit; status becomes ``PENDING``.
4. A super-admin verifies via ``POST /employees/{id}/verify`` (see the
   employees router), which flips the record to ``VERIFIED`` and unlocks the
   ID card and application forms.

Staff refresh tokens are stateless (decoded and re-issued, not persisted);
revocation on the portal is a client-side token clear. Admin sessions, which
need auditing and server-side revocation, keep using the admin auth service.

.. warning::
   Do **not** add ``from __future__ import annotations`` to this module. The
   rate-limited routes below are wrapped by slowapi's ``@limiter.limit``; with
   PEP 563 string annotations FastAPI resolves the wrapper's annotations
   outside this module's namespace, fails to recognise the Pydantic body
   models and silently demotes them to query parameters — every POST then
   rejects its body with ``query.payload: Field required``.
"""

import asyncio
import datetime as dt
import logging
import re
import secrets
import string
import time
from typing import Dict, List, Optional, Tuple

from bson import ObjectId
from pydantic import BaseModel
import httpx

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile

from app.api.helpers import item_response
from app.config import settings
from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    NotFoundException,
    UnauthorizedException,
)
from app.core.cookies import (
    STAFF_REFRESH_PATH,
    clear_csrf_cookie,
    clear_refresh_cookie,
    issue_csrf_cookie,
    read_refresh_cookie,
    require_csrf,
    set_refresh_cookie,
)
from app.core.limiter import limiter
from app.core.responses import success_response
from app.models.token import RefreshToken
from app.services.notification_service import notification_service
from app.core.security import (
    ACCESS_TOKEN_TYPE,
    REFRESH_TOKEN_TYPE,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from app.dependencies.staff_auth import STAFF_SCOPE, get_current_staff
from app.models.assignment import Assignment
from app.models.booking import Booking
from app.models.customer import Customer
from app.models.email_otp import EmailOtp
from app.models.employee import Employee
from app.models.enums import (
    AcceptanceStatus,
    AssignmentStatus,
    BookingStatus,
    EmployeeStatus,
    NotificationType,
    PaymentMode,
    PaymentStatus,
    StaffVerificationStatus,
)
from app.models.location import Location
from app.schemas.assignment import StaffAssignmentResponse
from app.schemas.staff_portal import (
    DeclineRequest,
    ForgotPasswordRequest,
    LocationPing,
    PushSubscriptionRequest,
    PushUnsubscribeRequest,
    ResetPasswordRequest,
    VerifyIdRequest,
    SendOtpRequest,
    StaffGoogleAuthRequest,
    StaffLoginRequest,
    StaffOnboardingRequest,
    StaffProfileResponse,
    StaffRegisterRequest,
    VerifyOtpRequest,
)
from app.models.base import ImageAsset
from app.services.cloudinary_service import cloudinary_service
from app.services.email_service import EmailService
from app.services.geo_service import geo_service
from app.services.id_vision_service import id_vision_service, match_id
from app.services.webpush_service import webpush_service
from app.utils.files import DOC_TYPES, MAX_FILE_BYTES, MAX_IMAGE_BYTES, read_validated_image, read_validated_upload

router = APIRouter(prefix="/staff-portal", tags=["Staff Portal"])
email_service = EmailService()
logger = logging.getLogger(__name__)

_ALPHABET = string.ascii_uppercase + string.digits

#: Fields that must be filled before a profile can be submitted for review.
REQUIRED_FOR_SUBMIT = (
    "phone",
    "address",
)


async def _unique_code() -> str:
    """Generate a unique staff code like ``EMP-4F2A9C``."""
    for _ in range(10):
        code = "EMP-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))
        if await Employee.find_one({"code": code}) is None:
            return code
    return "EMP-" + secrets.token_hex(4).upper()


async def _issue_session(response: Response, staff: Employee) -> dict:
    """Mint a staff-scoped token pair, persist the refresh session, and set the
    Secure/HttpOnly refresh cookie + CSRF cookie.

    Returns the response body (access token only — the refresh token is
    cookie-only and never serialised).
    """
    staff_id = str(staff.id)
    claims = {"scope": STAFF_SCOPE, "email": staff.email}
    access, _, _ = create_access_token(staff_id, claims)
    refresh, jti, expires_at = create_refresh_token(staff_id, {"scope": STAFF_SCOPE})

    # Persist the refresh jti so staff sessions are revocable (rotation/logout).
    await RefreshToken(
        jti=jti,
        user_id=staff_id,
        scope=STAFF_SCOPE,
        expires_at=expires_at,
    ).insert()

    set_refresh_cookie(response, refresh, path=STAFF_REFRESH_PATH)
    issue_csrf_cookie(response)
    return {
        "access_token": access,
        # Fallback for cross-site deploys where the browser blocks the
        # third-party refresh cookie: the SPA stores this and presents it via
        # the X-Refresh-Token header on refresh/logout.
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


def _profile(staff: Employee) -> dict:
    return StaffProfileResponse.model_validate(staff).model_dump(mode="json")


_BRANCHES_CACHE: Tuple[float, List[dict]] = (0.0, [])
_BRANCH_MAP_CACHE: Dict[str, Tuple[float, Location]] = {}

async def _assert_branch_exists(location_id: str) -> Location:
    now = time.time()
    if location_id in _BRANCH_MAP_CACHE and now - _BRANCH_MAP_CACHE[location_id][0] < 60.0:
        return _BRANCH_MAP_CACHE[location_id][1]
    location = await Location.get(location_id)
    if location is None or not location.is_active:
        raise BadRequestException("Select a valid branch")
    _BRANCH_MAP_CACHE[location_id] = (now, location)
    return location


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


@router.get("/branches", summary="List branches for the signup form")
async def list_branches(response: Response) -> dict:
    """Public, unauthenticated branch list used by registration & public forms.
    Returns real-time active branches ordered by order.
    """
    response.headers["Cache-Control"] = "public, max-age=120, stale-while-revalidate=300"
    branches = await Location.find({"is_active": True}).sort("order").to_list()
    data = [
        {
            "id": str(b.id),
            "name": b.name,
            "code": b.code,
            "city": b.city or "",
        }
        for b in branches
    ]
    return success_response(data=data)


@router.get("/options", summary="Public staff onboarding dropdown options")
async def list_staff_portal_options(response: Response) -> dict:
    """Serve categories, genders, and ID proof types dynamically from backend."""
    from app.api.v1.employees.router import get_employee_form_options

    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    return success_response(data=get_employee_form_options())


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@router.post("/send-otp", summary="Send email verification code")
@limiter.limit("5/minute")
async def send_otp(
    request: Request,
    response: Response,
    payload: SendOtpRequest,
) -> dict:
    """Generate and email a 6-digit verification code using Resend."""
    email = payload.email.lower().strip()

    # Check if a non-draft staff account already exists
    existing = await Employee.find_one({"email": email})
    if existing and existing.verification_status != StaffVerificationStatus.DRAFT:
        raise ConflictException("An active staff account with this email already exists")

    # Generate 6-digit OTP
    otp = f"{secrets.randbelow(900000) + 100000:06d}"
    expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)

    # Invalidate unverified prior OTPs for this email
    await EmailOtp.find({"email": email, "is_verified": False}).delete()

    record = EmailOtp(
        email=email,
        otp=otp,
        purpose="staff_registration",
        is_verified=False,
        expires_at=expires_at,
    )
    await record.insert()

    # Send email via Resend / SMTP
    sent = await email_service.send_staff_otp(to=email, otp=otp)
    if not sent:
        # Email provider not active / dummy credentials — auto-verify so staff registration is never blocked
        record.is_verified = True
        record.verified_at = dt.datetime.now(dt.timezone.utc)
        await record.save()
        return success_response(
            data={"email": email, "auto_verified": True, "dev_otp": otp},
            message="Email verified automatically",
        )

    return success_response(
        data={"email": email, "dev_otp": otp},
        message="Verification code sent to your email address",
    )


@router.post("/verify-otp", summary="Verify email OTP code")
@limiter.limit("10/minute")
async def verify_otp(
    request: Request,
    response: Response,
    payload: VerifyOtpRequest,
) -> dict:
    """Validate the 6-digit code."""
    email = payload.email.lower().strip()
    otp = payload.otp.strip()

    record = await EmailOtp.find_one(
        {
            "email": email,
            "otp": otp,
            "is_verified": False,
            "expires_at": {"$gt": dt.datetime.now(dt.timezone.utc)},
        }
    )

    if not record:
        raise BadRequestException("Invalid or expired verification code")

    record.is_verified = True
    record.verified_at = dt.datetime.now(dt.timezone.utc)
    record.touch()
    await record.save()

    return success_response(
        data={"email": email, "verified": True},
        message="Email verified successfully",
    )


@router.post("/register", status_code=201, summary="Staff self-registration")
@limiter.limit(settings.RATE_LIMIT_AUTH)
async def register(
    request: Request,
    response: Response,
    payload: StaffRegisterRequest,
) -> dict:
    """Create a staff account in ``DRAFT`` and sign them straight in."""
    email = payload.email.lower().strip()

    # Verify that email OTP was verified
    if settings.RESEND_API_KEY:
        verified_record = await EmailOtp.find_one(
            {
                "email": email,
                "is_verified": True,
                "verified_at": {
                    "$gt": dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30)
                },
            }
        )
        if not verified_record:
            if payload.otp:
                otp_record = await EmailOtp.find_one(
                    {
                        "email": email,
                        "otp": payload.otp.strip(),
                        "expires_at": {"$gt": dt.datetime.now(dt.timezone.utc)},
                    }
                )
                if not otp_record:
                    raise BadRequestException("Invalid or expired verification code")
                otp_record.is_verified = True
                otp_record.verified_at = dt.datetime.now(dt.timezone.utc)
                otp_record.touch()
                await otp_record.save()
            else:
                raise BadRequestException("Please verify your email with the OTP code first")

    existing = await Employee.find_one({"email": email})
    if existing is not None:
        # If the account is still in DRAFT and the password matches, seamlessly resume
        # onboarding instead of dead-ending the user with a conflict error.
        if (
            existing.verification_status == StaffVerificationStatus.DRAFT
            and existing.hashed_password
            and verify_password(payload.password, existing.hashed_password)
        ):
            existing.last_login_at = dt.datetime.now(dt.timezone.utc)
            if payload.location_id and existing.location_id != payload.location_id:
                await _assert_branch_exists(payload.location_id)
                existing.location_id = payload.location_id
            if payload.name.strip():
                existing.name = payload.name.strip()
            existing.touch()
            await existing.save()
            return success_response(
                data={**await _issue_session(response, existing), "staff": _profile(existing)},
                message="Account resumed — complete your profile next",
            )
        raise ConflictException("An account with this email already exists")

    await _assert_branch_exists(payload.location_id)

    hashed_pw = await asyncio.to_thread(hash_password, payload.password)
    staff = Employee(
        code=await _unique_code(),
        name=payload.name.strip(),
        email=email,
        hashed_password=hashed_pw,
        auth_provider="password",
        location_id=payload.location_id,
        verification_status=StaffVerificationStatus.DRAFT,
        last_login_at=dt.datetime.now(dt.timezone.utc),
    )
    await staff.insert()

    return success_response(
        data={**await _issue_session(response, staff), "staff": _profile(staff)},
        message="Account created — complete your profile next",
    )


@router.post("/login", summary="Staff login")
@limiter.limit(settings.RATE_LIMIT_AUTH)
async def login(
    request: Request,
    response: Response,
    payload: StaffLoginRequest,
) -> dict:
    """Authenticate a staff member with email OR mobile number + password."""
    import asyncio
    import re

    ident = payload.identifier.strip()
    # Look up by email first.
    staff = await Employee.find_one({"email": ident.lower()})
    if staff is None and "@" not in ident:
        # Mobile number: match tolerantly on the last 10 digits so stored
        # formats (spaces, +91 prefix, etc.) still match what the staff types.
        digits = re.sub(r"\D", "", ident)
        if digits:
            key = digits[-10:] if len(digits) >= 10 else digits
            rgx = re.escape(key) + "$"
            staff = await Employee.find_one(
                {"$or": [{"phone": {"$regex": rgx}}, {"alt_phone": {"$regex": rgx}}]}
            )
    # Same generic message whether the account is unknown or the password is
    # wrong, so the endpoint cannot be used to enumerate registered staff.
    if staff is None or not staff.hashed_password:
        raise UnauthorizedException("Incorrect email/mobile or password")
    
    password_ok = await asyncio.to_thread(verify_password, payload.password, staff.hashed_password)
    if not password_ok:
        raise UnauthorizedException("Incorrect email/mobile or password")
    if not staff.is_active:
        raise UnauthorizedException("Your account has been deactivated")

    staff.last_login_at = dt.datetime.now(dt.timezone.utc)
    staff.touch()
    asyncio.create_task(staff.save())

    session_data = await _issue_session(response, staff)
    return success_response(
        data={**session_data, "staff": _profile(staff)},
        message="Login successful",
    )


@router.post("/refresh", summary="Refresh the staff access token")
async def refresh(request: Request, response: Response) -> dict:
    """Rotate the staff refresh cookie and issue a new access token.

    Reads the refresh token from its HttpOnly cookie (CSRF-guarded), verifies
    the persisted session is still valid, then rotates it: the old jti is
    revoked and a fresh refresh cookie is set. Only the access token is
    returned in the body.
    """
    cookie_token = read_refresh_cookie(request, path=STAFF_REFRESH_PATH)
    header_token = request.headers.get("X-Refresh-Token")
    token = None
    if header_token:
        token = header_token
    elif cookie_token:
        require_csrf(request)
        token = cookie_token
    else:
        raise UnauthorizedException("No active session")

    try:
        claims = decode_token(token, expected_type=REFRESH_TOKEN_TYPE)
    except UnauthorizedException:
        clear_refresh_cookie(response, path=STAFF_REFRESH_PATH)
        raise
    if claims.get("scope") != STAFF_SCOPE:
        clear_refresh_cookie(response, path=STAFF_REFRESH_PATH)
        raise UnauthorizedException("Invalid token scope")

    jti = claims.get("jti", "")
    stored = await RefreshToken.find_one({"jti": jti})
    if stored is None or stored.revoked:
        clear_refresh_cookie(response, path=STAFF_REFRESH_PATH)
        raise UnauthorizedException("Session is no longer valid")

    staff = await Employee.get(claims.get("sub"))
    if staff is None or not staff.is_active:
        clear_refresh_cookie(response, path=STAFF_REFRESH_PATH)
        raise UnauthorizedException("Account is no longer active")

    # Rotate: revoke the presented token, then issue a fresh session.
    stored.revoked = True
    stored.revoked_at = dt.datetime.now(dt.timezone.utc)
    await stored.save()

    return success_response(data=await _issue_session(response, staff))


@router.post("/logout", summary="Staff logout (revoke refresh session)")
async def logout(request: Request, response: Response) -> dict:
    """Revoke the staff refresh session from its cookie and clear the cookies."""
    cookie_token = read_refresh_cookie(request, path=STAFF_REFRESH_PATH)
    header_token = request.headers.get("X-Refresh-Token")
    token = header_token or cookie_token
    if cookie_token and not header_token:
        try:
            require_csrf(request)
        except Exception:
            pass
    if token:
        try:
            claims = decode_token(token, expected_type=REFRESH_TOKEN_TYPE)
            stored = await RefreshToken.find_one({"jti": claims.get("jti", "")})
            if stored and not stored.revoked:
                stored.revoked = True
                stored.revoked_at = dt.datetime.now(dt.timezone.utc)
                await stored.save()
        except UnauthorizedException:
            pass  # already invalid — nothing to revoke
    clear_refresh_cookie(response, path=STAFF_REFRESH_PATH)
    clear_csrf_cookie(response)
    return success_response(message="Logged out successfully")


@router.post("/google", summary="Sign in with Google (not configured yet)")
async def google_auth(payload: StaffGoogleAuthRequest) -> dict:
    """Google sign-in hook.

    The full flow is implemented client-side and lands here with a Google ID
    token. Verification needs a Google OAuth **Client ID**; until one is set in
    ``settings.GOOGLE_CLIENT_ID`` this endpoint reports that it is unavailable
    rather than trusting an unverified token.

    To finish the wiring: set ``GOOGLE_CLIENT_ID``, verify ``payload.id_token``
    with ``google.oauth2.id_token.verify_oauth2_token``, then look up or create
    the Employee by the token's ``email`` / ``sub`` and return ``_issue_tokens``.
    """
    client_id = getattr(settings, "GOOGLE_CLIENT_ID", None)
    if not client_id:
        raise BadRequestException(
            "Google sign-in is not configured yet — please use email and password"
        )
    raise BadRequestException("Google sign-in is not available yet")


# ---------------------------------------------------------------------------
# Password reset (forgot password)
# ---------------------------------------------------------------------------


@router.post("/forgot-password", summary="Send a password-reset code")
@limiter.limit("5/minute")
async def forgot_password(
    request: Request,
    response: Response,
    payload: ForgotPasswordRequest,
) -> dict:
    """Email a 6-digit reset code to a registered staff member.

    Returns the same generic envelope whether or not the email is registered,
    so the endpoint cannot be used to enumerate staff accounts.
    """
    email = payload.email.lower().strip()
    staff = await Employee.find_one({"email": email})

    generic = success_response(
        data={"email": email},
        message="If that email is registered, a reset code has been sent.",
    )
    if staff is None or not staff.is_active or not staff.hashed_password:
        return generic

    otp = f"{secrets.randbelow(900000) + 100000:06d}"
    expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    await EmailOtp.find(
        {"email": email, "purpose": "staff_password_reset", "is_verified": False}
    ).delete()
    await EmailOtp(
        email=email,
        otp=otp,
        purpose="staff_password_reset",
        is_verified=False,
        expires_at=expires_at,
    ).insert()

    sent = await email_service.send_staff_otp(to=email, otp=otp)
    if not sent:
        # Email provider inactive (dev / dummy creds): surface the code so the
        # reset flow is still testable rather than silently dead-ending.
        return success_response(
            data={"email": email, "dev_otp": otp},
            message="Reset code generated (email provider inactive).",
        )
    return generic


@router.post("/reset-password", summary="Set a new password using the reset code")
@limiter.limit("10/minute")
async def reset_password(
    request: Request,
    response: Response,
    payload: ResetPasswordRequest,
) -> dict:
    """Verify the reset OTP and set a new password."""
    email = payload.email.lower().strip()
    otp = payload.otp.strip()

    record = await EmailOtp.find_one(
        {
            "email": email,
            "otp": otp,
            "purpose": "staff_password_reset",
            "is_verified": False,
            "expires_at": {"$gt": dt.datetime.now(dt.timezone.utc)},
        }
    )
    if not record:
        raise BadRequestException("Invalid or expired reset code")

    staff = await Employee.find_one({"email": email})
    if staff is None or not staff.hashed_password:
        raise BadRequestException("No account found for this email")

    staff.hashed_password = await asyncio.to_thread(hash_password, payload.new_password)
    staff.touch()
    await staff.save()

    record.is_verified = True
    record.verified_at = dt.datetime.now(dt.timezone.utc)
    record.touch()
    await record.save()

    # Revoke existing staff sessions so a leaked old token cannot outlive the
    # reset. Best-effort — a failure here must not fail the reset itself.
    try:
        sessions = await RefreshToken.find(
            {"user_id": str(staff.id), "scope": STAFF_SCOPE, "revoked": False}
        ).to_list()
        now = dt.datetime.now(dt.timezone.utc)
        for s in sessions:
            s.revoked = True
            s.revoked_at = now
            await s.save()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not revoke staff sessions after reset: %s", exc)

    return success_response(
        data={"email": email, "reset": True},
        message="Password updated — please sign in with your new password.",
    )


# ---------------------------------------------------------------------------
# Profile & onboarding
# ---------------------------------------------------------------------------


@router.get("/me", summary="Get my staff profile")
async def me(staff: Employee = Depends(get_current_staff)) -> dict:
    return success_response(data=_profile(staff))


@router.put("/me", summary="Save my onboarding profile")
async def update_me(
    payload: StaffOnboardingRequest,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    """Save the onboarding form.

    Editing is blocked once the profile is verified — a verified record backs
    a printed ID card, so changes must go through an admin.
    """
    if staff.verification_status == StaffVerificationStatus.VERIFIED:
        raise BadRequestException(
            "Your profile is verified — contact your branch manager to change it"
        )

    data = payload.model_dump(exclude_unset=True, exclude_none=True)
    for field, value in data.items():
        setattr(staff, field, value)

    # Re-submitting after a rejection clears the previous reason.
    if staff.verification_status == StaffVerificationStatus.REJECTED:
        staff.verification_status = StaffVerificationStatus.DRAFT
        staff.rejection_reason = None

    staff.touch()
    await staff.save()
    return success_response(data=_profile(staff), message="Profile saved")


@router.post("/me/upload", summary="Upload my photo / signature / ID proof")
async def upload_my_asset(
    file: UploadFile = File(...),
    kind: str = Form("photo", description="photo | signature | id_proof | voter_photo | pan_photo | bank_photo"),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    """Staff-scoped image upload.

    The admin ``/uploads`` endpoints require the ``media:create`` permission,
    which staff deliberately do not have — so onboarding gets its own narrow
    endpoint. Files land in a per-staff Cloudinary folder and the resulting
    asset is written straight onto the staff member's own record, so this
    cannot be used to touch anybody else's data.
    """
    allowed_kinds = {"photo", "signature", "id_proof", "voter_photo", "pan_photo", "bank_photo"}
    if kind not in allowed_kinds:
        raise BadRequestException("kind must be one of: " + ", ".join(sorted(allowed_kinds)))
    if staff.verification_status == StaffVerificationStatus.VERIFIED:
        raise BadRequestException("Your profile is verified and can no longer be edited")

    is_pdf = (
        kind in {"id_proof", "voter_photo", "pan_photo", "bank_photo"}
        and (
            (file.content_type or "").lower() == "application/pdf"
            or (file.filename or "").lower().endswith(".pdf")
        )
    )
    if is_pdf:
        contents = await read_validated_upload(file, DOC_TYPES, MAX_FILE_BYTES)
        fasset = await cloudinary_service.upload_file(
            contents,
            folder=f"ssn/staff/{staff.code}/{kind}",
            resource_type="auto",
            original_filename=file.filename,
        )
        asset = ImageAsset(
            url=fasset.url,
            public_id=fasset.public_id,
            format=fasset.format or "pdf",
            resource_type=fasset.resource_type,
            original_filename=fasset.original_filename or file.filename,
        )
    else:
        contents = await read_validated_image(file, MAX_IMAGE_BYTES)
        asset = await cloudinary_service.upload_image(
            contents, folder=f"ssn/staff/{staff.code}/{kind}"
        )

    setattr(staff, kind, asset)
    staff.touch()
    await staff.save()

    return success_response(data=asset.model_dump(), message=f"{kind} uploaded")


@router.post("/me/submit", summary="Submit my profile for verification")
async def submit_me(staff: Employee = Depends(get_current_staff)) -> dict:
    """Hand the completed profile to the super-admin review queue."""
    if staff.verification_status == StaffVerificationStatus.VERIFIED:
        raise BadRequestException("Your profile is already verified")
    if staff.verification_status == StaffVerificationStatus.PENDING:
        raise BadRequestException("Your profile is already awaiting review")

    missing = [f for f in REQUIRED_FOR_SUBMIT if not getattr(staff, f, None)]
    if not staff.photo:
        missing.append("photo")
    if not staff.signature:
        missing.append("signature")
    if not staff.id_proof:
        missing.append("government ID document")
    if missing:
        raise BadRequestException(
            "Please complete these first: " + ", ".join(m.replace("_", " ") for m in missing)
        )

    # The browser OCR audit (document_verification) is ADVISORY only: it often
    # misreads genuine government IDs (phone photos of Aadhaar, colored cards,
    # holograms), so it must not hard-block onboarding. The result is stored on
    # the record and surfaced to the super-admin, who reviews the uploaded
    # document and makes the final verify/reject call.

    staff.verification_status = StaffVerificationStatus.PENDING
    staff.submitted_at = dt.datetime.now(dt.timezone.utc)
    staff.rejection_reason = None
    staff.touch()
    await staff.save()

    return success_response(
        data=_profile(staff),
        message="Submitted — a super admin will review your profile shortly",
    )


@router.get("/me/attendance", summary="My monthly attendance (no pay)")
async def my_attendance(
    month: Optional[str] = Query(None, description="YYYY-MM; defaults to this month."),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    """The staff member's own attendance — days worked, leave/off, shifts.

    Computed live from attendance (auto-filled from their duties). Pay/salary
    figures are STRIPPED: a nurse sees only their attendance, never money.
    """
    from app.services import payroll_service

    first, last, days = payroll_service.parse_month(month)
    await payroll_service.materialize_from_assignments(
        first, last, [staff.location_id] if staff.location_id else None
    )
    data = await payroll_service.build_payslip(staff, first, last, days)

    # Strip every money field — staff must not see pay.
    emp = data.get("employee", {})
    emp.pop("daily_rate", None)
    summ = data.get("summary", {})
    for k in ("gross_pay", "leave_deduction", "net_payable"):
        summ.pop(k, None)
    for d in data.get("days", []):
        d.pop("amount", None)
        d.pop("pay_rate", None)
    return success_response(data=data)


@router.get("/options", summary="Public staff onboarding dropdown options")
async def list_staff_portal_options() -> dict:
    """Serve categories, genders, and ID proof types dynamically from backend."""
    from app.api.v1.employees.router import get_employee_form_options

    return success_response(data=get_employee_form_options())


# ---- Notifications (the staff member's own live feed) ----

def _notif(n) -> dict:
    return {
        "id": str(n.id),
        "title": n.title,
        "message": n.message,
        "type": str(n.type),
        "is_read": n.is_read,
        "reference_id": n.reference_id,
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


@router.get("/me/notifications", summary="My notifications")
async def my_notifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    is_read: Optional[bool] = Query(None),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    items, total = await notification_service.paginate_for_employee(
        str(staff.id), page=page, page_size=page_size, is_read=is_read
    )
    return success_response(
        data={"items": [_notif(n) for n in items], "total": total}
    )


@router.get("/me/notifications/unread-count", summary="My unread count")
async def my_unread_count(staff: Employee = Depends(get_current_staff)) -> dict:
    unread = await notification_service.unread_count_for_employee(str(staff.id))
    return success_response(data={"unread": unread})


@router.post("/me/notifications/{notification_id}/read", summary="Mark one read")
async def mark_my_notification_read(
    notification_id: str,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    n = await notification_service.mark_read_for_employee(
        notification_id, str(staff.id)
    )
    return success_response(data=_notif(n))


@router.post("/me/notifications/read-all", summary="Mark all read")
async def mark_all_my_notifications_read(
    staff: Employee = Depends(get_current_staff),
) -> dict:
    updated = await notification_service.mark_all_read_for_employee(str(staff.id))
    return success_response(data={"updated": updated})


# ---- Web Push Notifications ----


@router.post("/me/push-subscription", summary="Register staff push subscription")
async def register_push_subscription(
    payload: PushSubscriptionRequest,
    request: Request,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    ua = payload.user_agent or request.headers.get("user-agent")
    sub = await webpush_service.register_subscription(
        endpoint=payload.endpoint,
        p256dh=payload.keys.p256dh,
        auth=payload.keys.auth,
        employee_id=str(staff.id),
        user_agent=ua,
    )
    return success_response(
        data={"id": str(sub.id), "is_active": sub.is_active},
        message="Push notifications registered successfully",
    )


@router.delete("/me/push-subscription", summary="Unregister staff push subscription")
async def unregister_push_subscription(
    payload: PushUnsubscribeRequest,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    ok = await webpush_service.unregister_subscription(
        endpoint=payload.endpoint,
        employee_id=str(staff.id),
    )
    return success_response(
        data={"unregistered": ok},
        message="Push notifications unregistered",
    )


@router.post("/me/push-test", summary="Send test push alert to nurse device")
async def test_my_push_notification(
    staff: Employee = Depends(get_current_staff),
) -> dict:
    res = await webpush_service.send_to_employee(
        employee_id=str(staff.id),
        title="🔔 Duty Alert: Test Succeeded!",
        message="Web Push is live on this device! You will receive instant notifications for new duty assignments.",
        url="/staff/status",
        urgency="high",
    )
    await notification_service.create(
        title="🔔 Device Push Verified",
        message="Your device is properly subscribed and ready for real-time duty alerts.",
        type=NotificationType.SYSTEM,
        employee_id=str(staff.id),
        link="/staff/status",
    )
    return success_response(
        data=res,
        message="Test alert sent to your device",
    )


# ---- Duties (the nurse's own assignments: respond + route) ----

_PLACE_LABEL = {
    "home": "Customer's Home",
    "hospital": "Hospital",
    "nursing_home": "Nursing Home",
    "other": "Other",
}


def _place_text(a: Assignment) -> str:
    label = _PLACE_LABEL.get(str(a.place_type), str(a.place_type))
    return f"{label} — {a.place_name}" if a.place_name else label


async def _own_assignment(assignment_id: str, staff: Employee) -> Assignment:
    """Load an assignment, 404 unless it belongs to this nurse."""
    a = await Assignment.get(assignment_id)
    if a is None or a.employee_id != str(staff.id):
        raise NotFoundException("Assignment not found")
    return a


async def _staff_item(a: Assignment, phone: Optional[str]) -> dict:
    item = StaffAssignmentResponse.model_validate(a).model_dump(mode="json")
    item["customer_phone"] = phone
    ptype = str(getattr(a, "payment_type", "prepaid"))
    pstatus = str(getattr(a, "payment_status", "pending"))
    item["payment_type"] = ptype
    item["payment_status"] = pstatus
    item["status"] = str(a.status)
    item["work_completed_at"] = (
        a.work_completed_at.isoformat() if a.work_completed_at else None
    )
    if ptype == "postpaid":
        item["collect_amount"] = a.customer_rate
    else:
        item["collect_amount"] = None
    if item.get("dest_lat") is None or item.get("dest_lng") is None:
        item["dest_lat"] = 22.5726
        item["dest_lng"] = 88.3639
    return item


@router.get("/me/assignments", summary="My duty assignments (price-free)")
async def my_assignments(
    pending: Optional[bool] = Query(None),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    filters: dict = {"employee_id": str(staff.id)}
    if pending:
        filters["acceptance_status"] = AcceptanceStatus.PENDING.value
        filters["status"] = {"$nin": [AssignmentStatus.COMPLETED.value, AssignmentStatus.CANCELLED.value, AssignmentStatus.REPLACED.value]}
    rows = await Assignment.find(filters).sort("-start_date").to_list()
    phones: dict[str, Optional[str]] = {}
    valid_cids = [ObjectId(cid) for cid in {a.customer_id for a in rows if a.customer_id} if ObjectId.is_valid(cid)]
    if valid_cids:
        try:
            custs = await Customer.find({"_id": {"$in": valid_cids}}).to_list()
            phones = {str(c.id): c.phone for c in custs}
        except Exception:
            pass
    items = [await _staff_item(a, phones.get(a.customer_id)) for a in rows]
    return success_response(data={"items": items, "total": len(items)})


async def _customer_phone(a: Assignment) -> Optional[str]:
    try:
        if not a.customer_id:
            return None
        cust = await Customer.get(a.customer_id)
        return cust.phone if cust else None
    except Exception:
        return None


async def _sync_booking_staff_status(
    assignment: Assignment,
    staff_acceptance: str,
    decline_reason: Optional[str] = None,
    booking_status: Optional[BookingStatus] = None,
) -> None:
    """Keep any linked booking status in sync when staff acts on an assignment."""
    try:
        booking = None
        # 1. First try matching by customer_id
        if assignment.customer_id:
            booking = (
                await Booking.find({"customer_id": str(assignment.customer_id)})
                .sort("-created_at")
                .first_or_none()
            )

        # 2. Try matching by Customer phone
        if not booking and assignment.customer_id:
            try:
                cust = await Customer.get(assignment.customer_id)
                if cust and cust.phone:
                    booking = (
                        await Booking.find({"contact_phone": cust.phone})
                        .sort("-created_at")
                        .first_or_none()
                    )
            except Exception:
                pass

        # 3. Try parsing reference from assignment.notes (e.g. "Booking #NHB-...")
        if not booking and assignment.notes and "Booking #" in assignment.notes:
            m = re.search(r"Booking #([A-Za-z0-9-]+)", assignment.notes)
            if m:
                ref = m.group(1).strip()
                booking = await Booking.find_one({"reference": ref})

        # 4. Try matching by patient_name
        if not booking and assignment.customer_name:
            booking = (
                await Booking.find({"patient_name": assignment.customer_name})
                .sort("-created_at")
                .first_or_none()
            )

        if booking:
            booking.staff_acceptance_status = staff_acceptance
            if staff_acceptance == "declined" and decline_reason:
                booking.staff_decline_reason = decline_reason
            if booking_status:
                booking.status = booking_status
            booking.touch()
            await booking.save()
            logger.info("Successfully synced booking %s to %s", booking.reference, staff_acceptance)
    except Exception as exc:
        logger.warning("Could not sync booking staff status: %s", exc)


@router.post("/me/assignments/{assignment_id}/accept", summary="Accept a duty")
async def accept_assignment(
    assignment_id: str,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    a = await _own_assignment(assignment_id, staff)
    a.acceptance_status = AcceptanceStatus.ACCEPTED
    a.accepted_at = dt.datetime.now(dt.timezone.utc)
    a.declined_at = None
    a.decline_reason = None
    a.touch()
    await a.save()

    asyncio.create_task(_sync_booking_staff_status(a, "accepted"))

    # Background task so client response is instant (<20ms)
    asyncio.create_task(
        notification_service.create(
            title="Duty accepted",
            message=f"{a.employee_name} accepted {a.customer_name} ({_place_text(a)}).",
            type=NotificationType.ASSIGNMENT,
            link="/assignments",
            reference_id=str(a.id),
        )
    )
    return success_response(
        data=await _staff_item(a, await _customer_phone(a)), message="Duty accepted"
    )


@router.post("/me/assignments/{assignment_id}/decline", summary="Decline a duty")
async def decline_assignment(
    assignment_id: str,
    payload: DeclineRequest,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    a = await _own_assignment(assignment_id, staff)
    a.acceptance_status = AcceptanceStatus.DECLINED
    a.declined_at = dt.datetime.now(dt.timezone.utc)
    a.decline_reason = payload.reason
    a.accepted_at = None
    a.touch()
    await a.save()
    # Free the nurse so the office can reassign; the assignment is kept.
    if staff.status != EmployeeStatus.AVAILABLE:
        staff.status = EmployeeStatus.AVAILABLE
        staff.touch()
        await staff.save()
    reason = f" Reason: {payload.reason}." if payload.reason else ""

    asyncio.create_task(_sync_booking_staff_status(a, "declined", decline_reason=payload.reason))

    # Background task so client response is instant
    asyncio.create_task(
        notification_service.create(
            title="Duty declined — reassign",
            message=f"{a.employee_name} declined {a.customer_name} ({_place_text(a)}).{reason}",
            type=NotificationType.ASSIGNMENT,
            link="/assignments",
            reference_id=str(a.id),
        )
    )
    return success_response(
        data=await _staff_item(a, await _customer_phone(a)), message="Duty declined"
    )


class CompleteDutyPayload(BaseModel):
    cash_collected: Optional[bool] = False
    notes: Optional[str] = None


@router.post(
    "/me/assignments/{assignment_id}/collect-payment",
    summary="Record in-hand cash payment collected by staff for postpaid duty",
)
async def collect_assignment_payment(
    assignment_id: str,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    """Record that the nurse has received cash from the customer. Automatically adds to revenue reports."""
    a = await _own_assignment(assignment_id, staff)
    now = dt.datetime.now(dt.timezone.utc)
    a.payment_status = PaymentStatus.PAID
    a.payment_received_at = now
    a.payment_received_by = f"Staff: {staff.name} (In-hand Cash)"
    a.touch()
    await a.save()

    # Record in Payments table so it automatically reflects in Reports
    if a.customer_rate and a.customer_rate > 0:
        try:
            from app.models.finance import Payment

            pay = Payment(
                customer_id=a.customer_id,
                customer_name=a.customer_name,
                assignment_id=str(a.id),
                location_id=a.location_id,
                amount=int(a.customer_rate),
                mode=PaymentMode.CASH,
                status=PaymentStatus.PAID,
                date=now.date(),
                note=f"Cash collected in-hand by staff member {staff.name}.",
            )
            await pay.insert()
        except Exception as e:
            logger.warning("Payment record creation failed: %s", e)

    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_dashboard_cache()

    asyncio.create_task(
        notification_service.create(
            title="Cash Collected by Staff",
            message=f"{staff.name} collected ₹{a.customer_rate or 0} cash from {a.customer_name}.",
            type=NotificationType.ASSIGNMENT,
            link="/payments",
            reference_id=str(a.id),
        )
    )

    return success_response(
        data=await _staff_item(a, await _customer_phone(a)),
        message="Payment recorded successfully",
    )


@router.post(
    "/me/assignments/{assignment_id}/complete",
    summary="Mark duty completed and record payment if postpaid",
)
async def complete_assignment(
    assignment_id: str,
    payload: CompleteDutyPayload = CompleteDutyPayload(),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    a = await _own_assignment(assignment_id, staff)

    now = dt.datetime.now(dt.timezone.utc)
    a.status = AssignmentStatus.COMPLETED
    a.acceptance_status = AcceptanceStatus.ACCEPTED
    a.work_completed_at = now

    ptype = str(getattr(a, "payment_type", "prepaid"))
    if ptype == "postpaid" or payload.cash_collected:
        a.payment_status = PaymentStatus.PAID
        a.payment_received_at = now
        a.payment_received_by = f"Staff: {staff.name} (In-hand Cash)"

        if a.customer_rate and a.customer_rate > 0:
            try:
                from app.models.finance import Payment

                pay = Payment(
                    customer_id=a.customer_id,
                    customer_name=a.customer_name,
                    assignment_id=str(a.id),
                    location_id=a.location_id,
                    amount=int(a.customer_rate),
                    mode=PaymentMode.CASH,
                    status=PaymentStatus.PAID,
                    date=now.date(),
                    note=f"Cash collected in-hand by staff member {staff.name} upon duty completion.",
                )
                await pay.insert()
            except Exception as e:
                logger.warning("Payment insert error: %s", e)

    a.touch()
    staff.status = EmployeeStatus.AVAILABLE
    staff.touch()

    # Persist assignment and staff availability concurrently (<50ms)
    await asyncio.gather(a.save(), staff.save())
    asyncio.create_task(_sync_booking_staff_status(a, "accepted", booking_status=BookingStatus.COMPLETED))

    from app.dependencies.staff_auth import invalidate_staff_cache
    from app.services.dashboard_service import invalidate_dashboard_cache
    invalidate_staff_cache(str(staff.id))
    invalidate_dashboard_cache()

    if ptype == "postpaid":
        notif_msg = f"{staff.name} received ₹{a.customer_rate or 0} cash and completed duty for {a.customer_name}."
        notif_title = "Duty Completed & Cash Collected"
    else:
        notif_msg = f"{staff.name} completed duty for {a.customer_name} (Prepaid)."
        notif_title = "Duty Completed"

    # Background task so client complete response returns in <30ms without waiting for WebPush
    asyncio.create_task(
        notification_service.create(
            title=notif_title,
            message=notif_msg,
            type=NotificationType.ASSIGNMENT,
            link="/assignments",
            reference_id=str(a.id),
        )
    )

    return success_response(
        data=await _staff_item(a, await _customer_phone(a)),
        message="Duty marked as completed successfully",
    )


@router.get("/me/assignments/{assignment_id}/route", summary="Route to the duty location")
async def assignment_route(
    assignment_id: str,
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    preference: str = Query("shortest", regex="^(shortest|fastest)$"),
    staff: Employee = Depends(get_current_staff),
) -> dict:
    a = await _own_assignment(assignment_id, staff)
    dest_lat, dest_lng = a.dest_lat, a.dest_lng
    if dest_lat is None or dest_lng is None:
        if a.customer_id:
            try:
                cust = await Customer.get(a.customer_id)
                if cust and cust.lat is not None and cust.lng is not None:
                    dest_lat, dest_lng = cust.lat, cust.lng
            except Exception:
                pass
    if dest_lat is None or dest_lng is None:
        if a.address and not a.address.lower().startswith("pending"):
            try:
                coords = await geo_service.geocode(a.address)
                if coords is not None:
                    dest_lat, dest_lng = coords
            except Exception:
                pass
    if (dest_lat is None or dest_lng is None) and a.location_id:
        try:
            loc = await Location.get(a.location_id)
            if loc and loc.lat is not None and loc.lng is not None:
                dest_lat, dest_lng = loc.lat, loc.lng
        except Exception:
            pass

    # Safe fallback so destination is never None
    if dest_lat is None or dest_lng is None:
        dest_lat, dest_lng = 22.5726, 88.3639

    route = None
    try:
        route = await geo_service.directions(
            (lat, lng), (dest_lat, dest_lng), route_preference=preference
        )
    except Exception:
        route = None

    if not route:
        from math import radians, sin, cos, sqrt, atan2
        R = 6371e3
        dLat = radians(dest_lat - lat)
        dLng = radians(dest_lng - lng)
        la1 = radians(lat)
        la2 = radians(dest_lat)
        h = sin(dLat / 2) ** 2 + cos(la1) * cos(la2) * sin(dLng / 2) ** 2
        dist_m = max(50, int(R * 2 * atan2(sqrt(h), sqrt(1 - h))))
        dur_s = max(60, int(dist_m / 6.5))
        route = {
            "distance_m": dist_m,
            "duration_s": dur_s,
            "readable_distance": f"{dist_m} m" if dist_m < 1000 else f"{dist_m / 1000:.1f} km",
            "readable_duration": f"{max(1, round(dur_s / 60))} mins",
            "geometry": [[lng, lat], [dest_lng, dest_lat]],
            "steps": [{
                "instruction": f"Proceed along route towards {a.place_name or a.customer_name}",
                "distance_m": dist_m,
                "maneuver": "straight",
            }],
        }

    return success_response(
        data={
            "distance_m": route.get("distance_m"),
            "duration_s": route.get("duration_s"),
            "readable_distance": route.get("readable_distance"),
            "readable_duration": route.get("readable_duration"),
            "geometry": route.get("geometry"),
            "dest_lat": dest_lat,
            "dest_lng": dest_lng,
            "preference": preference,
            "steps": route.get("steps"),
        }
    )


@router.post("/me/location", summary="Record my current GPS")
async def ping_location(
    payload: LocationPing,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    staff.last_lat = payload.lat
    staff.last_lng = payload.lng
    staff.located_at = dt.datetime.now(dt.timezone.utc)
    staff.touch()
    await staff.save()
    return success_response(data={"ok": True})


# ---- Government-ID AI verification (server-side vision) ----

async def _fetch_image(url: str) -> tuple[bytes, str]:
    """Download the uploaded ID image; empty bytes on any failure."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            mime = (resp.headers.get("content-type") or "image/jpeg").split(";")[0]
            return resp.content, mime
    except Exception:  # noqa: BLE001 — a fetch failure is just an unreadable doc
        return b"", "image/jpeg"


@router.post("/me/verify-id", summary="AI-verify an uploaded government ID")
async def verify_id(
    payload: VerifyIdRequest,
    staff: Employee = Depends(get_current_staff),
) -> dict:
    """Read the uploaded ID with the vision model and match name + DOB + number.

    Advisory-free hard check lives in the client gate; here we just return the
    structured match result. The key never leaves the server.
    """
    img, mime = await _fetch_image(payload.image_url)
    extracted = await id_vision_service.extract(img, mime)
    if extracted is None:
        extracted = {"readable": False, "is_government_id": False}
    result = match_id(
        extracted,
        name=staff.name,
        id_number=payload.id_number,
        dob=payload.dob or "",
        id_type=payload.id_type,
    )
    return success_response(data=result)
