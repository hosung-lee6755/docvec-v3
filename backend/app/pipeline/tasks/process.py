import logging
import uuid
from datetime import datetime

from app.core.config import settings
from app.pipeline.celery_app import celery_app
from app.pipeline.tasks.support.process_text import (  # noqa: F401  (옮긴 이름을 다시 내보내 기존 import·patch 경로를 유지한다)
    _BOUNDARY_LOOKBACK_RATIO,
    _SENTENCE_END_RE,
    _last_sentence_end,
    _cut_point,
    _SENTENCE_OVERRUN_RATIO,
    _AT_BOUNDARY_RE,
    _finish_sentence,
    _chunk_text,
    _SENTENCE_BOUNDARY_RE,
    _SEMANTIC_SIM_PERCENTILE,
    _sentence_spans,
    _chunk_text_semantic,
    _build_page_map,
    _page_number_for_offset,
    _clean_rag_text,
    _MATCH_IGNORED_RE,
    _CAPTION_LABEL_RE,
    _normalize_ws,
    _REPAGINATE_ANCHOR_CHARS,
    _REPAGINATE_MIN_CELL_CHARS,
    _REPAGINATE_MAX_CELL_JUMP,
    _REPAGINATE_SHORT_NEEDLE_CHARS,
    _REPAGINATE_SHORT_MAX_JUMP,
    _page_starting_needle,
    _table_cell_keys,
    _page_by_distinct_cell,
    _apply_preview_page_count,
    _repaginate_hwp_like,
)

logger = logging.getLogger(__name__)


def _resolve_collection_settings(db, doc) -> tuple[str, int, int, int, str]:
    from app.db.models.collection import Collection

    if doc.collection_id:
        collection = db.get(Collection, doc.collection_id)
        if collection:
            return (
                collection.embedding_model,
                collection.chunk_max_tokens,
                collection.chunk_min_tokens,
                collection.chunk_overlap_tokens,
                collection.chunk_strategy or "size",
            )
    return (
        settings.default_embedding_model,
        settings.default_chunk_max_tokens,
        settings.default_chunk_min_tokens,
        settings.default_chunk_overlap_tokens,
        "size",
    )


def _resolve_vision_credentials(db, doc) -> dict:
    """Looks up a registered OpenAI/Anthropic key (project first, then user —
    same priority as chat.py's generate_answer) to opt a document into the
    cloud-VLM OCR path in pdf_adapter.py. Returns {} when no key is registered,
    which leaves adapter behavior unchanged (Tesseract-only)."""
    from app.core.crypto import decrypt_secret
    from app.db.models.collection import Collection
    from app.db.models.project_api_key import ProjectApiKey
    from app.db.models.user_api_key import UserApiKey
    from app.services.external_model_policy import document_allows_external

    # 등급이 높은 문서의 쪽 그림은 클라우드로 보내지 않는다. 로컬 OCR로 읽는다(전체 점검 2-11)
    if not document_allows_external(db, doc):
        return {}

    project_id = None
    if doc.collection_id:
        collection = db.get(Collection, doc.collection_id)
        if collection:
            project_id = collection.project_id

    for backend in ("openai", "anthropic"):
        key_row = None
        if project_id:
            key_row = (
                db.query(ProjectApiKey)
                .filter_by(project_id=project_id, provider=backend)
                .first()
            )
        if not key_row:
            key_row = (
                db.query(UserApiKey)
                .filter_by(user_id=doc.created_by, provider=backend)
                .first()
            )
        if key_row:
            return {"vision_backend": backend, "vision_api_key": decrypt_secret(key_row.encrypted_key)}
    return {}


# Figure recognition guards: drop icons/decorations (tiny dimensions or byte
# size), dedupe repeated images (page logos), and cap per-document volume so a
# graphics-heavy file can't stall the worker on serial OCR/VLM calls.
_FIGURE_MIN_DIMENSION = 64
_FIGURE_MIN_BYTES = 3072
_FIGURE_MAX_COUNT = 40
# Recognized text shorter than this is treated as "nothing meaningful" and not
# merged into parsed_text (the image record itself is still kept for viewing).
_FIGURE_MIN_MEANINGFUL_CHARS = 10

