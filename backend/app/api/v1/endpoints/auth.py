import asyncio
import hmac
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limit import enforce_rate_limit
from app.core.security import (
    create_access_token,
    create_refresh_token,
    get_password_hash,
    verify_password,
    verify_token,
)
from app.db.models.user import AUTH_SOURCE_LDAP, AUTH_SOURCE_LOCAL, User
from app.db.session import get_db
from app.api.v1.deps import ensure_session_current
from app.schemas.auth import LoginRequest, LoginResponse, TokenResponse, UserCreate, UserResponse
from app.services.audit import log_audit
from app.services.directory import get_directory_client
from app.services.directory.ldap_client import DirectoryUnavailable
from app.services.directory.provisioning import UNUSABLE_PASSWORD, DirectoryConflict, provision_login
from app.services import oidc

router = APIRouter()
_bearer = HTTPBearer()

_REFRESH_COOKIE = "refresh_token"
_REFRESH_MAX_AGE = 60 * 60 * 24 * 7


def _set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=_REFRESH_COOKIE,
        value=token,
        httponly=True,
        secure=settings.is_production,
        samesite="strict",
        max_age=_REFRESH_MAX_AGE,
    )


def session_tokens(user) -> tuple[str, str]:
    """로그인 세션의 (액세스, 리프레시) 토큰. 사용자의 세션 버전(tv)을 실어, 비밀번호를 초기화하면
    그 전에 발급한 토큰이 모두 거절되게 한다."""
    version = user.token_version or 0
    access = create_access_token({"sub": str(user.id), "email": user.email, "tv": version})
    refresh = create_refresh_token({"sub": str(user.id), "tv": version})
    return access, refresh


async def _active_admin_exists(db: AsyncSession) -> bool:
    row = await db.execute(select(User.id).where(User.role == "admin", User.is_active.is_(True)).limit(1))
    return row.scalar_one_or_none() is not None


@router.get("/options")
async def auth_options(db: AsyncSession = Depends(get_db)) -> dict:
    """로그인 화면이 회원가입 링크를 보일지 정하는 데 쓴다. 인증 없이 읽는다."""
    directory = bool(settings.ldap_enabled)
    admin_code = bool(settings.admin_signup_code) and not directory and not await _active_admin_exists(db)
    return {
        "self_signup_enabled": bool(settings.self_signup_enabled) and not directory,
        "admin_code_signup": admin_code,
        "directory_login": directory,
        "oidc_login": oidc.is_enabled(),
        "oidc_label": settings.oidc_button_label,
    }


