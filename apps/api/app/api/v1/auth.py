"""Authentication routes"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit_event
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import ConflictError, RateLimitError, TwoFactorRequired, ValidationError
from app.core.login_guard import client_ip, login_guard, login_keys
from app.core.security import (
    verify_password,
    get_password_hash,
    create_access_token,
    create_refresh_token,
    token_version_matches,
)
from app.core.two_factor import (
    consume_recovery_code,
    generate_recovery_codes,
    generate_secret,
    hash_recovery_codes,
    provisioning_uri,
    qr_svg_data_url,
    verify_code,
)
from app.api.dependencies import get_current_user, get_demo_user
from app.models.user import User
from app.models.organization import Organization
from app.schemas.auth import (
    Token,
    LoginRequest,
    RefreshTokenRequest,
    RegisterRequest,
    ChangePasswordRequest,
    TwoFactorSetupResponse,
    TwoFactorEnableRequest,
    TwoFactorEnableResponse,
    TwoFactorDisableRequest,
)
from app.schemas.user import UserResponse

router = APIRouter()
logger = logging.getLogger("qualityagent.auth")


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _audit_failed_login(
    user: User,
    email: str,
    request: Request,
    reason: str,
) -> None:
    """Record a failed sign-in attempt in the audit trail (best effort)."""
    try:
        await write_audit_event(
            tenant_id=user.tenant_id,
            user_id=None,
            action="login_failed",
            entity_type="user",
            entity_id=user.id,
            method="POST",
            path="/api/v1/auth/login",
            status_code=status.HTTP_401_UNAUTHORIZED,
            ip_address=client_ip(request),
            user_agent=(request.headers.get("user-agent") or "")[:1000] or None,
            actor_type="anonymous",
            details={"email": email.strip().lower(), "reason": reason},
        )
    except Exception:
        logger.exception("Failed to audit a failed login attempt")


@router.post("/login", response_model=Token)
async def login(
    credentials: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Login with email and password"""
    keys = login_keys(request, credentials.email)
    retry_after = login_guard.check(keys)
    if retry_after:
        raise RateLimitError(retry_after)

    result = await db.execute(select(User).where(User.email == credentials.email))
    user = result.scalar_one_or_none()

    if not user:
        login_guard.record_failure(keys)
        raise _invalid_credentials()

    if not user.is_active:
        login_guard.record_failure(keys)
        await _audit_failed_login(user, credentials.email, request, "inactive")
        raise _invalid_credentials()

    # Demo mode: seeded demo users authenticate with the documented demo password
    is_demo_user = user.identity_id.startswith("demo-")
    password_ok = False
    if user.password_hash:
        password_ok = verify_password(credentials.password, user.password_hash)
    if not password_ok and is_demo_user and credentials.password == "demo123":
        password_ok = True

    if not password_ok:
        login_guard.record_failure(keys)
        await _audit_failed_login(user, credentials.email, request, "bad_password")
        raise _invalid_credentials()

    if user.totp_enabled:
        code = credentials.totp_code
        if not code:
            # Password was correct; ask for the second factor without counting
            # this as a failed attempt.
            raise TwoFactorRequired()
        if not verify_code(user.totp_secret, code):
            remaining = consume_recovery_code(user.totp_recovery_codes, code)
            if remaining is None:
                login_guard.record_failure(keys)
                await _audit_failed_login(user, credentials.email, request, "bad_totp")
                raise _invalid_credentials()
            # Recovery codes are single use.
            user.totp_recovery_codes = remaining
            await db.commit()

    login_guard.reset(keys)
    user.last_login_at = datetime.now(timezone.utc)

    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "role": user.role.value,
            "ver": user.token_version,
        }
    )
    refresh_token = create_refresh_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "ver": user.token_version,
        }
    )

    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/refresh", response_model=Token)
