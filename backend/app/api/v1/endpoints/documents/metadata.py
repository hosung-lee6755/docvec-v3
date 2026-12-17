import asyncio
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.access_sync import sync_access_or_502
from app.api.v1.deps import get_current_user
from app.api.v1.permissions import (
    check_document_access,
)
from app.core.config import settings
from app.db.models.collection import Collection
from app.db.models.document import Document
from app.db.models.document_chunk import DocumentChunk
from app.db.models.user import User
from app.db.session import get_db
from app.schemas.document import (
    DocumentDownloadResponse,
    DocumentImagesResponse,
    DocumentMetadataUpdateRequest,
    DocumentResponse,
    DocumentTagSuggestionRequest,
    DocumentTagsUpdateRequest,
)
from app.services.access_policy import RELAX_FORBIDDEN_DETAIL, can_relax_document, is_relaxing_level
from app.services.audit import log_audit
from app.services.document_lifecycle import lineage_siblings
from app.services.source_locks import ensure_not_connector_document

router = APIRouter()

# 자동 생성되며 사용자가 수정하면 재처리에서 보호되는 필드(user_edited_fields 대상).
_AUTO_FIELDS = frozenset({"title", "language", "category"})

async def _sync_tags_to_index(doc: Document, tags: list[str]) -> None:
    """이미 색인된 청크의 tags payload를 Postgres 저장 직후 맞춘다(재임베딩 불필요).

    Postgres가 정본이라 저장은 이미 끝난 상태다. 아직 색인 전(컬렉션이 없을 수도 있음)이면
    색인 시점에 doc.tags가 반영되므로 실패를 기록만 하고 넘어가고, 색인된 문서의 동기화
    실패는 사용자가 재시도할 수 있도록 502로 알린다(재시도해도 같은 결과 — 멱등)."""
    from app.services.qdrant_service import qdrant_service

    try:
        await asyncio.to_thread(
            qdrant_service.set_payload_by_document,
            settings.qdrant_collection_name, str(doc.id), {"tags": tags},
        )
    except Exception as exc:
        logging.warning("태그 인덱스 동기화 실패: document=%s", doc.id, exc_info=True)
        if doc.status == "INDEXED":
            raise HTTPException(
                status_code=502,
                detail="태그는 저장되었지만 검색 인덱스에 반영하지 못했습니다. 잠시 후 다시 시도하세요.",
            ) from exc