@router.post("/register", response_model=LoginResponse, status_code=201)
async def register(
    request: UserCreate, response: Response, http_request: Request, db: AsyncSession = Depends(get_db)
):
    # Rate limit by IP and by email (per-account throttle prevents lockout when
    # one attacker floods from behind a shared proxy IP).
    enforce_rate_limit(http_request, "register", limit=5, window_seconds=60, email=request.email)
    if settings.ldap_enabled:
        # 사내 AD를 쓰면 자가 가입을 막는다. 열어 두면 아직 로그인하지 않은 직원의 이메일로 로컬 계정을
        # 먼저 만들어, 그 직원의 AD 로그인을 가로막거나 그 이름으로 행세할 수 있다.
        raise HTTPException(status_code=403, detail="사내 계정(AD)으로 로그인하세요. 별도 회원가입은 받지 않습니다.")

    # 로그인은 소문자로 먼저 찾는다. 대소문자만 다른 계정이 따로 생기지 않게 소문자로 저장하고 비교한다
    email = request.email.strip().lower()
    result = await db.execute(select(User).where(func.lower(User.email) == email).limit(1))
    if result.scalar_one_or_none():
        # Deliberately generic — a distinct "already registered" message lets
        # an attacker enumerate every registered email address.
        raise HTTPException(status_code=409, detail="Registration failed")

    # Use constant-time comparison for admin_code to prevent timing attacks.
    # Also rate-limit attempts that supply an admin_code more strictly.
    granted_admin = False
    # 관리자 코드는 첫 관리자를 만들 때만 쓴다. 활성 관리자가 있으면 코드가 맞아도 관리자로 가입시키지 않는다
    # (코드가 새어 나가도 관리자 계정을 더 만들 수 없게). 이후 관리자는 사용자 화면에서 역할을 준다.
    if bool(settings.admin_signup_code) and request.admin_code is not None and not await _active_admin_exists(db):
        # Stricter rate limit on admin code attempts (prevent brute-force)
        enforce_rate_limit(http_request, "register:admin_code", limit=3, window_seconds=300, email=request.email)
        granted_admin = hmac.compare_digest(
            request.admin_code,
            settings.admin_signup_code,
        )
    if not settings.self_signup_enabled and not granted_admin:
        # 회원가입을 끈 회사는 관리자가 계정을 발급한다. 첫 관리자만 ADMIN_SIGNUP_CODE로 가입할 수 있다.
        raise HTTPException(
            status_code=403,
            detail="이 시스템은 회원가입을 받지 않습니다. 관리자에게 계정 발급을 요청하세요.",
        )
    user = User(
        id=uuid4(),
        email=email,
        username=request.username,
        hashed_password=get_password_hash(request.password),
        role="admin" if granted_admin else "viewer",
        is_active=True,
        auth_source=AUTH_SOURCE_LOCAL,
        must_change_password=False,
        token_version=0,
    )
    db.add(user)
    await db.flush()
    log_audit(db, str(user.id), "auth.register", "user", str(user.id), ip_address=http_request.client.host)
    await db.commit()
    await db.refresh(user)

    access_token, refresh_token = session_tokens(user)
    _set_refresh_cookie(response, refresh_token)

    return LoginResponse(
        user=UserResponse.model_validate(user),
        access_token=access_token,
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    request: LoginRequest, response: Response, http_request: Request, db: AsyncSession = Depends(get_db)
):
    # Rate limit by IP and by email (per-account throttle prevents lockout when
    # one attacker floods from behind a shared proxy IP).
    login_id = request.email.strip()
    # 대소문자·공백만 바꿔 계정별 제한을 피하지 못하게 정규화한 값으로 센다(AD 잠금 정책 보호)
    enforce_rate_limit(http_request, "login", limit=5, window_seconds=60, email=login_id.lower())
    ip = http_request.client.host

    async def _fail(status: int, detail: str, reason: str | None = None, user_id: str | None = None):
        audit_detail = {"email": login_id} if user_id is None else {}
        if reason:
            audit_detail["reason"] = reason
        log_audit(db, user_id, "auth.login_failed", "user", user_id, detail=audit_detail, ip_address=ip)
        await db.commit()
        raise HTTPException(status_code=status, detail=detail)

    result = await db.execute(select(User).where(User.email == login_id.lower()))
    user = result.scalar_one_or_none() or await db.scalar(select(User).where(User.email == login_id))
    source = AUTH_SOURCE_LOCAL

    if user is not None and user.auth_source == AUTH_SOURCE_LOCAL:
        if not verify_password(request.password, user.hashed_password):
            await _fail(401, "Invalid credentials")
    elif user is None or user.auth_source == AUTH_SOURCE_LDAP:
        # 로컬 계정이 아니면 AD로 확인한다. 시스템 계정(커넥터)은 어떤 경로로도 로그인할 수 없다.
        user = await _directory_login(db, login_id, request.password, _fail)
        source = AUTH_SOURCE_LDAP
    else:
        await _fail(401, "Invalid credentials")
    if not user.can_sign_in:
        log_audit(
            db, str(user.id), "auth.login_failed", "user", str(user.id),
            detail={"reason": "disabled"}, ip_address=http_request.client.host,
        )
        await db.commit()
        raise HTTPException(status_code=401, detail="User account is disabled")

    access_token, refresh_token = session_tokens(user)
    _set_refresh_cookie(response, refresh_token)

    log_audit(
        db, str(user.id), "auth.login", "user", str(user.id),
        detail={"source": source} if source != AUTH_SOURCE_LOCAL else None, ip_address=ip,
    )
    await db.commit()
    await db.refresh(user)

    return LoginResponse(
        user=UserResponse.model_validate(user),
        access_token=access_token,
    )


async def _directory_login(db: AsyncSession, login_id: str, password: str, fail) -> User:
    """AD로 자격 증명을 확인하고 계정을 만들거나 갱신한다. 실패는 fail()이 감사 후 예외로 바꾼다."""
    client = get_directory_client()
    if client is None:
        await fail(401, "Invalid credentials")
    try:
        duser = await asyncio.to_thread(client.authenticate, login_id, password)
        groups = await asyncio.to_thread(client.user_groups, duser.dn) if duser else []
    except DirectoryUnavailable:
        await fail(503, "사내 계정 서버에 연결할 수 없습니다. 잠시 후 다시 시도하세요.", reason="directory_unavailable")
    if duser is None:
        await fail(401, "Invalid credentials")
    try:
        return await db.run_sync(lambda s: provision_login(s, duser, groups, settings.ldap_admin_group_dn))
    except DirectoryConflict:
        await db.rollback()
        await fail(409, "같은 이메일을 쓰는 로컬 계정이 있습니다. 관리자에게 문의하세요.", reason="email_conflict")


class OidcExchangeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=200)


def _oidc_redis():
    from app.core.rate_limit import _get_client

    return _get_client()


def _oidc_return(fragment: str) -> RedirectResponse:
    return RedirectResponse(f"{settings.oidc_post_login_path}#{fragment}", status_code=302)


