"""민감정보 원문 열람 요청 API(2026-12-03).

관리자가 아닌 사용자가 문서 하나의 민감정보 원문을 보려면 사유를 적어 요청하고, 관리자가 승인하면
settings.pii_reveal_grant_hours 동안 그 문서의 원문을 본다. 요청, 승인, 반려, 회수는 모두 감사 로그와
알림으로 남는다. 실제 원문은 기존 documents/{id}/pii/.../reveal 엔드포인트가 돌려주고, 그쪽이
services.pii_reveal.ensure_can_reveal 로 승인을 확인한다.
"""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import get_current_user, require_admin
from app.api.v1.permissions import check_document_access
from app.core.config import settings
from app.db.models.document import Document
from app.db.models.notification import KIND_PII_REVEAL_DECIDED, KIND_PII_REVEAL_REQUESTED
from app.db.models.pii_reveal_request import (
    REVEAL_REQUEST_STATUSES,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REVOKED,
    PiiRevealRequest,
)
from app.db.models.user import User
from app.db.session import get_db
from app.schemas.pii_reveal import (
    PiiRevealDecision,
    PiiRevealRequestCreate,
    PiiRevealRequestList,
    PiiRevealRequestOut,
    PiiRevealStatus,
)
from app.services.audit import log_audit
from app.services.notifications import notify_async
from app.services.pii_reveal import is_active, is_admin

router = APIRouter()

ADMIN_LINK = "/pii-reveal-requests"
LIST_LIMIT = 200
STATUS_LABELS = {STATUS_APPROVED: "승인", STATUS_REJECTED: "반려", STATUS_REVOKED: "회수"}


def _document_link(document_id) -> str:
    return f"/documents/{document_id}?tab=pii"


def _document_name(doc: Document | None) -> str:
    if doc is None:
        return "삭제된 문서"
    return doc.original_filename or doc.filename or "이름 없는 문서"


async def _user_names(db: AsyncSession, user_ids) -> dict[str, str]:
    ids = {str(u) for u in user_ids if u}
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.username, User.email).where(User.id.in_(ids)))).all()
    return {str(row.id): row.username or row.email for row in rows}


async def _out(db: AsyncSession, request: PiiRevealRequest, doc: Document | None = None) -> PiiRevealRequestOut:
    doc = doc or await db.get(Document, request.document_id)
    names = await _user_names(db, [request.requester_id, request.decided_by])
    return PiiRevealRequestOut(
        id=str(request.id), document_id=str(request.document_id), document_name=_document_name(doc),
        requester_id=str(request.requester_id), requester_name=names.get(str(request.requester_id)),
        reason=request.reason, status=request.status,
        decided_by_name=names.get(str(request.decided_by)) if request.decided_by else None,
        decided_at=request.decided_at, decision_note=request.decision_note, expires_at=request.expires_at,
        created_at=request.created_at, is_active=is_active(request),
    )


async def _load_document(db: AsyncSession, document_id) -> Document:
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if doc is None:
        raise HTTPException(status_code=404, detail="문서를 찾을 수 없습니다")
    return doc


async def _latest_for(db: AsyncSession, document_id, user_id) -> PiiRevealRequest | None:
    return await db.scalar(
        select(PiiRevealRequest)
        .where(PiiRevealRequest.document_id == document_id, PiiRevealRequest.requester_id == user_id)
        .order_by(PiiRevealRequest.created_at.desc())
        .limit(1)
    )


async def _load_for_decision(db: AsyncSession, request_id, expected_status: str) -> PiiRevealRequest:
    request = await db.get(PiiRevealRequest, request_id)
    if request is None:
        raise HTTPException(status_code=404, detail="열람 요청을 찾을 수 없습니다")
    if request.status != expected_status:
        raise HTTPException(status_code=409, detail="이미 처리된 요청입니다. 목록을 새로고침해 주세요.")
    return request


async def _notify_requester(db: AsyncSession, request: PiiRevealRequest, doc: Document | None) -> None:
    label = STATUS_LABELS.get(request.status, request.status)
    body = request.decision_note
    if request.status == STATUS_APPROVED and request.expires_at is not None:
        body = (f"{settings.pii_reveal_grant_hours}시간 동안 볼 수 있습니다. " + (body or "")).strip()
    await notify_async(
        db, kind=KIND_PII_REVEAL_DECIDED, title=f"민감정보 열람 요청 {label}: {_document_name(doc)}",
        body=body, link=_document_link(request.document_id), resource_type="pii_reveal_request",
        resource_id=f"{request.id}:{request.status}", user_ids=[str(request.requester_id)], include_admins=False,
    )