@router.patch("/{document_id}/tags")
async def update_document_tags(
    document_id: UUID,
    body: DocumentTagsUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    # 공백 제거 + 중복 제거(입력 순서 유지) — 같은 태그가 두 번 저장/필터되지 않게 한다.
    tags = list(dict.fromkeys(t.strip() for t in body.tags if t.strip()))
    doc.tags = tags or None
    await db.commit()

    await _sync_tags_to_index(doc, tags)
    return {"tags": tags}


@router.patch("/{document_id}/metadata", response_model=DocumentResponse)
async def update_document_metadata(
    document_id: UUID,
    body: DocumentMetadataUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """메타 정보 생성 설계서(2026-07-23) Phase 2 — author/organization/
    security_level/source_system은 문서 내용에서 자동 생성할 수 없어(사용자
    확인 2026-07-23), 이 엔드포인트를 통해 사용자가 입력한 값만 저장한다.
    `exclude_unset`으로 요청에 실제로 포함된 필드만 갱신 — 나머지 필드는
    건드리지 않는다(부분 업데이트)."""
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    updates = body.model_dump(exclude_unset=True)
    resets = set(updates.pop("reset_fields", None) or [])
    if "security_level" in updates or "security_level" in resets:
        await ensure_not_connector_document(db, doc.id)
    previous_level = doc.security_level
    collection_default = (
        await db.scalar(select(Collection.default_security_level).where(Collection.id == doc.collection_id))
        if doc.collection_id else None
    )
    edited = list(doc.user_edited_fields or [])
    for field, value in updates.items():
        if field in _AUTO_FIELDS:
            value = value.strip() if isinstance(value, str) else value
            if not value:  # 값을 비우면 자동값으로 되돌리는 것과 같다
                resets.add(field)
                continue
            if field not in edited:
                edited.append(field)
        setattr(doc, field, value)
    for field in resets:
        setattr(doc, field, None)
        edited = [f for f in edited if f != field]
    doc.user_edited_fields = edited or None

    if "language" in updates or "language" in resets:
        await db.execute(
            update(DocumentChunk).where(DocumentChunk.document_id == doc.id).values(language=doc.language)
        )
    level_changed = doc.security_level != previous_level
    if level_changed and is_relaxing_level(
        previous_level or collection_default, doc.security_level or collection_default
    ) and not await can_relax_document(db, current_user, doc):
        # v3 마일스톤 2: 등급을 낮추는 일은 업로더·컬렉션 소유자만. 커밋 전이므로 변경은 버려진다.
        raise HTTPException(status_code=403, detail=RELAX_FORBIDDEN_DETAIL)
    siblings = await lineage_siblings(db, doc) if level_changed else []
    for sibling in siblings:
        # 같은 계보의 다른 버전도 같은 등급으로 맞춘다. 되돌리기·승격 때 예전 등급이 되살아나지 않게 한다.
        sibling.security_level = doc.security_level
    if level_changed:
        # v3: 보안등급은 열람 권한을 바꾸므로 감사 대상이다.
        log_audit(
            db, str(current_user.id), "document.security_level_update", "document", str(doc.id),
            detail={"from": previous_level, "to": doc.security_level, "versions": len(siblings) + 1},
        )
    await db.commit()
    await db.refresh(doc)
    if level_changed:
        await sync_access_or_502(db, [doc.id, *(s.id for s in siblings)], "보안등급")
    return doc


@router.post("/{document_id}/tags/accept-suggestion")
async def accept_tag_suggestion(
    document_id: UUID,
    body: DocumentTagSuggestionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Promotes one LLM-suggested tag into the user-managed tag list. Reuses
    update_document_tags' Qdrant sync since the result is indistinguishable
    from a manually-added tag.

    Deliberately leaves suggested_tags untouched — a promoted suggestion stays visible in
    the 추천 태그 list instead of disappearing, so the frontend renders it in
    an "already added" state (see DocumentDetailPage.tsx) rather than losing
    it. Only dismiss_tag_suggestion actually removes an entry."""
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    tags = [*(doc.tags or [])]
    if body.tag not in tags:
        tags.append(body.tag)
    doc.tags = tags
    await db.commit()

    await _sync_tags_to_index(doc, tags)
    return {"tags": doc.tags, "suggested_tags": doc.suggested_tags}


@router.post("/{document_id}/tags/dismiss-suggestion")
async def dismiss_tag_suggestion(
    document_id: UUID,
    body: DocumentTagSuggestionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Drops one LLM-suggested tag without adding it to tags. Never touches
    Qdrant — suggestions are never written there in the first place.

    무시한 태그는 dismissed_tags 에 기록한다(2026-11-20). 분석 출력 블록이 추천 태그를 매번 이번 실행
    결과로 바꿔 넣으므로, 기록하지 않으면 다음 분석이 같은 태그를 다시 제안한다."""
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="editor")

    doc.suggested_tags = [t for t in (doc.suggested_tags or []) if t != body.tag] or None
    dismissed = list(doc.dismissed_tags or [])
    if body.tag.lower() not in {t.lower() for t in dismissed}:
        # JSON 열은 제자리 변경을 감지하지 못하므로 새 목록을 넣는다
        doc.dismissed_tags = [*dismissed, body.tag]
    await db.commit()
    return {"suggested_tags": doc.suggested_tags}


@router.get("/{document_id}/images", response_model=DocumentImagesResponse)
async def get_document_images(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.storage import storage_service

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")
    images = [
        {
            "page_number": record["page_number"],
            "text": record.get("text", ""),
            "url": storage_service.get_presigned_url(
                settings.minio_bucket_artifacts, record["storage_key"]
            ),
        }
        for record in (doc.images or [])
    ]
    # Docling 경로에서만 의미 있음 — elements가 없는(legacy 엔진) 문서는 None이라
    # 프론트가 안내 문구를 아예 표시하지 않는다. detected_count가 len(images)보다
    # 크면 작은/중복 이미지가 _recognize_document_images(process.py)에서
    # 필터링된 것이다.
    detected_count = (
        sum(1 for el in doc.elements if el.get("type") == "picture")
        if doc.elements is not None else None
    )
    # 원문에서 잘라 낸 이미지의 URL을 실제로 내준 경우만 조회 감사에 남긴다(원문 미리보기와 같은 액션, kind로 구분).
    if images:
        log_audit(db, str(current_user.id), "document.preview", "document", str(doc.id),
                  detail={"kind": "images", "count": len(images)})
        await db.commit()
    return {"document_id": str(doc.id), "images": images, "detected_count": detected_count}


@router.get("/{document_id}/preview")
async def get_document_preview(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Original-view URL for the 원문 대조 tab: PDFs get their presigned
    original (browser-native viewer); DOCX/HWP/HWPX get converted to a real
    PDF via LibreOffice headless (falls back to a converted-HTML preview if
    conversion fails). Conversion is synchronous on first request, then
    cached in the artifacts bucket."""
    import asyncio

    from app.services.document_service import get_download_url
    from app.services.preview_service import preview_url_for

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    if doc.original_filename.lower().endswith(".pdf"):
        url, kind, approximate = get_download_url(doc.minio_key), "pdf", False
    else:
        url, kind, approximate = await asyncio.to_thread(
            preview_url_for, str(doc.id), doc.original_filename, doc.minio_key
        )
    if url is None:
        raise HTTPException(status_code=422, detail="이 형식은 원문 미리보기를 지원하지 않습니다")
    # v3 조회 감사: 원문 URL을 실제로 내준 경우만 남긴다(미리보기, 다운로드, 내보내기).
    log_audit(db, str(current_user.id), "document.preview", "document", str(doc.id))
    await db.commit()
    return {"url": url, "kind": kind, "approximate": approximate}


@router.get("/{document_id}/pages-text")
async def get_document_pages_text(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """원문 대조 탭이 원본과 함께 쪽을 넘길 때 쓰는 쪽별 파싱 본문.

    PDF 는 page_map(원본의 실제 쪽 경계)으로 자른다. DOCX·HWP·HWPX 는 미리보기 PDF 의 쪽 나눔이 유일한 쪽
    구조라서, 미리보기 쪽에 맞춰 자른다. 처리 때 저장한 page_map 과 미리보기 쪽 첫머리 찾기 가운데 미리보기 글과
    더 잘 맞는 쪽을 쓴다(page_text_align.split_text_for_preview, 2026-11-25).
    예전에는 미리보기 PDF 에서 뽑은 글을 돌려주고 화면은 파싱 본문 전체를 보여 줘 두 쪽이 함께 움직이지 않았다."""
    import asyncio

    from app.services.page_text_align import split_text_for_preview
    from app.services.preview_service import pdf_pages_text_for

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")

    text = doc.parsed_text or ""
    if not doc.original_filename.lower().endswith(".pdf"):
        preview_pages = await asyncio.to_thread(pdf_pages_text_for, str(doc.id))
        if preview_pages:
            # 미리보기 PDF 쪽에 맞춰 파싱 본문을 자른다. 처리 때 저장한 page_map 과 쪽 첫머리 찾기 가운데 미리보기와
            # 더 잘 맞는 쪽을 쓴다. 둘 다 못 하면 미리보기 글을 그대로 주고 synced=False 로 알린다
            # 맞춤 나누기는 큰 문서(224쪽 HTML)에서 2초쯤 걸려 이벤트 루프를 막지 않게 스레드에서 돈다
            pieces = await asyncio.to_thread(
                split_text_for_preview, text, doc.page_map, [p["text"] for p in preview_pages],
            )
            if pieces is not None:
                pages = _with_offsets([{"page_number": i + 1, "text": piece} for i, piece in enumerate(pieces)], text)
                return _pages_response(doc, pages, len(preview_pages), synced=True)
            return _pages_response(doc, preview_pages, len(preview_pages), synced=False)

    pages = []
    start = 0
    for end_offset, page_number in doc.page_map or []:
        pages.append({"page_number": page_number, "text": text[start:end_offset], "start": start, "end": end_offset})
        start = end_offset
    if not pages and text:
        pages = [{"page_number": 1, "text": text, "start": 0, "end": len(text)}]
    last_page = max((p["page_number"] for p in pages), default=0)
    # 글이 없는 쪽(그림·빈 쪽)은 page_map 에 없다. 원본 쪽 수까지 넘길 수 있도록 page_count 를 함께 준다
    total = max(doc.page_count or 0, last_page)
    return _pages_response(doc, pages, total, synced=bool(doc.page_map))


def _with_offsets(pages: list[dict], text: str) -> list[dict]:
    """쪽마다 본문(parsed_text) 속 시작·끝 위치(start, end)를 붙인 새 목록. 원문 대조의 JSON 보기는 이 구간에 걸친
    청크(span_start~span_end)를 보여 준다(2026-11-26). 예전에는 청크의 시작 쪽만 보고 원본 PDF 만 걸러, 여러 쪽에 걸친
    청크가 뒤쪽에서 빠지고 HWP·DOCX 는 쪽을 넘겨도 문서 전체 청크가 그대로 나왔다. 쪽 글을 이으면 본문과 같아야 위치를
    믿을 수 있으므로, 다르면 위치 없이 돌려준다."""
    if "".join(page["text"] for page in pages) != text:
        return pages
    with_offsets: list[dict] = []
    position = 0
    for page in pages:
        end = position + len(page["text"])
        with_offsets.append({**page, "start": position, "end": end})
        position = end
    return with_offsets


def _pages_response(doc: Document, pages: list[dict], total_pages: int, synced: bool) -> dict:
    """synced 는 pages 가 원문 미리보기와 같은 쪽 번호로 나뉘었는지(원문 대조 탭이 함께 넘길 수 있는지)다."""
    return {"document_id": str(doc.id), "pages": pages, "total_pages": total_pages, "synced": synced}


@router.get("/{document_id}/download", response_model=DocumentDownloadResponse)
async def get_document_download_url(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.document_service import get_download_url

    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")
    log_audit(db, str(current_user.id), "document.download", "document", str(doc.id))
    await db.commit()
    return {"url": get_download_url(doc.minio_key)}


@router.get("/{document_id}/error")
async def get_document_error(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await db.scalar(select(Document).where(Document.id == document_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    await check_document_access(db, doc, current_user, min_role="viewer")
    if doc.status != "FAILED":
        raise HTTPException(status_code=400, detail="Document has not failed")
    return {
        "document_id": doc.id,
        "status": doc.status,
        "error_message": doc.error_message,
        "failed_at": doc.updated_at,
    }