async def _oidc_user(db: AsyncSession, identity: oidc.OidcIdentity) -> User:
    """통합 로그인 계정을 찾거나 만든다. 이메일이 같은 다른 출처의 계정과는 합치지 않는다."""
    user = await db.scalar(select(User).where(User.external_id == identity.external_id))
    if user is None:
        if await db.scalar(select(User.id).where(func.lower(User.email) == identity.email.lower())):
            raise oidc.OidcError("email_conflict")
        user = User(
            id=uuid4(), email=identity.email, username=identity.name, hashed_password=UNUSABLE_PASSWORD,
            role="admin" if identity.is_admin else "viewer",
            auth_source=oidc.AUTH_SOURCE_OIDC, external_id=identity.external_id,
        )
        db.add(user)
        await db.flush()
        return user
    if settings.oidc_admin_claim and settings.oidc_admin_value:
        # 관리자 여부는 로그인 서버의 클레임을 따른다. 다른 역할(editor 등)은 화면에서 정한 대로 둔다
        if identity.is_admin:
            user.role = "admin"
        elif user.role == "admin":
            user.role = "viewer"
    return user


@router.get("/oidc/login")
async def oidc_login(http_request: Request):
    """통합 로그인 서버로 보낸다(전체 점검 2-6)."""
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    enforce_rate_limit(http_request, "oidc_login", limit=20, window_seconds=60)

    def _begin() -> str:
        with oidc.http_client() as client:
            return oidc.begin_login(_oidc_redis(), client)

    try:
        return RedirectResponse(await asyncio.to_thread(_begin), status_code=302)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="통합 로그인 서버에 연결할 수 없습니다. 잠시 후 다시 시도하세요.") from exc


@router.get("/oidc/callback")
async def oidc_callback(
    http_request: Request, code: str = "", state: str = "", error: str = "",
    db: AsyncSession = Depends(get_db),
):
    """로그인 서버가 돌려보내는 곳. 성공하면 일회용 코드를, 실패하면 실패 표시만 화면에 넘긴다."""
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    enforce_rate_limit(http_request, "oidc_callback", limit=20, window_seconds=60)
    ip = http_request.client.host

    async def _fail(reason: str, user_id: str | None = None) -> RedirectResponse:
        await db.rollback()
        log_audit(db, user_id, "auth.login_failed", "user", user_id,
                  detail={"source": oidc.AUTH_SOURCE_OIDC, "reason": reason[:200]}, ip_address=ip)
        await db.commit()
        return _oidc_return("sso_error=1")

    if error or not code:
        return await _fail(f"provider_error:{error}" if error else "missing_code")

    def _complete() -> oidc.OidcIdentity:
        with oidc.http_client() as client:
            return oidc.complete_login(_oidc_redis(), client, state, code)

    try:
        identity = await asyncio.to_thread(_complete)
        user = await _oidc_user(db, identity)
    except oidc.OidcError as exc:
        return await _fail(str(exc))
    except Exception as exc:
        return await _fail(f"unexpected:{type(exc).__name__}")
    if not user.is_active:
        return await _fail("disabled", str(user.id))

    log_audit(db, str(user.id), "auth.login", "user", str(user.id),
              detail={"source": oidc.AUTH_SOURCE_OIDC}, ip_address=ip)
    await db.commit()
    return _oidc_return(f"sso={oidc.issue_exchange_code(_oidc_redis(), str(user.id))}")


@router.post("/oidc/exchange", response_model=LoginResponse)
async def oidc_exchange(
    body: OidcExchangeRequest, response: Response, http_request: Request, db: AsyncSession = Depends(get_db),
):
    """화면이 일회용 코드를 로그인 응답으로 바꾼다. 코드는 한 번만, 60초 안에만 쓸 수 있다."""
    enforce_rate_limit(http_request, "oidc_exchange", limit=10, window_seconds=60)
    user_id = await asyncio.to_thread(oidc.redeem_exchange_code, _oidc_redis(), body.code)
    user = await db.get(User, user_id) if user_id else None
    if user is None or not user.is_active or user.auth_source != oidc.AUTH_SOURCE_OIDC:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    access_token, refresh_token = session_tokens(user)
    _set_refresh_cookie(response, refresh_token)
    return LoginResponse(user=UserResponse.model_validate(user), access_token=access_token)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(request: Request, db: AsyncSession = Depends(get_db)):
    enforce_rate_limit(request, "refresh", limit=30, window_seconds=60)

    token = request.cookies.get(_REFRESH_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")

    payload = verify_token(token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    user = await db.scalar(select(User).where(User.id == payload.get("sub")))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    ensure_session_current(payload, user)

    access_token = create_access_token(
        {"sub": payload.get("sub"), "email": user.email, "tv": user.token_version or 0}
    )
    return TokenResponse(access_token=access_token)


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(_REFRESH_COOKIE)
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserResponse)
async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
):
    payload = verify_token(credentials.credentials)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid token")
    # Reject refresh tokens used as bearer auth. Accept tokens without type
    # (legacy) for backward compatibility with already-issued tokens.
    if payload.get("type") == "refresh":
        raise HTTPException(status_code=401, detail="Invalid token")

    result = await db.execute(select(User).where(User.id == payload.get("sub")))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=401, detail="User account is disabled")
    ensure_session_current(payload, user)

    return user