_FIGURE_VISION_PROMPT = (
    "이 이미지는 문서에 삽입된 그림/차트/도표입니다. 이미지가 전달하는 내용을 한국어로 간결히 설명하고, "
    "이미지 안에 텍스트나 수치가 있다면 정확히 그대로 옮겨 적으세요."
)


_local_vision_providers: dict = {}


def _describe_figure_locally(png_bytes: bytes) -> str:
    """LOCAL_VISION_MODEL이 정해져 있으면 사내 추론 서버의 그림 모델로 설명을 받는다(전체 점검 2-1).
    문서가 밖으로 나가지 않으므로 보안등급과 상관없이 쓴다. 실패하면 ""를 돌려 OCR로 넘어간다."""
    tag = settings.local_vision_model.strip()
    if not tag:
        return ""
    provider = None
    try:
        from app.services.llm import LLMServerProvider

        if tag not in _local_vision_providers:
            _local_vision_providers[tag] = LLMServerProvider(tag)
        provider = _local_vision_providers[tag]
        text = (provider.generate_vision("", png_bytes, "image/png", _FIGURE_VISION_PROMPT) or "").strip()
    except Exception:
        logger.exception("local figure description failed; falling back to Tesseract")
        _release_vision_model(provider)
        return ""
    if _is_degenerate(text):
        logger.warning("local figure description was degenerate (%r...); falling back to Tesseract", text[:20])
        _release_vision_model(provider)
        return ""
    return text


# 깨진 출력은 "GGGG…"나 "????…"처럼 한두 글자만 되풀이한다(2026-11-17 qwen2.5vl:3b 실측).
_DEGENERATE_MIN_CHARS = 16
_DEGENERATE_MAX_DISTINCT = 3


def _is_degenerate(text: str) -> bool:
    visible = "".join(text.split())
    return len(visible) >= _DEGENERATE_MIN_CHARS and len(set(visible)) <= _DEGENERATE_MAX_DISTINCT


def _release_vision_model(provider) -> None:
    """실패한 뒤에는 그림 모델을 내린다. 한 번 깨지면 다시 올릴 때까지 모든 그림에서 깨졌다."""
    if provider is None:
        return
    try:
        provider.release()
    except Exception:
        logger.exception("could not release the local vision model")


def _has_position(bbox) -> bool:
    return bool(bbox) and any(value for value in bbox)


def _figure_anchor(page, region):
    """그림 바로 앞에 오는 글 조각을 찾는다(전체 점검 2-1). 예전에는 그림의 글을 쪽 끝에 붙여서
    설명 문단과 떨어졌다. 위치를 아는 조각 가운데 윗변이 그림 윗변보다 위에 있는 마지막 조각 뒤에 넣는다.
    돌려주는 값: 조각(그 뒤에 넣는다), "start"(쪽 맨 앞), None(위치를 몰라 쪽 끝에 붙인다).
    좌표가 없는 형식(HWP·HWPX)은 어댑터가 정해 둔 자리(region.anchor, 그림이 들어 있던 문단)를 쓴다(2026-11-23)."""
    anchor = getattr(region, "anchor", None)
    if anchor == "start":
        return "start"
    if anchor is not None and any(block is anchor for block in page.text_blocks):
        return anchor
    if not _has_position(getattr(region, "bbox", None)):
        return None
    positioned = [block for block in page.text_blocks if _has_position(block.bbox)]
    if not positioned:
        return None
    top = region.bbox[1]
    # Docling은 왼쪽 아래가 원점인 좌표(top > bottom)를 줄 때가 있다. 그때는 값이 클수록 위쪽이다
    is_bottom_origin = region.bbox[1] > region.bbox[3]
    above = [
        block for block in positioned
        if (block.bbox[1] >= top if is_bottom_origin else block.bbox[1] <= top)
    ]
    return above[-1] if above else "start"