async def refresh_token(
    request: RefreshTokenRequest,
    db: AsyncSession = Depends(get_db),
):
    """Refresh access token using refresh token"""
    from app.core.security import verify_token

    payload = verify_token(request.refresh_token, "refresh")
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    user_id = payload.get("sub")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )

    if not token_version_matches(payload, user.token_version):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session revoked",
        )

    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "role": user.role.value,
            "ver": user.token_version,
        }
    )
    new_refresh_token = create_refresh_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "ver": user.token_version,
        }
    )

    return Token(
        access_token=access_token,
        refresh_token=new_refresh_token,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: User = Depends(get_current_user),
):
    """Get current user profile"""
    return current_user


def _password_matches(user: User, password: str) -> bool:
    """Password check that keeps demo accounts usable."""
    if user.password_hash and verify_password(password, user.password_hash):
        return True
    return user.identity_id.startswith("demo-") and password == "demo123"


@router.post("/2fa/setup", response_model=TwoFactorSetupResponse)
async def setup_two_factor(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Start two-factor enrolment: return a fresh secret and QR code.

    The secret is stored but 2FA stays off until the user confirms a valid
    code, so an abandoned setup can never lock anyone out.
    """
    if current_user.totp_enabled:
        raise ConflictError("אימות דו-שלבי כבר מופעל בחשבון")

    secret = generate_secret()
    current_user.totp_secret = secret
    current_user.totp_enabled = False
    current_user.totp_recovery_codes = None
    await db.commit()

    uri = provisioning_uri(secret, current_user.email)
    return TwoFactorSetupResponse(
        secret=secret,
        otpauth_uri=uri,
        qr_data_url=qr_svg_data_url(uri),
    )


@router.post("/2fa/enable", response_model=TwoFactorEnableResponse)
async def enable_two_factor(
    payload: TwoFactorEnableRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Confirm enrolment with a code and return one-time recovery codes."""
    if current_user.totp_enabled:
        raise ConflictError("אימות דו-שלבי כבר מופעל בחשבון")
    if not current_user.totp_secret:
        raise ValidationError("יש להתחיל בהגדרת האימות הדו-שלבי")

    if not verify_code(current_user.totp_secret, payload.code):
        raise ValidationError("קוד שגוי. בדוק שהשעה במכשיר מעודכנת ונסה שוב.")

    codes = generate_recovery_codes()
    current_user.totp_recovery_codes = hash_recovery_codes(codes)
    current_user.totp_enabled = True
    await db.commit()

    return TwoFactorEnableResponse(recovery_codes=codes)


@router.post("/2fa/disable")
async def disable_two_factor(
    payload: TwoFactorDisableRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Turn 2FA off. Requires the account password."""
    if not current_user.totp_enabled:
        raise ConflictError("אימות דו-שלבי אינו מופעל בחשבון")
    if not _password_matches(current_user, payload.password):
        raise ValidationError("סיסמה שגויה")

    current_user.totp_enabled = False
    current_user.totp_secret = None
    current_user.totp_recovery_codes = None
    await db.commit()

    return {"status": "disabled"}


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change the password of the authenticated user"""
    current_ok = False
    if current_user.password_hash:
        current_ok = verify_password(payload.current_password, current_user.password_hash)
    elif current_user.identity_id.startswith("demo-") and payload.current_password == "demo123":
        current_ok = True

    if not current_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    current_user.password_hash = get_password_hash(payload.new_password)
    current_user.token_version = (current_user.token_version or 0) + 1
    await db.commit()
    return {"message": "Password updated", "sessions_revoked": True}


@router.post("/logout-all")
async def logout_all(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Revoke every access and refresh token issued to this account."""
    current_user.token_version = (current_user.token_version or 0) + 1
    await db.commit()
    return {"status": "revoked"}


@router.api_route("/demo-login", methods=["GET", "POST"], response_model=Token)
async def demo_login(
    db: AsyncSession = Depends(get_db),
):
    """Demo login - returns a token for the seeded demo user.

    Enabled unless ALLOW_DEMO_LOGIN is false, so the public demo keeps working
    in production.
    """
    if not settings.ALLOW_DEMO_LOGIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo login is disabled",
        )

    user = await get_demo_user(db)
    user.last_login_at = datetime.now(timezone.utc)

    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "role": user.role.value,
            "ver": user.token_version,
        }
    )
    refresh_token = create_refresh_token(
        data={
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id),
            "ver": user.token_version,
        }
    )

    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )