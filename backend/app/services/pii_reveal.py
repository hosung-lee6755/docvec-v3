"""민감정보 원문을 누가 볼 수 있는지 판정한다(2026-12-03).

관리자는 언제든 본다. 그 밖의 사용자는 문서를 볼 권한이 있고, 그 문서에 대해 관리자가 승인한 열람 요청이
아직 만료나 회수 전일 때만 본다. 승인 뒤에 문서 권한을 잃으면 승인이 남아 있어도 보지 못한다.
"""
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.pii_reveal_request import STATUS_APPROVED, PiiRevealRequest

NO_GRANT_DETAIL = "민감정보 원문은 관리자 승인을 받은 뒤에 볼 수 있습니다. 민감정보 탭에서 열람을 요청하세요."


def is_admin(user) -> bool:
    return getattr(user, "role", None) == "admin"


def is_active(request: PiiRevealRequest, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return request.status == STATUS_APPROVED and request.expires_at is not None and request.expires_at > now


async def active_grant(db: AsyncSession, document_id, user_id) -> PiiRevealRequest | None:
    now = datetime.now(timezone.utc)
    return await db.scalar(
        select(PiiRevealRequest)
        .where(
            PiiRevealRequest.document_id == document_id,
            PiiRevealRequest.requester_id == user_id,
            PiiRevealRequest.status == STATUS_APPROVED,
            PiiRevealRequest.expires_at > now,
        )
        .order_by(PiiRevealRequest.expires_at.desc())
        .limit(1)
    )


async def ensure_can_reveal(db: AsyncSession, doc, user) -> PiiRevealRequest | None:
    """원문을 볼 수 없으면 403. 관리자는 None, 승인으로 보는 사용자는 그 승인 요청을 돌려준다."""
    if is_admin(user):
        return None
    from app.api.v1.permissions import check_document_access

    await check_document_access(db, doc, user)
    grant = await active_grant(db, doc.id, user.id)
    if grant is None:
        raise HTTPException(status_code=403, detail=NO_GRANT_DETAIL)
    return grant