def _insert_figure_block(page, block, anchor, placed_after: dict) -> None:
    """같은 조각 뒤에 그림이 여럿 오면 문서 순서대로 차례로 놓는다."""
    if anchor is None:
        page.text_blocks.append(block)
        return
    is_start = isinstance(anchor, str)
    key = (id(page), "start") if is_start else id(anchor)
    previous = placed_after.get(key)
    if previous is not None:
        index = next(i for i, item in enumerate(page.text_blocks) if item is previous) + 1
    elif is_start:
        index = 0
    else:
        index = next(i for i, item in enumerate(page.text_blocks) if item is anchor) + 1
    page.text_blocks.insert(index, block)
    placed_after[key] = block


def _recognize_figure_text(png_bytes: bytes, vision_options: dict) -> str:
    """Cloud VLM first (BYOK key registered — same opt-in as scan OCR), then
    local Tesseract. Returns "" when neither produces anything."""
    backend = vision_options.get("vision_backend")
    api_key = vision_options.get("vision_api_key")
    if backend and api_key:
        try:
            from app.pipeline.adapters.pdf_adapter import _VISION_MODEL_BY_BACKEND
            from app.services.llm import get_llm_provider

            model_key = _VISION_MODEL_BY_BACKEND.get(backend)
            if model_key:
                provider = get_llm_provider(model_key, api_key=api_key)
                text = provider.generate_vision("", png_bytes, "image/png", _FIGURE_VISION_PROMPT)
                if text and text.strip():
                    return text.strip()
        except Exception:
            logger.exception("figure VLM recognition failed; falling back to Tesseract")
    local_text = _describe_figure_locally(png_bytes)
    if local_text:
        return local_text
    try:
        import io

        import pytesseract
        from PIL import Image

        from app.pipeline.adapters.pdf_adapter import _TESSERACT_CONFIG, _preprocess_for_ocr

        from app.pipeline.ocr_cleanup import drop_low_confidence_lines

        image = _preprocess_for_ocr(Image.open(io.BytesIO(png_bytes)))
        text = pytesseract.image_to_string(image, lang="kor+eng", config=_TESSERACT_CONFIG).strip()
        # 차트 그림에서 나온 "wise waso22 45" 같은 저신뢰 줄은 그림 글에서 뺀다(2026-11-23)
        return drop_low_confidence_lines(text, _figure_line_confidences(image, pytesseract))
    except Exception:
        logger.exception("figure Tesseract OCR failed")
        return ""


def _figure_line_confidences(image, pytesseract) -> list[float]:
    """image_to_data의 줄(block, par, line)마다 단어 신뢰도 평균. image_to_string의 빈 줄이 아닌 줄과 순서가 같다."""
    from app.pipeline.adapters.pdf_adapter import _TESSERACT_CONFIG

    data = pytesseract.image_to_data(
        image, lang="kor+eng", config=_TESSERACT_CONFIG, output_type=pytesseract.Output.DICT,
    )
    lines: list[tuple[tuple, list[float]]] = []
    for i, word in enumerate(data["text"]):
        if not word.strip():
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        if not lines or lines[-1][0] != key:
            lines.append((key, []))
        lines[-1][1].append(max(float(data["conf"][i]), 0.0))
    return [sum(values) / len(values) for _key, values in lines]


def _has_native_figure_text(native_text: str | None) -> bool:
    return bool(native_text) and len(native_text.strip()) >= _FIGURE_MIN_MEANINGFUL_CHARS


def _cap_figures_needing_recognition(document_id: str, parsed, candidates: list, cap: int) -> list:
    """원본 글이 있는 그림은 모두 두고, 이미지 인식이 필요한 그림만 앞에서부터 cap 개 남긴다(문서 순서 유지)."""
    needing = sum(1 for c in candidates if not _has_native_figure_text(c[2]))
    if needing <= cap:
        return candidates
    logger.info(
        "figure recognition capped",
        extra={"document_id": document_id, "total": needing, "cap": cap},
    )
    parsed.warnings.append(
        f"이미지 인식이 필요한 그림 {needing}개 가운데 앞의 {cap}개만 인식했습니다. "
        "텍스트 추출 블록의 '그림 인식 상한'을 올리면 더 읽습니다."
    )
    kept, recognized = [], 0
    for candidate in candidates:
        if _has_native_figure_text(candidate[2]):
            kept.append(candidate)
        elif recognized < cap:
            kept.append(candidate)
            recognized += 1
    return kept


