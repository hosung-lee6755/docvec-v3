from datetime import datetime
from uuid import UUID

from app.api.v1.deps import get_current_user
from app.api.v1.endpoints.documents.processing import _resolve_tab_run_id
from app.api.v1.permissions import (
    check_document_access,
)
from app.db.models.document import Document
from app.db.models.document_dictionary_exclusion import DocumentDictionaryExclusion
from app.db.models.processing_job import ProcessingJob
from app.db.models.user import User
from app.db.session import get_db
from app.schemas.document import (
    CleaningChangesResponse,
    DictionaryApplicationItem,
    DictionaryApplicationsResponse,
    DictionaryExclusionsResponse,
    DocumentContentResponse,
    DocumentTablesResponse,
    PiiDecisionResponse,
    PiiDetectionItem,
    PiiDetectionsResponse,
)
from app.schemas.processing_job import ProcessingJobListResponse
from app.services import pii_decision
from app.services.audit import log_audit
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()
# normalization_blocks.py::TextCleanBlock._apply()가 내장 규칙에 붙이는
# "builtin:xxx" 키 -> 한글 라벨. CleaningRule 테이블에 행이 없는 내장 규칙은
# rule_name 조인이 항상 NULL이라, 이 매핑이 없으면 프런트에 원문 rule_key(영어)가
# 그대로 노출된다.
_BUILTIN_RULE_LABELS: dict[str, str] = {
    "builtin:control_chars": "제어문자 제거",
    "builtin:unicode_nfc": "유니코드 정규화(NFC)",
    "builtin:quotes": "따옴표 정규화",
    "builtin:width": "전각→반각 변환",
    "builtin:ocr_fix": "OCR 오류 보정(줄바꿈 하이픈 결합)",
    "builtin:whitespace": "공백·빈 줄 정리",
    "builtin:repeated_headers": "반복 머리말 제거",
}




def _resolve_cleaning_rule_name(rule_name: str | None, rule_key: str | None) -> str | None:
    """CleaningRule 조인 결과(커스텀 규칙, 이미 한글)를 우선하고, 없으면 내장
    규칙 한글 라벨로, 그마저 없으면(알 수 없는 rule_key) 원문을 그대로 반환한다."""
    if rule_name:
        return rule_name
    if rule_key:
        return _BUILTIN_RULE_LABELS.get(rule_key, rule_key)
    return None


