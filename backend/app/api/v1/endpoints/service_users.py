"""서비스 토큰으로 계정 활성 상태를 묻는 API(2026-12-21, EviCase 연동).

EviCase는 로그인한 사용자의 DocVec 계정 id를 들고 있다가 몇 분마다 이 API로
계정이 아직 쓸 수 있는지 묻고, 막히거나 지워진 계정의 세션을 끝낸다. 응답에는 id와 active만 담는다.
서비스 토큰에 users:status 권한이 있어야 하고, 개인 토큰은 유효하더라도 받지 않는다.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import enforce_user_rate_limit
from app.db.models.access_token import PersonalAccessToken
from app.db.models.user import User
from app.db.session import get_db
from app.services.access_tokens import (
    KIND_PERSONAL,
    KIND_SERVICE,
    SCOPE_USERS_STATUS,
    TokenRejected,
    authenticate_token,
)
from app.services.audit import log_audit

router = APIRouter()

MAX_STATUS_IDS = 500
_CALLS_PER_MINUTE = 60


class UserStatusRequest(BaseModel):
    ids: list[UUID] = Field(max_length=MAX_STATUS_IDS)

    @field_validator("ids")
    @classmethod
    def _unique(cls, v: list[UUID]) -> list[UUID]:
        return list(dict.fromkeys(v))


async def service_token_with_scope(
    request: Request, db: AsyncSession = Depends(get_db)
) -> tuple[User, PersonalAccessToken]:
    """서비스 토큰이고 users:status 권한이 있을 때만 통과시킨다.
    실패 사유는 상태 코드로만 구분한다."""
    auth = request.headers.get("authorization", "")
    raw = auth[7:].strip() if auth[:7].lower() == "bearer " else None
    try:
        user, token = await authenticate_token(db, raw)
    except TokenRejected:
        raise HTTPException(
            status_code=401, detail="유효한 서비스 토큰이 필요합니다.",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        ) from None
    if (token.kind or KIND_PERSONAL) != KIND_SERVICE:
        raise HTTPException(status_code=403, detail="서비스 토큰으로만 쓸 수 있습니다.")
    if SCOPE_USERS_STATUS not in (token.scopes or []):
        raise HTTPException(
            status_code=403, detail="이 토큰에는 사용자 상태 조회 권한(users:status)이 없습니다.",
        )
    return user, token


@router.post("/service/users/status")
async def user_status(
    data: UserStatusRequest,
    caller: tuple[User, PersonalAccessToken] = Depends(service_token_with_scope),
    db: AsyncSession = Depends(get_db),
):
    issuer, token = caller
    enforce_user_rate_limit(
        f"svc:{token.id}", "service_users_status", limit=_CALLS_PER_MINUTE, window_seconds=60,
    )
    rows = (await db.scalars(select(User).where(User.id.in_(data.ids)))).all()
    by_id = {str(u.id): u for u in rows}
    items = [
        {"id": str(i), "active": str(i) in by_id and by_id[str(i)].can_sign_in} for i in data.ids
    ]
    active_count = sum(1 for item in items if item["active"])
    log_audit(db, str(issuer.id), "service_token.users_status", "access_token", str(token.id),
              detail={"requested": len(items), "active": active_count})
    await db.commit()
    return {"items": items}