@router.post("", status_code=201, response_model=PiiRevealRequestOut)
async def create_reveal_request(
    data: PiiRevealRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """문서 하나의 민감정보 원문 열람을 요청한다. 같은 문서에 대기 중인 요청이 있으면 그 요청을 돌려준다."""
    doc = await _load_document(db, data.document_id)
    await check_document_access(db, doc, current_user)

    latest = await _latest_for(db, doc.id, current_user.id)
    if latest is not None and latest.status == STATUS_PENDING:
        return await _out(db, latest, doc)

    request = PiiRevealRequest(
        document_id=doc.id, requester_id=current_user.id, reason=data.reason, status=STATUS_PENDING,
        created_at=datetime.now(timezone.utc),
    )
    db.add(request)
    await db.flush()
    log_audit(db, str(current_user.id), "pii.reveal_request", resource_type="document", resource_id=str(doc.id),
              detail={"request_id": str(request.id)})
    requester = (await _user_names(db, [current_user.id])).get(str(current_user.id), "사용자")
    await notify_async(
        db, kind=KIND_PII_REVEAL_REQUESTED, title=f"민감정보 열람 요청: {_document_name(doc)}",
        body=f"{requester}: {data.reason}", link=ADMIN_LINK, resource_type="pii_reveal_request",
        resource_id=str(request.id), user_ids=[], include_admins=True,
    )
    await db.commit()
    return await _out(db, request, doc)


@router.get("/mine", response_model=PiiRevealStatus)
async def get_my_reveal_status(
    document_id: UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """민감정보 탭이 원문 단추를 보일지, 열람 요청 단추를 보일지 정하는 데 쓴다."""
    doc = await _load_document(db, document_id)
    # 원문 열람 엔드포인트와 같은 규칙: 관리자는 컬렉션 멤버가 아니어도 본다
    if is_admin(current_user):
        return PiiRevealStatus(can_reveal=True, request=None)
    await check_document_access(db, doc, current_user)
    latest = await _latest_for(db, doc.id, current_user.id)
    if latest is None:
        return PiiRevealStatus(can_reveal=False, request=None)
    return PiiRevealStatus(can_reveal=is_active(latest), request=await _out(db, latest, doc))


@router.get("", response_model=PiiRevealRequestList)
async def list_reveal_requests(
    status: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """관리자용 목록. 최근 요청부터 보인다."""
    require_admin(current_user)
    if status is not None and status not in REVEAL_REQUEST_STATUSES:
        raise HTTPException(status_code=422, detail="알 수 없는 상태입니다")
    stmt = select(PiiRevealRequest).order_by(PiiRevealRequest.created_at.desc()).limit(LIST_LIMIT)
    if status is not None:
        stmt = stmt.where(PiiRevealRequest.status == status)
    requests = (await db.scalars(stmt)).all()
    pending_count = await db.scalar(
        select(func.count()).select_from(PiiRevealRequest).where(PiiRevealRequest.status == STATUS_PENDING)
    )
    return PiiRevealRequestList(items=[await _out(db, r) for r in requests], pending_count=pending_count or 0)


async def _decide(db: AsyncSession, request_id, data: PiiRevealDecision | None, admin: User, *,
                  approve: bool) -> PiiRevealRequestOut:
    require_admin(admin)
    request = await _load_for_decision(db, request_id, STATUS_PENDING)
    now = datetime.now(timezone.utc)
    request.status = STATUS_APPROVED if approve else STATUS_REJECTED
    request.decided_by = admin.id
    request.decided_at = now
    request.decision_note = data.note if data else None
    request.expires_at = now + timedelta(hours=settings.pii_reveal_grant_hours) if approve else None
    action = "pii.reveal_request.approve" if approve else "pii.reveal_request.reject"
    log_audit(db, str(admin.id), action, resource_type="document", resource_id=str(request.document_id),
              detail={"request_id": str(request.id), "requester_id": str(request.requester_id)})
    doc = await db.get(Document, request.document_id)
    await _notify_requester(db, request, doc)
    await db.commit()
    return await _out(db, request, doc)


@router.post("/{request_id}/approve", response_model=PiiRevealRequestOut)
async def approve_reveal_request(
    request_id: UUID,
    data: PiiRevealDecision | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _decide(db, request_id, data, current_user, approve=True)


@router.post("/{request_id}/reject", response_model=PiiRevealRequestOut)
async def reject_reveal_request(
    request_id: UUID,
    data: PiiRevealDecision | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _decide(db, request_id, data, current_user, approve=False)


@router.post("/{request_id}/revoke", response_model=PiiRevealRequestOut)
async def revoke_reveal_request(
    request_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """승인한 열람을 만료 전에 거둔다."""
    require_admin(current_user)
    request = await _load_for_decision(db, request_id, STATUS_APPROVED)
    request.status = STATUS_REVOKED
    request.expires_at = datetime.now(timezone.utc)
    log_audit(db, str(current_user.id), "pii.reveal_request.revoke", resource_type="document",
              resource_id=str(request.document_id), detail={"request_id": str(request.id)})
    doc = await db.get(Document, request.document_id)
    await _notify_requester(db, request, doc)
    await db.commit()
    return await _out(db, request, doc)