@router.get("/{document_id}/cleaning-changes", response_model=CleaningChangesResponse)
async def list_cleaning_changes(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.db.models.cleaning_rule import CleaningChange, CleaningRule

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    run_id = await _resolve_tab_run_id(db, doc, ("text_clean",))
    items: list[dict] = []
    if run_id:
        rows = (
            await db.execute(
                select(CleaningChange, CleaningRule.rule_name)
                .outerjoin(CleaningRule, CleaningChange.rule_id == CleaningRule.id)
                .where(CleaningChange.run_id == run_id)
                .order_by(CleaningChange.created_at.asc())
            )
        ).all()
        for change, rule_name in rows:
            items.append({
                "id": change.id,
                "rule_id": change.rule_id,
                "rule_key": change.rule_key,
                "rule_name": _resolve_cleaning_rule_name(rule_name, change.rule_key),
                "node_id": change.node_id,
                "before_sample": change.before_sample,
                "after_sample": change.after_sample,
                "change_count": change.change_count,
                "sample_matches": change.sample_matches,
                "created_at": change.created_at,
            })

    distinct_rules = {(item["rule_id"], item["rule_key"]) for item in items}
    return {
        "document_id": str(document_id),
        "run_id": run_id,
        "total_changes": sum(item["change_count"] for item in items),
        "distinct_rule_count": len(distinct_rules),
        "changes": items,
    }


@router.get("/{document_id}/dictionary-applications", response_model=DictionaryApplicationsResponse)
async def list_dictionary_applications(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.db.models.dictionary_application import DictionaryApplication

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    run_id = await _resolve_tab_run_id(db, doc, ("user_dict", "synonym", "stopword"))
    applications = []
    if run_id:
        applications = (
            await db.scalars(
                select(DictionaryApplication)
                .where(DictionaryApplication.run_id == run_id)
                .order_by(DictionaryApplication.created_at.asc())
            )
        ).all()
    pending_revert_count = sum(1 for app_row in applications if app_row.reverted)
    terms = await _entry_terms(db, {a.entry_id for a in applications if a.entry_id})
    items = [
        DictionaryApplicationItem.model_validate(a, from_attributes=True).model_copy(
            update={"entry_term": terms.get(str(a.entry_id))}
        )
        for a in applications
    ]
    excluded = await db.scalars(
        select(DocumentDictionaryExclusion.entry_id).where(DocumentDictionaryExclusion.document_id == document_id)
    )
    return {
        "document_id": str(document_id),
        "run_id": run_id,
        "pending_revert_count": pending_revert_count,
        "applications": items,
        "excluded_entry_ids": sorted(str(e) for e in excluded),
    }


async def _entry_terms(db: AsyncSession, entry_ids: set) -> dict[str, str]:
    from app.db.models.dictionary_entry import DictionaryEntry

    if not entry_ids:
        return {}
    rows = await db.execute(select(DictionaryEntry.id, DictionaryEntry.term).where(DictionaryEntry.id.in_(entry_ids)))
    return {str(i): term for i, term in rows.all()}


@router.get("/{document_id}/dictionary-exclusions", response_model=DictionaryExclusionsResponse)
async def list_dictionary_exclusions(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """이 문서에서 끈 사전 항목(v3 마일스톤 6)."""
    from app.db.models.dictionary_entry import DictionaryEntry

    doc = await _document_or_404(db, document_id)
    await check_document_access(db, doc, current_user, min_role="viewer")
    rows = await db.execute(
        select(DocumentDictionaryExclusion.entry_id, DictionaryEntry.term, DictionaryEntry.entry_type,
               DocumentDictionaryExclusion.created_at)
        .join(DictionaryEntry, DictionaryEntry.id == DocumentDictionaryExclusion.entry_id)
        .where(DocumentDictionaryExclusion.document_id == document_id)
        .order_by(DocumentDictionaryExclusion.created_at)
    )
    return {
        "document_id": str(document_id),
        "entries": [
            {"entry_id": str(e), "term": term, "entry_type": kind, "created_at": at}
            for e, term, kind, at in rows.all()
        ],
    }


@router.put("/{document_id}/dictionary-exclusions/{entry_id}", status_code=204)
async def exclude_dictionary_entry(
    document_id: UUID,
    entry_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """이 문서에서만 사전 항목을 끈다. 다음 처리(재처리)부터 적용하지 않는다. 이미 꺼져 있으면 그대로다."""
    from app.db.models.dictionary_entry import DictionaryEntry

    doc = await _document_or_404(db, document_id)
    await check_document_access(db, doc, current_user, min_role="editor")
    if await db.get(DictionaryEntry, entry_id) is None:
        raise HTTPException(status_code=404, detail="Dictionary entry not found")
    exists = await db.get(DocumentDictionaryExclusion, (document_id, entry_id))
    if exists is None:
        db.add(DocumentDictionaryExclusion(document_id=document_id, entry_id=entry_id,
                                           created_by=current_user.id))
        log_audit(db, str(current_user.id), "document.dictionary_exclude", "document", str(document_id),
                  detail={"entry_id": str(entry_id)})
        await db.commit()


@router.delete("/{document_id}/dictionary-exclusions/{entry_id}", status_code=204)
async def include_dictionary_entry(
    document_id: UUID,
    entry_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """끈 사전 항목을 이 문서에 다시 적용한다(다음 처리부터)."""
    doc = await _document_or_404(db, document_id)
    await check_document_access(db, doc, current_user, min_role="editor")
    exclusion = await db.get(DocumentDictionaryExclusion, (document_id, entry_id))
    if exclusion is not None:
        await db.delete(exclusion)
        log_audit(db, str(current_user.id), "document.dictionary_include", "document", str(document_id),
                  detail={"entry_id": str(entry_id)})
        await db.commit()


async def _document_or_404(db: AsyncSession, document_id: UUID) -> Document:
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return doc


@router.post(
    "/{document_id}/dictionary-applications/{app_id}/revert",
    response_model=DictionaryApplicationItem,
)
async def revert_dictionary_application(
    document_id: UUID,
    app_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.db.models.dictionary_application import DictionaryApplication

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    application = await db.scalar(
        select(DictionaryApplication).where(
            DictionaryApplication.id == app_id,
            DictionaryApplication.document_id == document_id,
        )
    )
    if not application:
        raise HTTPException(status_code=404, detail="Dictionary application not found")

    application.reverted = True
    await db.commit()
    await db.refresh(application)
    return application


@router.get("/{document_id}/pii", response_model=PiiDetectionsResponse)
async def list_pii_detections(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.db.models.pii_detection import PiiDetection

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    run_id = await _resolve_tab_run_id(db, doc, ("pii_detect",))
    detections = []
    if run_id:
        detections = (
            await db.scalars(
                select(PiiDetection)
                .where(PiiDetection.run_id == run_id)
                .order_by(PiiDetection.created_at.asc())
            )
        ).all()
    return {
        "document_id": str(document_id), "run_id": run_id, "detections": detections,
        "can_decide": await pii_decision.can_decide(db, doc, current_user),
        "reflecting": await pii_decision.is_reflecting(db, doc),
    }


async def _decide_one(
    db: AsyncSession, document_id: UUID, detection_id: UUID, current_user: User, approve: bool,
) -> dict:
    """탐지 하나에 조치를 적용(approve=True)하거나 적용하지 않기로 하고, 가림 여부가 바뀌면 바로 반영한다."""
    from app.db.models.pii_detection import PiiDetection

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    detection = await db.scalar(
        select(PiiDetection).where(
            PiiDetection.id == detection_id, PiiDetection.document_id == document_id
        )
    )
    if not detection:
        raise HTTPException(status_code=404, detail="PII detection not found")
    await pii_decision.ensure_not_reflecting(db, doc)

    # 같은 값이 다른 곳에서도 잡혔으면 함께 바꾼다(값 단위 결정, services/pii_decision.with_same_values)
    run_rows = (await db.scalars(select(PiiDetection).where(PiiDetection.run_id == detection.run_id))).all()
    targets = pii_decision.with_same_values(list(run_rows), [detection])
    changes_masking = any(d.rejected == approve for d in targets)
    now = datetime.utcnow()
    for target in targets:
        target.approved_by = current_user.id if approve else None
        target.approved_at = now if approve else None
        target.rejected = not approve
    await db.commit()
    await db.refresh(detection)
    item = PiiDetectionItem.model_validate(detection, from_attributes=True).model_dump()
    reflect_run_id, reflect_error = (
        await pii_decision.reflect_decisions(db, doc) if changes_masking else (None, None)
    )
    return {**item, "reflect_run_id": reflect_run_id, "reflect_error": reflect_error}


@router.post("/{document_id}/pii/{detection_id}/approve", response_model=PiiDecisionResponse)
async def approve_pii_detection(
    document_id: UUID,
    detection_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _decide_one(db, document_id, detection_id, current_user, approve=True)


@router.post("/{document_id}/pii/{detection_id}/reject", response_model=PiiDecisionResponse)
async def reject_pii_detection(
    document_id: UUID,
    detection_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _decide_one(db, document_id, detection_id, current_user, approve=False)


async def _tab_pii_detections(db: AsyncSession, doc: Document) -> tuple[str | None, list]:
    """민감정보 탭이 보여 주는 탐지 목록(목록 API 와 같은 run). 일괄 처리도 이 목록만 바꾼다."""
    from app.db.models.pii_detection import PiiDetection

    run_id = await _resolve_tab_run_id(db, doc, ("pii_detect",))
    if not run_id:
        return None, []
    detections = (
        await db.scalars(
            select(PiiDetection).where(PiiDetection.run_id == run_id).order_by(PiiDetection.created_at.asc())
        )
    ).all()
    return run_id, list(detections)


class PiiBulkReviewRequest(BaseModel):
    # 비우면 탭의 탐지 전체, 주면 그중 고른 탐지만 바꾼다
    detection_ids: list[UUID] | None = None


async def _bulk_review_pii(
    db: AsyncSession, document_id: UUID, current_user: User, approve: bool, detection_ids: list[UUID] | None = None,
) -> dict:
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")
    await pii_decision.ensure_not_reflecting(db, doc)

    run_id, detections = await _tab_pii_detections(db, doc)
    targets = detections
    if detection_ids is not None:
        wanted = {str(i) for i in detection_ids}
        targets = [d for d in detections if str(d.id) in wanted]
        if len(targets) != len(wanted):
            raise HTTPException(status_code=404, detail="PII detection not found")
        targets = pii_decision.with_same_values(detections, targets)
    changes_masking = any(d.rejected == approve for d in targets)
    now = datetime.utcnow()
    for detection in targets:
        detection.approved_by = current_user.id if approve else None
        detection.approved_at = now if approve else None
        detection.rejected = not approve
    log_audit(
        db, str(current_user.id), "pii.approve_all" if approve else "pii.reject_all",
        resource_type="document", resource_id=str(document_id), detail={"count": len(targets), "selected": detection_ids is not None},
    )
    await db.commit()
    for detection in detections:
        await db.refresh(detection)
    items = [PiiDetectionItem.model_validate(d, from_attributes=True) for d in detections]
    reflect_run_id, reflect_error = (
        await pii_decision.reflect_decisions(db, doc) if changes_masking else (None, None)
    )
    return {
        "document_id": str(document_id), "run_id": run_id, "detections": items,
        "can_decide": True, "reflecting": reflect_run_id is not None,
        "reflect_run_id": reflect_run_id, "reflect_error": reflect_error,
    }


@router.post("/{document_id}/pii/approve-all", response_model=PiiDetectionsResponse)
async def approve_all_pii_detections(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    body: PiiBulkReviewRequest | None = None,
):
    """민감정보 탭의 탐지를 모두(또는 detection_ids 로 고른 것만) 승인한다. 이미 해제한 것도 승인으로 바뀐다."""
    return await _bulk_review_pii(
        db, document_id, current_user, approve=True, detection_ids=body.detection_ids if body else None,
    )


@router.post("/{document_id}/pii/reject-all", response_model=PiiDetectionsResponse)
async def reject_all_pii_detections(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    body: PiiBulkReviewRequest | None = None,
):
    """민감정보 탭의 탐지를 모두(또는 detection_ids 로 고른 것만) 해제한다. 이미 승인한 것도 해제로 바뀐다."""
    return await _bulk_review_pii(
        db, document_id, current_user, approve=False, detection_ids=body.detection_ids if body else None,
    )


class PiiRevealAllResponse(BaseModel):
    values: dict[str, str]


@router.post("/{document_id}/pii/reveal-all", response_model=PiiRevealAllResponse)
async def reveal_all_pii_detections(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """민감정보 탭의 원문을 한 번에 연다. 한 건씩 열 때와 같은 규칙(관리자, 또는 승인받은 열람 요청)을 쓰고,
    연 탐지마다 감사 로그를 남긴다. 원문이 저장되지 않은 탐지는 결과에서 빠진다."""
    from app.core import crypto
    from app.services.pii_reveal import ensure_can_reveal

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    grant = await ensure_can_reveal(db, doc, current_user)
    audit_detail = {"request_id": str(grant.id)} if grant else None

    _, detections = await _tab_pii_detections(db, doc)
    values: dict[str, str] = {}
    for detection in detections:
        if not detection.original_encrypted:
            continue
        values[str(detection.id)] = crypto.decrypt_secret(detection.original_encrypted)
        log_audit(
            db, str(current_user.id), "pii.reveal",
            resource_type="pii_detection", resource_id=str(detection.id), detail=audit_detail,
        )
    await db.commit()
    return {"values": values}


class PiiRevealResponse(BaseModel):
    value: str


@router.post("/{document_id}/pii/{detection_id}/reveal", response_model=PiiRevealResponse)
async def reveal_pii_detection(
    document_id: UUID,
    detection_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """민감정보 원문 열람. 전역 관리자, 또는 이 문서에 대한 열람 요청을 관리자에게 승인받아 아직 유효한
    사용자만 본다(2026-12-03, services/pii_reveal.py). 목록/승인/반려 엔드포인트는 그대로 두고 원문 노출만
    이 엔드포인트로 분리해, PiiDetectionsResponse가 original_encrypted를 절대 반환하지 않는다는 보장을
    유지한다. 모든 열람은 감사 로그에 남기고, 승인으로 본 경우 그 요청 id를 함께 남긴다."""
    from app.core import crypto
    from app.db.models.pii_detection import PiiDetection
    from app.services.pii_reveal import ensure_can_reveal

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    grant = await ensure_can_reveal(db, doc, current_user)

    detection = await db.scalar(
        select(PiiDetection).where(
            PiiDetection.id == detection_id, PiiDetection.document_id == document_id
        )
    )
    if not detection:
        raise HTTPException(status_code=404, detail="PII detection not found")
    if not detection.original_encrypted:
        raise HTTPException(status_code=404, detail="원문이 저장되어 있지 않습니다")

    value = crypto.decrypt_secret(detection.original_encrypted)
    log_audit(
        db, str(current_user.id), "pii.reveal",
        resource_type="pii_detection", resource_id=str(detection_id),
        detail={"request_id": str(grant.id)} if grant else None,
    )
    await db.commit()
    return {"value": value}


@router.get("/{document_id}/jobs", response_model=ProcessingJobListResponse)
async def get_document_jobs(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    result = await db.execute(
        select(ProcessingJob)
        .where(ProcessingJob.document_id == document_id)
        .order_by(ProcessingJob.created_at.asc())
    )
    jobs = result.scalars().all()
    return {"items": jobs}


@router.get("/{document_id}/content", response_model=DocumentContentResponse)
async def get_document_content(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.document_service import get_document_content as fetch_content

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")
    return fetch_content(document_id)


@router.get("/{document_id}/tables", response_model=DocumentTablesResponse)
async def get_document_tables(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")
    return {"document_id": str(doc.id), "tables": doc.tables or []}