def _recognize_document_images(
    document_id: str, parsed, vision_options: dict, max_figures: int | None = None,
) -> list[dict]:
    """Filters/dedupes adapter-extracted embedded images, recognizes their
    content (VLM or Tesseract), stores each as PNG in the artifacts bucket,
    and appends "[그림 N] ..." text blocks to the source page so figure content
    flows into chunking/embedding. Returns Document.images records."""
    import hashlib
    import io

    from PIL import Image

    from app.pipeline.adapters.base import RawTextBlock
    from app.pipeline.ocr_cleanup import figure_text_for_body
    from app.services.storage import storage_service

    candidates: list[tuple] = []  # (RawPage, png_bytes, native_text, anchor, element_id)
    seen_hashes: set[str] = set()
    for page in parsed.pages:
        for region in page.image_regions:
            data = region.image_bytes
            if not data or len(data) < _FIGURE_MIN_BYTES:
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            try:
                image = Image.open(io.BytesIO(data))
                width, height = image.size
            except Exception:
                logger.debug("이미지 디코드 실패 — 그림 후보에서 제외", exc_info=True,
                             extra={"document_id": document_id})
                continue
            if width < _FIGURE_MIN_DIMENSION or height < _FIGURE_MIN_DIMENSION:
                continue
            buf = io.BytesIO()
            try:
                # Transparent pixels must become white, not black: a bare
                # RGB convert maps alpha to black, which both hurts Tesseract
                # and renders charts on a black card in the 그림 tab.
                if image.mode in ("RGBA", "LA", "P"):
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.split()[-1])
                    image = background
                else:
                    image = image.convert("RGB")
                image.save(buf, format="PNG")
            except Exception:
                logger.debug("이미지 PNG 변환 실패 — 그림 후보에서 제외", exc_info=True,
                             extra={"document_id": document_id})
                continue
            # 그림 글을 넣기 전에 자리를 정해 둔다. 넣으면서 찾으면 먼저 넣은 그림 글에 밀린다
            candidates.append((page, buf.getvalue(), region.native_text, _figure_anchor(page, region),
                               region.element_id))

    # 블록 설정(max_figures)이 있으면 그 값을, 없으면 기본 상한을 쓴다(전체 점검 2-1).
    # 상한은 이미지 인식(OCR·VLM)이 필요한 그림에만 건다. 원본 텍스트 레이어 글이 있는 그림은 인식 비용이 없는데,
    # 예전에는 이런 그림도 41번째부터 글이 통째로 버려졌다(UIUX 가이드라인 그림 673개 중 40개만, 2026-11-20).
    cap = max_figures if max_figures is not None and max_figures >= 0 else _FIGURE_MAX_COUNT
    candidates = _cap_figures_needing_recognition(document_id, parsed, candidates, cap)

    records: list[dict] = []
    placed_after: dict = {}
    for figure_no, (page, png_bytes, native_text, anchor, element_id) in enumerate(candidates, 1):
        # 그림 안에 원본 텍스트 레이어가 있으면(차트 라벨·수치) 이미지 OCR 보다 정확하므로 그것을 쓴다.
        if native_text and len(native_text.strip()) >= _FIGURE_MIN_MEANINGFUL_CHARS:
            text = native_text.strip()
            body_text = text
        else:
            text = _recognize_figure_text(png_bytes, vision_options)
            # 이미지 인식 결과의 잡음 줄은 본문(색인)에 넣지 않는다. 인식 원문은 그림 기록에 그대로 둔다.
            body_text = figure_text_for_body(text)
        storage_key = f"images/{document_id}/{figure_no}.png"
        storage_service.upload_file(
            settings.minio_bucket_artifacts, storage_key, png_bytes, "image/png"
        )
        records.append(
            {"page_number": page.page_number, "storage_key": storage_key, "text": text}
        )
        if len(body_text) >= _FIGURE_MIN_MEANINGFUL_CHARS:
            figure_block = RawTextBlock(
                text=f"[그림 {figure_no}]\n{body_text}",
                page_number=page.page_number,
                block_type="image",
                # Docling 그림 요소 id를 이어받아야 구조 노드가 이 글의 위치를 갖고 청크에 들어간다(2026-11-20)
                element_id=element_id,
            )
            _insert_figure_block(page, figure_block, anchor, placed_after)
    return records


