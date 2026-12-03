"""documents/structure.py 엔드포인트(정제/사전/PII/잡/콘텐츠/표) — 실제 Postgres(db_session)."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select

from app.api.v1.endpoints.documents import structure as st
from app.core import crypto
from app.db.models.audit_log import AuditLog
from app.db.models.cleaning_rule import CleaningChange, CleaningRule
from app.db.models.dictionary_application import DictionaryApplication
from app.db.models.pii_detection import PiiDetection
from app.db.models.processing_job import ProcessingJob
from tests.unit._docs_api_support import (
    add_doc,
    add_step,
    admin_user,
    assert_http_error,
    doc_with_run,
    owner_user,
    stranger_user,
)
from tests.unit._docs_api_support import db_session  # noqa: F401


# ------------------------------------------------- _resolve_cleaning_rule_name
def test_rule_name_prefers_custom_rule_then_builtin_label_then_raw_key():
    assert st._resolve_cleaning_rule_name("내 규칙", "builtin:quotes") == "내 규칙"
    assert st._resolve_cleaning_rule_name(None, "builtin:quotes") == "따옴표 정규화"
    assert st._resolve_cleaning_rule_name(None, "custom:unknown") == "custom:unknown"
    assert st._resolve_cleaning_rule_name(None, None) is None


# -------------------------------------------------------- cleaning-changes
async def _change(db, doc, run, step, created_at, **fields) -> CleaningChange:
    change = CleaningChange(id=uuid4(), run_id=run.id, step_id=step.id, document_id=doc.id, created_at=created_at, **fields)
    db.add(change)
    await db.flush()
    return change


async def test_cleaning_changes_resolve_names_and_aggregate_counts(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-clean")
    step = await add_step(db_session, run)
    rule = CleaningRule(id=uuid4(), rule_name="전화번호 정리", rule_type="REGEX_REPLACE")
    db_session.add(rule)
    await db_session.flush()
    now = datetime.utcnow()
    await _change(db_session, doc, run, step, now, rule_id=rule.id, rule_key=None, change_count=3)
    await _change(db_session, doc, run, step, now + timedelta(seconds=1), rule_key="builtin:whitespace", change_count=2)
    await _change(db_session, doc, run, step, now + timedelta(seconds=2), rule_key="builtin:whitespace", change_count=5)

    result = await st.list_cleaning_changes(doc.id, db_session, owner_user())

    assert [c["rule_name"] for c in result["changes"]] == ["전화번호 정리", "공백·빈 줄 정리", "공백·빈 줄 정리"]
    assert result["total_changes"] == 10
    assert result["distinct_rule_count"] == 2  # (rule_id,key) 쌍 기준 중복 제거
    assert result["run_id"] == str(run.id)


async def test_cleaning_changes_empty_without_run_404_and_403(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-clean-empty")

    result = await st.list_cleaning_changes(doc.id, db_session, owner_user())

    assert (result["changes"], result["total_changes"], result["distinct_rule_count"], result["run_id"]) == ([], 0, 0, None)
    await assert_http_error(st.list_cleaning_changes(uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.list_cleaning_changes(doc.id, db_session, stranger_user()), 403)


# ------------------------------------------------- dictionary-applications
async def _application(db, doc, run, step, created_at, reverted=False) -> DictionaryApplication:
    app_row = DictionaryApplication(
        id=uuid4(), run_id=run.id, step_id=step.id, document_id=doc.id, dictionary_type="SYNONYM",
        dictionary_version=1, original_text="AI", normalized_text="인공지능", reverted=reverted, created_at=created_at,
    )
    db.add(app_row)
    await db.flush()
    return app_row


async def test_dictionary_applications_count_pending_reverts(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-dict")
    step = await add_step(db_session, run)
    now = datetime.utcnow()
    first = await _application(db_session, doc, run, step, now, reverted=True)
    second = await _application(db_session, doc, run, step, now + timedelta(seconds=1))

    result = await st.list_dictionary_applications(doc.id, db_session, owner_user())

    assert [a.id for a in result["applications"]] == [first.id, second.id]
    assert result["pending_revert_count"] == 1


async def test_dictionary_applications_empty_404_403(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-dict-empty")

    result = await st.list_dictionary_applications(doc.id, db_session, owner_user())

    assert result["applications"] == [] and result["pending_revert_count"] == 0
    await assert_http_error(st.list_dictionary_applications(uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.list_dictionary_applications(doc.id, db_session, stranger_user()), 403)


async def _entry(db, term="인공지능"):
    from app.db.models.dictionary_entry import DictionaryEntry
    from tests.unit._docs_api_support import OWNER_ID

    entry = DictionaryEntry(id=uuid4(), entry_type="synonym", term=term, created_by=OWNER_ID)
    db.add(entry)
    await db.flush()
    return entry


async def test_dictionary_applications_carry_entry_term_context_and_exclusions(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-dict-ctx")
    step = await add_step(db_session, run)
    entry = await _entry(db_session)
    app_row = await _application(db_session, doc, run, step, datetime.utcnow())
    app_row.entry_id, app_row.context_before, app_row.context_after = entry.id, "생성형 ", " 도입 계획"
    await db_session.flush()
    await st.exclude_dictionary_entry(doc.id, entry.id, db_session, owner_user())

    result = await st.list_dictionary_applications(doc.id, db_session, owner_user())

    [item] = result["applications"]
    assert (item.entry_term, item.context_before, item.context_after) == ("인공지능", "생성형 ", " 도입 계획")
    assert result["excluded_entry_ids"] == [str(entry.id)]


async def test_dictionary_exclusions_add_list_remove_and_audit(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-excl")
    entry = await _entry(db_session, "불용어")

    await st.exclude_dictionary_entry(doc.id, entry.id, db_session, owner_user())
    await st.exclude_dictionary_entry(doc.id, entry.id, db_session, owner_user())  # 두 번 꺼도 하나만 남는다
    listed = await st.list_dictionary_exclusions(doc.id, db_session, owner_user())
    assert [(e["entry_id"], e["term"]) for e in listed["entries"]] == [(str(entry.id), "불용어")]

    await st.include_dictionary_entry(doc.id, entry.id, db_session, owner_user())
    assert (await st.list_dictionary_exclusions(doc.id, db_session, owner_user()))["entries"] == []
    actions = (await db_session.scalars(
        select(AuditLog.action).where(AuditLog.resource_id == str(doc.id)).order_by(AuditLog.created_at)
    )).all()
    assert actions == ["document.dictionary_exclude", "document.dictionary_include"]


async def test_dictionary_exclusions_need_editor_access_and_a_real_entry(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-excl-g")
    entry = await _entry(db_session)

    await assert_http_error(st.exclude_dictionary_entry(doc.id, entry.id, db_session, stranger_user()), 403)
    await assert_http_error(st.list_dictionary_exclusions(doc.id, db_session, stranger_user()), 403)
    await assert_http_error(st.exclude_dictionary_entry(doc.id, uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.include_dictionary_entry(uuid4(), entry.id, db_session, owner_user()), 404)


async def test_revert_dictionary_application_marks_reverted(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-revert")
    app_row = await _application(db_session, doc, run, await add_step(db_session, run), datetime.utcnow())

    result = await st.revert_dictionary_application(doc.id, app_row.id, db_session, owner_user())

    assert result.reverted is True


async def test_revert_dictionary_application_404_403_and_other_document(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-revert-g1")
    other = await add_doc(db_session, "s-revert-g2")
    app_row = await _application(db_session, doc, run, await add_step(db_session, run), datetime.utcnow())

    await assert_http_error(st.revert_dictionary_application(uuid4(), app_row.id, db_session, owner_user()), 404)
    await assert_http_error(st.revert_dictionary_application(doc.id, app_row.id, db_session, stranger_user()), 403)
    # 다른 문서의 id로는 이 문서의 적용 이력을 되돌릴 수 없다
    await assert_http_error(st.revert_dictionary_application(other.id, app_row.id, db_session, owner_user()), 404)
    assert app_row.reverted is False


# ------------------------------------------------------------------- pii
async def _pii(db, doc, run, created_at=None, original: str | None = None) -> PiiDetection:
    detection = PiiDetection(
        id=uuid4(), run_id=run.id, document_id=doc.id, entity_type="PHONE", action="MASK",
        masked_value="010-****-****", created_at=created_at or datetime.utcnow(),
        original_encrypted=crypto.encrypt_secret(original) if original else None,
    )
    db.add(detection)
    await db.flush()
    return detection


async def test_pii_list_empty_404_403(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-pii-empty")

    assert (await st.list_pii_detections(doc.id, db_session, owner_user()))["detections"] == []
    await assert_http_error(st.list_pii_detections(uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.list_pii_detections(doc.id, db_session, stranger_user()), 403)


async def test_pii_list_returns_detections_in_creation_order(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-list")
    now = datetime.utcnow()
    late = await _pii(db_session, doc, run, now + timedelta(seconds=5))
    early = await _pii(db_session, doc, run, now)

    result = await st.list_pii_detections(doc.id, db_session, owner_user())

    assert [d.id for d in result["detections"]] == [early.id, late.id]


async def test_pii_approve_then_reject_flips_review_state(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-review")
    detection = await _pii(db_session, doc, run)
    user = owner_user()

    approved = await st.approve_pii_detection(doc.id, detection.id, db_session, user)
    assert (str(approved["approved_by"]), approved["rejected"]) == (str(user.id), False)
    assert approved["approved_at"] is not None
    # 이미 가린 값을 적용으로 확정했으므로 다시 처리하지 않는다
    assert (approved["reflect_run_id"], approved["reflect_error"]) == (None, None)

    rejected = await st.reject_pii_detection(doc.id, detection.id, db_session, user)
    assert (rejected["rejected"], rejected["approved_by"], rejected["approved_at"]) == (True, None, None)
    # 가림이 풀리므로 반영을 시도한다. 이 테스트 워크플로우에는 pii_detect 블록이 없어 이유만 돌려준다
    assert rejected["reflect_run_id"] is None and rejected["reflect_error"]


async def test_pii_decision_that_changes_masking_starts_a_reflect_reprocess(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reflect")
    first, second = await _pii(db_session, doc, run), await _pii(db_session, doc, run)
    user = owner_user()
    calls = []

    async def fake_reflect(db, target):
        calls.append(str(target.id))
        return "new-run", None

    with patch.object(st.pii_decision, "reflect_decisions", fake_reflect):
        approved = await st.approve_all_pii_detections(doc.id, db_session, user)
        rejected = await st.reject_all_pii_detections(
            doc.id, db_session, user, st.PiiBulkReviewRequest(detection_ids=[first.id]),
        )
        approved_again = await st.approve_pii_detection(doc.id, first.id, db_session, user)

    # 적용 확정은 가림 여부가 그대로라 반영하지 않고, 가림을 풀거나 되돌릴 때만 반영한다
    assert approved["reflect_run_id"] is None and approved["reflecting"] is False
    assert (rejected["reflect_run_id"], rejected["reflecting"]) == ("new-run", True)
    assert approved_again["reflect_run_id"] == "new-run"
    assert calls == [str(doc.id), str(doc.id)]
    assert second.rejected is False


async def test_pii_decision_applies_to_every_detection_of_the_same_value(db_session):  # noqa: F811
    """재처리 때 결정은 값으로 이어지고 섞이면 가리는 쪽을 따른다. 한 곳만 바꾸면 반영 뒤 다시 가려지므로
    같은 값은 함께 바꾼다(2026-12-03 실측: 같은 이름 세 곳 가운데 한 곳만 적용 안 함 → 다시 가려짐)."""
    doc, run = await doc_with_run(db_session, "s-pii-same-value")
    first = await _pii(db_session, doc, run, original="홍길동")
    again = await _pii(db_session, doc, run, original="홍길동")
    other = await _pii(db_session, doc, run, original="김철수")
    user = owner_user()

    with patch.object(st.pii_decision, "reflect_decisions", AsyncMock(return_value=("r", None))):
        await st.reject_pii_detection(doc.id, first.id, db_session, user)
        assert (first.rejected, again.rejected, other.rejected) == (True, True, False)

        await st.approve_all_pii_detections(
            doc.id, db_session, user, st.PiiBulkReviewRequest(detection_ids=[again.id]),
        )
    assert (first.rejected, again.rejected, other.rejected) == (False, False, False)
    assert first.approved_by is not None and other.approved_by is None


async def test_pii_decisions_wait_while_a_reflect_run_is_in_flight(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reflecting")
    detection = await _pii(db_session, doc, run)
    run.status = "RUNNING"
    await db_session.flush()

    listed = await st.list_pii_detections(doc.id, db_session, owner_user())

    assert (listed["reflecting"], listed["can_decide"]) == (True, True)
    for call in (
        st.reject_pii_detection(doc.id, detection.id, db_session, owner_user()),
        st.reject_all_pii_detections(doc.id, db_session, owner_user()),
    ):
        err = await assert_http_error(call, 409)
        assert "반영" in err.detail
    assert detection.rejected is False


async def test_pii_approve_reject_guards(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-guard")
    other = await add_doc(db_session, "s-pii-guard-other")
    detection = await _pii(db_session, doc, run)

    for endpoint in (st.approve_pii_detection, st.reject_pii_detection):
        await assert_http_error(endpoint(uuid4(), detection.id, db_session, owner_user()), 404)
        await assert_http_error(endpoint(doc.id, uuid4(), db_session, owner_user()), 404)
        await assert_http_error(endpoint(other.id, detection.id, db_session, owner_user()), 404)
        await assert_http_error(endpoint(doc.id, detection.id, db_session, stranger_user()), 403)


async def test_pii_reveal_decrypts_and_writes_audit_log(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reveal")
    detection = await _pii(db_session, doc, run, original="010-1234-5678")

    result = await st.reveal_pii_detection(doc.id, detection.id, db_session, admin_user())

    assert result == {"value": "010-1234-5678"}
    logs = (await db_session.scalars(select(AuditLog).where(AuditLog.action == "pii.reveal"))).all()
    assert [log.resource_id for log in logs] == [str(detection.id)]


async def test_pii_reveal_requires_admin_and_existing_original(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reveal-g")
    other = await add_doc(db_session, "s-pii-reveal-g2")
    with_secret = await _pii(db_session, doc, run, original="비밀")
    without_secret = await _pii(db_session, doc, run)

    # 문서 소유자(viewer)라도 관리자가 아니고 승인받은 열람 요청이 없으면 거부한다(2026-12-03 열람 요청 도입)
    await assert_http_error(st.reveal_pii_detection(doc.id, with_secret.id, db_session, owner_user()), 403)
    await assert_http_error(st.reveal_pii_detection(uuid4(), with_secret.id, db_session, admin_user()), 404)
    await assert_http_error(st.reveal_pii_detection(doc.id, uuid4(), db_session, admin_user()), 404)
    await assert_http_error(st.reveal_pii_detection(other.id, with_secret.id, db_session, admin_user()), 404)
    err = await assert_http_error(st.reveal_pii_detection(doc.id, without_secret.id, db_session, admin_user()), 404)
    assert "원문" in err.detail


async def test_pii_approve_all_then_reject_all_covers_every_detection_on_the_tab(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-bulk")
    first, second = await _pii(db_session, doc, run), await _pii(db_session, doc, run)
    user = owner_user()
    await st.reject_pii_detection(doc.id, first.id, db_session, user)  # 개별 해제가 있어도 전체 승인이 덮어쓴다

    approved = await st.approve_all_pii_detections(doc.id, db_session, user)

    assert {str(d.id) for d in approved["detections"]} == {str(first.id), str(second.id)}
    assert all(str(d.approved_by) == str(user.id) and not d.rejected for d in approved["detections"])

    rejected = await st.reject_all_pii_detections(doc.id, db_session, user)

    assert all(d.rejected and d.approved_by is None and d.approved_at is None for d in rejected["detections"])
    logs = (await db_session.scalars(select(AuditLog).where(AuditLog.resource_id == str(doc.id)))).all()
    assert {log.action for log in logs} >= {"pii.approve_all", "pii.reject_all"}


async def test_pii_bulk_review_changes_only_the_selected_detections(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-bulk-sel")
    first, second = await _pii(db_session, doc, run), await _pii(db_session, doc, run)
    user = owner_user()

    result = await st.approve_all_pii_detections(
        doc.id, db_session, user, st.PiiBulkReviewRequest(detection_ids=[first.id]),
    )

    by_id = {str(d.id): d for d in result["detections"]}
    assert str(by_id[str(first.id)].approved_by) == str(user.id)
    assert by_id[str(second.id)].approved_by is None and not by_id[str(second.id)].rejected
    await assert_http_error(
        st.reject_all_pii_detections(doc.id, db_session, user, st.PiiBulkReviewRequest(detection_ids=[uuid4()])), 404,
    )


async def test_pii_bulk_review_guards(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-bulk-guard")
    await _pii(db_session, doc, run)

    for endpoint in (st.approve_all_pii_detections, st.reject_all_pii_detections):
        await assert_http_error(endpoint(uuid4(), db_session, owner_user()), 404)
        await assert_http_error(endpoint(doc.id, db_session, stranger_user()), 403)


async def test_pii_reveal_all_returns_stored_originals_and_audits_each(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reveal-all")
    phone = await _pii(db_session, doc, run, original="010-1234-5678")
    await _pii(db_session, doc, run)  # 원문이 없는 탐지는 건너뛴다

    result = await st.reveal_all_pii_detections(doc.id, db_session, admin_user())

    assert result == {"values": {str(phone.id): "010-1234-5678"}}
    logs = (await db_session.scalars(select(AuditLog).where(AuditLog.action == "pii.reveal"))).all()
    assert [log.resource_id for log in logs] == [str(phone.id)]


async def test_pii_reveal_all_requires_admin_and_document(db_session):  # noqa: F811
    doc, run = await doc_with_run(db_session, "s-pii-reveal-all-g")
    await _pii(db_session, doc, run, original="비밀")

    await assert_http_error(st.reveal_all_pii_detections(doc.id, db_session, owner_user()), 403)
    await assert_http_error(st.reveal_all_pii_detections(uuid4(), db_session, admin_user()), 404)


# ------------------------------------------------------------------ jobs
async def test_jobs_listed_oldest_first(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-jobs")
    now = datetime.utcnow()
    newer = ProcessingJob(id=uuid4(), document_id=doc.id, job_type="embed", status="COMPLETED", created_at=now)
    older = ProcessingJob(id=uuid4(), document_id=doc.id, job_type="parse", status="COMPLETED", created_at=now - timedelta(minutes=1))
    db_session.add_all([newer, older])
    await db_session.flush()

    result = await st.get_document_jobs(doc.id, db_session, owner_user())

    assert [j.job_type for j in result["items"]] == ["parse", "embed"]
    await assert_http_error(st.get_document_jobs(uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.get_document_jobs(doc.id, db_session, stranger_user()), 403)


# ------------------------------------------------------- content / tables
async def test_content_delegates_to_document_service_after_access_check(db_session):  # noqa: F811
    doc = await add_doc(db_session, "s-content")
    payload = {"document_id": str(doc.id), "chunks": [], "full_text": ""}

    with patch("app.services.document_service.get_document_content", return_value=payload) as fetch:
        assert await st.get_document_content(doc.id, db_session, owner_user()) == payload
        await assert_http_error(st.get_document_content(doc.id, db_session, stranger_user()), 403)
        await assert_http_error(st.get_document_content(uuid4(), db_session, owner_user()), 404)

    fetch.assert_called_once_with(doc.id)


async def test_tables_default_to_empty_list(db_session):  # noqa: F811
    with_tables = await add_doc(db_session, "s-tables", tables=[{"id": "t1", "rows": []}])
    without = await add_doc(db_session, "s-tables-none")

    assert (await st.get_document_tables(with_tables.id, db_session, owner_user()))["tables"] == [{"id": "t1", "rows": []}]
    assert (await st.get_document_tables(without.id, db_session, owner_user()))["tables"] == []
    await assert_http_error(st.get_document_tables(uuid4(), db_session, owner_user()), 404)
    await assert_http_error(st.get_document_tables(without.id, db_session, stranger_user()), 403)
