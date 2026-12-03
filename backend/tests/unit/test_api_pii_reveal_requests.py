"""민감정보 원문 열람 요청(2026-12-03): 관리자가 아닌 사용자는 요청하고 승인받은 동안만 원문을 본다."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.api.v1.endpoints import pii_reveal_requests as api
from app.api.v1.endpoints.documents import structure as st
from app.core import crypto
from app.db.models.audit_log import AuditLog
from app.db.models.notification import KIND_PII_REVEAL_DECIDED, KIND_PII_REVEAL_REQUESTED, Notification
from app.db.models.pii_detection import PiiDetection
from app.db.models.pii_reveal_request import PiiRevealRequest
from app.schemas.pii_reveal import PiiRevealDecision, PiiRevealRequestCreate
from tests.unit._docs_api_support import doc_with_run, owner_user, stranger_user
from tests.unit._docs_api_support import db_session  # noqa: F401
from tests.unit.api_pg_helpers import make_user

pytestmark = pytest.mark.asyncio

REASON = "검토 대기 문서의 전화번호가 실제 번호인지 확인해야 합니다"


async def _pii(db, doc, run, original: str = "010-1234-5678") -> PiiDetection:
    detection = PiiDetection(
        id=uuid4(), run_id=run.id, document_id=doc.id, entity_type="PHONE", action="MASK",
        masked_value="010-****-****", created_at=datetime.now(timezone.utc),
        original_encrypted=crypto.encrypt_secret(original),
    )
    db.add(detection)
    await db.flush()
    return detection


async def _request(db, doc, user, reason: str = REASON):
    return await api.create_reveal_request(
        PiiRevealRequestCreate(document_id=doc.id, reason=reason), db=db, current_user=user,
    )


async def _notified(db, kind: str) -> list[Notification]:
    return (await db.scalars(select(Notification).where(Notification.kind == kind))).all()


async def _http_status(awaitable) -> int:
    with pytest.raises(HTTPException) as exc_info:
        await awaitable
    return exc_info.value.status_code


# --- 요청 ---------------------------------------------------------------------------

async def test_request_needs_document_access_and_notifies_admins(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, _ = await doc_with_run(db_session, "pr-create")

    out = await _request(db_session, doc, owner_user())

    assert out.status == "pending" and out.reason == REASON and out.document_id == str(doc.id)
    notes = await _notified(db_session, KIND_PII_REVEAL_REQUESTED)
    recipients = {str(n.user_id) for n in notes}
    assert str(admin.id) in recipients and owner_user().id not in recipients
    assert {n.link for n in notes} == {"/pii-reveal-requests"}
    actions = {log.action for log in (await db_session.scalars(select(AuditLog))).all()}
    assert "pii.reveal_request" in actions
    assert await _http_status(_request(db_session, doc, stranger_user())) == 403


async def test_request_reuses_the_pending_one(db_session):  # noqa: F811
    doc, _ = await doc_with_run(db_session, "pr-dedupe")

    first = await _request(db_session, doc, owner_user())
    second = await _request(db_session, doc, owner_user(), reason="다시 한 번 요청합니다 확인 부탁드립니다")

    assert first.id == second.id
    rows = (await db_session.scalars(select(PiiRevealRequest))).all()
    assert len(rows) == 1


async def test_request_requires_a_meaningful_reason():
    with pytest.raises(ValidationError):
        PiiRevealRequestCreate(document_id=uuid4(), reason="   ")


# --- 결정과 열람 -----------------------------------------------------------------------

async def test_approved_request_lets_the_requester_reveal_until_it_expires(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, run = await doc_with_run(db_session, "pr-approve")
    detection = await _pii(db_session, doc, run)
    requester = owner_user()
    assert await _http_status(st.reveal_pii_detection(doc.id, detection.id, db_session, requester)) == 403

    req = await _request(db_session, doc, requester)
    decided = await api.approve_reveal_request(req.id, PiiRevealDecision(note="확인 후 바로 닫아 주세요"),
                                               db=db_session, current_user=admin)

    assert decided.status == "approved" and decided.decided_by_name == admin.username
    assert timedelta(hours=23) < decided.expires_at - datetime.now(timezone.utc) <= timedelta(hours=24)
    assert (await st.reveal_pii_detection(doc.id, detection.id, db_session, requester)) == {"value": "010-1234-5678"}
    assert (await st.reveal_all_pii_detections(doc.id, db_session, requester))["values"] == {
        str(detection.id): "010-1234-5678"
    }
    decided_notes = await _notified(db_session, KIND_PII_REVEAL_DECIDED)
    assert [str(n.user_id) for n in decided_notes] == [str(requester.id)]

    row = await db_session.get(PiiRevealRequest, req.id)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db_session.flush()
    assert await _http_status(st.reveal_pii_detection(doc.id, detection.id, db_session, requester)) == 403


async def test_grant_covers_only_its_document(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, _ = await doc_with_run(db_session, "pr-scope-a")
    other, other_run = await doc_with_run(db_session, "pr-scope-b")
    other_detection = await _pii(db_session, other, other_run)

    req = await _request(db_session, doc, owner_user())
    await api.approve_reveal_request(req.id, None, db=db_session, current_user=admin)

    status = await _http_status(st.reveal_pii_detection(other.id, other_detection.id, db_session, owner_user()))
    assert status == 403


async def test_grant_does_not_outlive_document_access(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "pr-lost-access")
    detection = await _pii(db_session, doc, run)
    outsider = await make_user(db_session, role="viewer")
    db_session.add(PiiRevealRequest(
        id=uuid4(), document_id=doc.id, requester_id=outsider.id, reason=REASON, status="approved",
        decided_at=datetime.now(timezone.utc), expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        created_at=datetime.now(timezone.utc),
    ))
    await db_session.flush()

    assert await _http_status(st.reveal_pii_detection(doc.id, detection.id, db_session, outsider)) == 403


async def test_reject_and_revoke_close_access(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, run = await doc_with_run(db_session, "pr-reject")
    detection = await _pii(db_session, doc, run)

    rejected = await _request(db_session, doc, owner_user())
    out = await api.reject_reveal_request(rejected.id, PiiRevealDecision(note="업무 사유가 부족합니다"),
                                         db=db_session, current_user=admin)
    assert out.status == "rejected" and out.decision_note == "업무 사유가 부족합니다"
    assert await _http_status(st.reveal_pii_detection(doc.id, detection.id, db_session, owner_user())) == 403

    approved = await _request(db_session, doc, owner_user())
    assert approved.id != rejected.id
    await api.approve_reveal_request(approved.id, None, db=db_session, current_user=admin)
    revoked = await api.revoke_reveal_request(approved.id, db=db_session, current_user=admin)

    assert revoked.status == "revoked"
    assert await _http_status(st.reveal_pii_detection(doc.id, detection.id, db_session, owner_user())) == 403


async def test_only_admins_decide_and_only_pending_requests(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, _ = await doc_with_run(db_session, "pr-guard")
    req = await _request(db_session, doc, owner_user())

    assert await _http_status(api.approve_reveal_request(req.id, None, db=db_session, current_user=owner_user())) == 403
    assert await _http_status(api.revoke_reveal_request(req.id, db=db_session, current_user=admin)) == 409
    await api.reject_reveal_request(req.id, None, db=db_session, current_user=admin)
    assert await _http_status(api.approve_reveal_request(req.id, None, db=db_session, current_user=admin)) == 409
    assert await _http_status(api.approve_reveal_request(uuid4(), None, db=db_session, current_user=admin)) == 404


# --- 조회 ---------------------------------------------------------------------------

async def test_my_status_reports_whether_reveal_is_open(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, _ = await doc_with_run(db_session, "pr-status")

    empty = await api.get_my_reveal_status(doc.id, db=db_session, current_user=owner_user())
    assert empty.can_reveal is False and empty.request is None

    req = await _request(db_session, doc, owner_user())
    pending = await api.get_my_reveal_status(doc.id, db=db_session, current_user=owner_user())
    assert pending.can_reveal is False and pending.request.status == "pending"

    await api.approve_reveal_request(req.id, None, db=db_session, current_user=admin)
    opened = await api.get_my_reveal_status(doc.id, db=db_session, current_user=owner_user())
    assert opened.can_reveal is True and opened.request.status == "approved"

    as_admin = await api.get_my_reveal_status(doc.id, db=db_session, current_user=admin)
    assert as_admin.can_reveal is True and as_admin.request is None


async def test_admin_list_filters_by_status_and_names_people(db_session):  # noqa: F811
    admin = await make_user(db_session, role="admin")
    doc, _ = await doc_with_run(db_session, "pr-list", original_filename="인사기록.pdf")
    other, _ = await doc_with_run(db_session, "pr-list-2")
    pending = await _request(db_session, doc, owner_user())
    done = await _request(db_session, other, owner_user())
    await api.reject_reveal_request(done.id, None, db=db_session, current_user=admin)

    listed = await api.list_reveal_requests(status="pending", db=db_session, current_user=admin)

    assert [item.id for item in listed.items] == [pending.id]
    assert listed.items[0].document_name == "인사기록.pdf" and listed.items[0].requester_name == "owner"
    assert listed.pending_count == 1
    everything = await api.list_reveal_requests(status=None, db=db_session, current_user=admin)
    assert {item.id for item in everything.items} == {pending.id, done.id}
    assert await _http_status(api.list_reveal_requests(status=None, db=db_session, current_user=owner_user())) == 403