def _start_analysis(db, doc) -> None:
    """처리가 끝난 문서를 분석한다. 컬렉션의 분석 워크플로우(없으면 표준 분석 워크플로우)를 그대로 따른다
    (workflow.start_auto_analysis, 2026-11-20). 예전에는 요약, 메타데이터 작업을 직접 보냈다."""
    from app.pipeline.tasks.workflow import start_auto_analysis

    start_auto_analysis(db, doc)


@celery_app.task(name="tasks.continue_processing", queue="embed", bind=True, max_retries=3)
def continue_processing(self, document_id: str, edited_text: str | None = None) -> dict:
    from app.db.models.document import Document
    from app.db.session import get_sync_db
    from app.pipeline.job_tracker import complete_job, fail_job, start_job
    from app.services.embedding import get_embedding_provider
    from app.services.qdrant_service import qdrant_service

    db = get_sync_db()
    current_job = None
    try:
        doc = db.get(Document, document_id)
        if doc is None:
            return {"document_id": document_id, "status": "NOT_FOUND"}

        if edited_text is not None:
            doc.parsed_text = edited_text
            # page_map was built against the previous text's character offsets;
            # it no longer corresponds to this text, and an edit gives us no
            # reliable way to infer new page boundaries. Clear it so citations
            # show no page number rather than silently pointing at the wrong
            # page — see the caveat in Document.page_map's docstring.
            doc.page_map = None

        embedding_model, chunk_max_tokens, chunk_min_tokens, chunk_overlap_tokens, chunk_strategy = (
            _resolve_collection_settings(db, doc)
        )
        full_text = doc.parsed_text or ""

        current_job = start_job(db, document_id, "CHUNK")
        doc.status = "CHUNKING"
        doc.updated_at = datetime.utcnow()
        db.commit()

        # Semantic chunking needs the embedding model before the CHUNK stage —
        # the provider is resident on this worker, so early init is cheap.
        provider = get_embedding_provider(embedding_model)
        if chunk_strategy == "semantic":
            chunk_spans = _chunk_text_semantic(
                full_text,
                provider,
                max_chars=chunk_max_tokens,
                min_chars=chunk_min_tokens,
            )
        else:
            chunk_spans = _chunk_text(
                full_text,
                max_chars=chunk_max_tokens,
                overlap=chunk_overlap_tokens,
                min_chars=chunk_min_tokens,
            )
        strategy_label_pre = " (의미 기준)" if chunk_strategy == "semantic" else ""
        complete_job(db, current_job, f"{len(chunk_spans)}개 청크 생성{strategy_label_pre}")

        # 정제 단계 (문서데이터 전처리 방안.md §8) — chunk boundaries were
        # computed on the raw text above, so cleaning per-chunk here keeps
        # page_number attribution intact while the RAG store gets clean text.
        current_job = start_job(db, document_id, "NORMALIZE")
        doc.status = "NORMALIZING"
        doc.updated_at = datetime.utcnow()
        db.commit()
        cleaned_spans = []
        dropped_empty = 0
        for text, start, end in chunk_spans:
            cleaned = _clean_rag_text(text)
            if cleaned:
                cleaned_spans.append((cleaned, start, end))
            else:
                dropped_empty += 1
        chunk_spans = cleaned_spans
        complete_job(
            db, current_job,
            f"텍스트 정제 완료 ({dropped_empty}개 빈 청크 제거)" if dropped_empty else "텍스트 정제 완료",
        )

        chunks = [text for text, _start, _end in chunk_spans]
        if not chunks:
            complete_job(db, current_job, "청크 없음 (빈 문서)")
            doc.status = "INDEXED"
            doc.updated_at = datetime.utcnow()
            db.commit()
            # v3 마일스톤 7: 처리 중이던 새 버전이면 지금 현재 버전으로 올리고 이전 버전을 검색에서 뺀다
            from app.services.document_lifecycle import promote_on_indexed_sync

            promote_on_indexed_sync(db, doc)
            _start_analysis(db, doc)
            return {"document_id": document_id, "status": "INDEXED", "chunks": 0}
        current_job = start_job(db, document_id, "EMBED")
        doc.status = "EMBEDDING"
        doc.updated_at = datetime.utcnow()
        db.commit()

        qdrant_service.init_collection(settings.qdrant_collection_name, provider.dimension)

        vectors = provider.embed(chunks)
        complete_job(db, current_job, f"{len(vectors)}개 벡터 생성 ({provider.dimension}차원)")

        from app.services.access_payload import access_payload_sync

        access_fields = access_payload_sync(db, document_id)
        points = [
            {
                "id": str(uuid.uuid4()),
                "vector": vec,
                "payload": {
                    "document_id": document_id,
                    "collection_id": str(doc.collection_id) if doc.collection_id else None,
                    "chunk_index": i,
                    "text": chunk,
                    "filename": doc.original_filename,
                    "page_number": _page_number_for_offset(doc.page_map, start_offset),
                    "tags": doc.tags or [],
                    # v3 권한 사본(sec_rank/acl/owner_id/collection_id) — 정본은 Postgres.
                    **access_fields,
                },
            }
            for i, ((chunk, start_offset, _end_offset), vec) in enumerate(
                zip(chunk_spans, vectors, strict=True)
            )
        ]

        current_job = start_job(db, document_id, "UPLOAD")
        doc.status = "UPLOADING"
        doc.updated_at = datetime.utcnow()
        db.commit()

        # 이전 실행의 벡터는 새 벡터가 준비된 이 시점에야 지운다. 청킹/임베딩 단계에서
        # 실패해도 기존 인덱스가 그대로 남도록 하고, 지우지 않으면 새 UUID로
        # upsert되어 오래된 중복 청크가 함께 검색된다(컬렉션 설정 변경 재처리 등).
        qdrant_service.delete_by_document(settings.qdrant_collection_name, document_id)
        qdrant_service.upsert_points(settings.qdrant_collection_name, points)
        complete_job(db, current_job, f"Qdrant 업로드 완료 ({len(points)}개 포인트)")

        doc.status = "INDEXED"
        doc.updated_at = datetime.utcnow()
        db.commit()
        # v3 마일스톤 7: 처리 중이던 새 버전이면 지금 현재 버전으로 올리고 이전 버전을 검색에서 뺀다
        from app.services.document_lifecycle import promote_on_indexed_sync

        promote_on_indexed_sync(db, doc)
        _start_analysis(db, doc)

        return {"document_id": document_id, "status": "INDEXED", "chunks": len(chunks)}

    except Exception as exc:
        logger.exception(
            "continue_processing failed",
            extra={"document_id": document_id, "retries": self.request.retries},
        )
        db.rollback()
        try:
            if current_job is not None:
                fail_job(db, current_job, str(exc))
            doc = db.get(Document, document_id)
            if doc:
                doc.status = "FAILED"
                doc.error_message = str(exc)[:500]
                doc.updated_at = datetime.utcnow()
                db.commit()
        except Exception:
            logger.exception(
                "continue_processing: failed to record failure state",
                extra={"document_id": document_id},
            )
        raise self.retry(exc=exc, countdown=30)
    finally:
        db.close()
