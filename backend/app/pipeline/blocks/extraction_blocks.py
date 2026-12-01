"""입력·추출 블록: 파일검증/형식판별/텍스트추출/OCR — 통합 설계서 §3.3①~④.

These replace the front end of the retired fixed pipeline (parse_document,
app/pipeline/tasks/pipeline.py). They call the exact same adapter/helper
functions parse_document used to call, just from a block's run() instead of
a Celery task body, so extraction behavior is unchanged from before the
cutover — only the orchestration moved.
"""
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from app.pipeline.blocks.base import BaseBlock, BlockContext, BlockExecutionError, BlockResult
from app.pipeline.formats import SUPPORTED_SUFFIXES

logger = logging.getLogger(__name__)

_DEFAULT_ALLOWED_EXTENSIONS = sorted(SUPPORTED_SUFFIXES)
# PDF-only has_text_layer heuristic (format_detect) — sample the first few
# pages rather than the whole document so detection stays cheap; a scanned
# PDF has ~0 extractable chars on every page, a real one has plenty on any.
_PDF_SAMPLE_PAGES = 3
_PDF_TEXT_LAYER_MIN_CHARS = 20


class FileValidateConfig(BaseModel):
    max_file_size_mb: float = 100.0
    allowed_extensions: list[str] = _DEFAULT_ALLOWED_EXTENSIONS
    reject_encrypted: bool = True
    reject_duplicates: bool = True
    max_pages: int = 1000
    scan_malware: bool = False


def _pdf_page_count(minio_key: str) -> int | None:
    """원본 PDF의 쪽수. 파일을 열 수 없으면 None을 돌려주고, 그 판단은 다음 블록(형식 판별)에 맡긴다."""
    from app.core.config import settings
    from app.services.storage import storage_service

    try:
        from app.pipeline.adapters.pdf_backend import PdfFile

        data = storage_service.download_file(settings.minio_bucket_originals, minio_key)
        with PdfFile(data) as pdf:
            return pdf.page_count()
    except Exception:  # noqa: BLE001 - 깨졌거나 암호화된 파일은 형식 판별 블록이 사유와 함께 거부한다
        return None


class FileValidateBlock(BaseBlock):
    @property
    def block_type(self) -> str:
        return "file_validate"

    @property
    def category(self) -> str:
        return "입력·추출"

    @property
    def config_schema(self):
        return FileValidateConfig

    def run(self, context: BlockContext) -> BlockResult:
        from app.db.models.document import Document
        from app.db.session import get_sync_db

        if not context.document_id:
            raise ValueError("실행할 문서가 지정되지 않았습니다.")

        cfg = FileValidateConfig(**(context.config or {}))
        db = get_sync_db()
        try:
            doc = db.get(Document, context.document_id)
            if doc is None:
                raise ValueError("지정된 문서를 찾을 수 없습니다.")

            checks: list[dict] = []
            suffix = Path(doc.filename).suffix.lower()
            ext_ok = suffix in {e.lower() for e in cfg.allowed_extensions}
            checks.append({"name": "extension", "ok": ext_ok, "detail": suffix})
            if not ext_ok:
                raise BlockExecutionError(
                    f"지원하지 않는 파일 형식입니다: {suffix or '알 수 없음'}",
                    error_code="FILE_UNSUPPORTED", permanent=True,
                )

            size_mb = doc.file_size / (1024 * 1024)
            size_ok = size_mb <= cfg.max_file_size_mb
            checks.append({"name": "file_size", "ok": size_ok, "detail": f"{size_mb:.1f}MB"})
            if not size_ok:
                raise BlockExecutionError(
                    f"파일 크기 초과: {size_mb:.1f}MB > {cfg.max_file_size_mb}MB",
                    error_code="FILE_UNSUPPORTED", permanent=True,
                )

            if cfg.reject_duplicates:
                dup = db.query(Document).filter(
                    Document.file_hash == doc.file_hash,
                    Document.id != doc.id,
                    Document.collection_id == doc.collection_id,
                ).first()
                checks.append({
                    "name": "duplicate", "ok": dup is None,
                    "detail": str(dup.id) if dup else None,
                })

            # max_pages: 설정만 있고 적용되지 않던 것을 연결했다(2026-11-16). PDF만 쪽수를 미리 알 수 있다.
            # 통과했을 때는 출력에 항목을 더하지 않는다. 출력이 바뀌면 뒤 블록의 캐시가 전부 무효가 된다.
            if suffix == ".pdf":
                pages = _pdf_page_count(doc.minio_key)
                if pages is not None and pages > cfg.max_pages:
                    raise BlockExecutionError(
                        f"페이지 수 초과: {pages}쪽 > {cfg.max_pages}쪽",
                        error_code="FILE_UNSUPPORTED", permanent=True,
                    )

            # reject_encrypted: 암호화 여부는 파일을 열어 보는 형식 판별 블록이 검사한다.
            # scan_malware: no-op placeholder,
            # no ClamAV integration exists yet (설계서 §3.3① "연동 여지").
            if cfg.scan_malware:
                checks.append({
                    "name": "malware_scan", "ok": True, "skipped": True,
                    "detail": "검사 엔진이 연결되어 있지 않아 검사하지 않았습니다",
                })

            return BlockResult(output={"passed": True, "checks": checks, "document_id": str(doc.id)})
        finally:
            db.close()


class FormatDetectConfig(BaseModel):
    pass


def _detect_pdf_signals(path: Path) -> tuple[bool, bool, float]:
    """Best-effort has_text_layer/is_encrypted/confidence for PDFs, sampling
    the first few pages. Non-PDF formats never reach this — DOCX/HWP/HWPX
    have no scanned-image variant, so callers treat them as has_text_layer."""
    import pdfplumber

    try:
        with pdfplumber.open(path) as pdf:
            sample = pdf.pages[:_PDF_SAMPLE_PAGES]
            text_chars = sum(len((p.extract_text() or "").strip()) for p in sample)
            has_text_layer = text_chars >= _PDF_TEXT_LAYER_MIN_CHARS
            confidence = 1.0 if has_text_layer else min(1.0, text_chars / (_PDF_TEXT_LAYER_MIN_CHARS * 5))
            return has_text_layer, False, confidence
    except Exception as exc:
        if "password" in str(exc).lower() or "encrypt" in str(exc).lower():
            return False, True, 0.0
        return True, False, 0.5


def resolve_extract_engine(engine: str, path: Path, mime_type: str) -> tuple[str, str | None]:
    """설정값(auto/docling/legacy)을 실제로 쓸 엔진(docling/legacy)과 안내 문구로 해석한다.

    Docling 은 비트맵 영역에만 OCR 을 돌려, 글자가 윤곽선·이미지 한 장인 스캔 PDF 는 거의 빈 텍스트가
    된다(실측: 스캔 공고문 전 페이지 텍스트 0자). 그래서 "auto" 는 텍스트 레이어가 있으면 Docling(표·구조
    요소), 없으면 전면 OCR 을 하는 legacy(pdf_adapter) 로 보낸다. 명시적 "docling" 은 따르되 스캔본이면 경고한다.
    PDF 가 아니면 엔진 값과 무관하게 legacy 어댑터다(DOCX/HWP/HWPX)."""
    is_pdf = path.suffix.lower() == ".pdf" or mime_type == "application/pdf"
    if not is_pdf:
        return "legacy", None
    if engine == "legacy":
        return "legacy", None
    has_text_layer, is_encrypted, _ = _detect_pdf_signals(path)
    if is_encrypted:
        return "docling", None
    if has_text_layer:
        # 앞 몇 쪽에만 글자 층이 있고 본문 쪽 글자는 윤곽선으로 그린 PDF 는 Docling 이 본문을 못 읽는다(만도 보고서,
        # 2026-11-25). 자동 모드에서 그런 쪽이 많으면 쪽마다 글자 층과 OCR 을 고르는 전면 OCR 엔진으로 보낸다
        if engine == "auto" and _outline_text_share(path) >= _OUTLINE_TEXT_SHARE_FOR_OCR:
            return "legacy", (
                "글자를 윤곽선으로 그린 쪽이 많은 PDF 라 Docling 대신 전면 OCR 엔진으로 처리했습니다. "
                "글자 층이 있는 쪽은 글자 층을 그대로 씁니다."
            )
        return "docling", None
    if engine == "docling":
        return "docling", (
            "텍스트 레이어가 없는 스캔 PDF 인데 Docling 이 선택돼 텍스트를 거의 읽지 못할 수 있습니다. "
            "추출 엔진을 '자동'으로 바꾸면 전면 OCR 로 처리합니다."
        )
    return "legacy", "텍스트 레이어가 없는 스캔 PDF 라 Docling 대신 전면 OCR 엔진으로 처리했습니다."


# 윤곽선 글자 쪽이 이 비율 이상이면 자동 모드가 전면 OCR 엔진을 쓴다. 실측에서 본문을 잃은 문서는 45~82%,
# 글자 층 문서는 1% 미만이었다(UIUX 가이드라인 988쪽 가운데 8쪽)
_OUTLINE_TEXT_SHARE_FOR_OCR = 0.3


def _outline_text_share(path: Path) -> float:
    from app.pipeline.adapters.pdf_outline_text import outline_text_share

    return outline_text_share(path)


# 글자 층 글이 이보다 적으면(스캔 문서) 문서 어휘로 OCR 낱말을 바로잡지 않는다
_MIN_VOCABULARY_CHARS = 200


def _pdf_native_text(path: Path) -> str:
    """PDF 글자 층의 글 전체. PDF 가 아니거나 열지 못하면 빈 문자열."""
    if path.suffix.lower() != ".pdf":
        return ""
    try:
        from app.pipeline.adapters.pdf_backend import PdfFile, page_text

        texts: list[str] = []
        with PdfFile(path) as pdf:
            for page_no in range(1, pdf.page_count() + 1):
                with pdf.page(page_no) as page:
                    texts.append(page_text(page))
        return "\n".join(texts)
    except Exception:  # noqa: BLE001 - 어휘 교정은 보조 단계다. 못 읽으면 건너뛴다
        logger.debug("PDF 글자 층을 읽지 못해 OCR 어휘 교정을 건너뛴다", exc_info=True)
        return ""


def _is_scanned_pdf_run(path: Path, engine: str, routing_note: str | None) -> bool:
    """자동 엔진이 글자 층이 없는 PDF를 전면 OCR로 돌린 경우인가. 그때만 안내 문구가 붙는다."""
    return path.suffix.lower() == ".pdf" and engine == "legacy" and routing_note is not None


class FormatDetectBlock(BaseBlock):
    @property
    def block_type(self) -> str:
        return "format_detect"

    @property
    def category(self) -> str:
        return "입력·추출"

    @property
    def config_schema(self):
        return FormatDetectConfig

    def run(self, context: BlockContext) -> BlockResult:
        from app.core.config import settings
        from app.db.models.document import Document
        from app.db.session import get_sync_db
        from app.pipeline.adapters import UnsupportedFileTypeError, get_adapter
        from app.services.storage import storage_service

        db = get_sync_db()
        try:
            doc = db.get(Document, context.document_id)
            if doc is None:
                raise ValueError("지정된 문서를 찾을 수 없습니다.")

            raw_bytes = storage_service.download_file(settings.minio_bucket_originals, doc.minio_key)
            with tempfile.NamedTemporaryFile(suffix=Path(doc.filename).suffix, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                try:
                    tmp.write(raw_bytes)
                except BaseException:
                    # 디스크 부족 등으로 쓰기가 실패해도 delete=False 임시파일이 남지 않게 한다.
                    tmp_path.unlink(missing_ok=True)
                    raise
            try:
                try:
                    adapter = get_adapter(tmp_path, doc.mime_type or "")
                except UnsupportedFileTypeError as exc:
                    raise BlockExecutionError(
                        str(exc), error_code="FILE_UNSUPPORTED", permanent=True
                    ) from exc

                has_text_layer, is_encrypted, confidence = True, False, 1.0
                if tmp_path.suffix.lower() == ".pdf":
                    has_text_layer, is_encrypted, confidence = _detect_pdf_signals(tmp_path)
            finally:
                tmp_path.unlink(missing_ok=True)

            if is_encrypted:
                raise BlockExecutionError(
                    "암호화된 파일은 처리할 수 없습니다.", error_code="FILE_ENCRYPTED", permanent=True
                )

            return BlockResult(output={
                "document_id": str(doc.id),
                "detected_file_type": type(adapter).__name__.replace("Adapter", "").lower(),
                "detected_mime_type": doc.mime_type,
                "is_scanned_document": not has_text_layer,
                "has_text_layer": has_text_layer,
                "is_encrypted": is_encrypted,
                "confidence": confidence,
            })
        finally:
            db.close()


class TextExtractConfig(BaseModel):
    extract_tables: bool = True
    extract_images: bool = True
    recognize_figures: bool = True
    max_figures: int = 40
    # Exclude detected running headers/footers from parsed_text (chunking/
    # citations/RAG never see repeated page furniture).
    exclude_headers_footers: bool = True
    # PDF 전용(선 없는 정렬 기반 표 검출). 표가 거의 없는 문서군에서는 매 페이지
    # 추가 클러스터링 비용을 아끼려고 끌 수 있게 노출한다. 끄면 이 표들은 그냥
    # 일반 본문 텍스트로 남는다.
    detect_implicit_tables: bool = True
    # Document.extraction_layout(줄 단위 폰트/스타일 신호) 계산 자체를 끈다.
    # 끄면 structure_analyze는 항상 정규식-only 폴백 경로로만 동작한다
    # (extraction_layout이 없는 문서와 동일하게 처리).
    extract_font_signals: bool = True
    # "auto"(기본): 텍스트 레이어가 있는 PDF 는 Docling, 스캔 PDF 는 전면 OCR(legacy).
    # "docling"/"legacy"는 강제 선택. DOCX/HWP/HWPX는 이 값과 무관하게 항상 기존 어댑터.
    engine: str = "auto"
    # 스캔 PDF에서 표와 그림을 따로 찾아 덧붙인다(전체 점검 1-3). 본문은 전면 OCR 결과를 그대로 쓴다.
    # 쪽마다 레이아웃 인식을 한 번 더 하므로 처리 시간이 늘어난다(27쪽에 약 90초 실측)
    scan_layout: bool = True


# Repeated-position clustering thresholds — a line counts as a running
# header/footer only if it recurs, verbatim, near the same margin on most
# pages; a one-off top/bottom line (e.g. a section's last sentence wrapping
# to the page bottom) must NOT be caught by this.
_HEADER_ZONE_PCT = 0.1
_FOOTER_ZONE_PCT = 0.85
_MIN_REPEAT_CONSISTENCY = 0.6
_FOOTNOTE_MARKER_RE = re.compile(r"^\s*(\d+[\)\.]|\*|†|‡)\s*\S")


def _detect_header_footer_footnote_lines(parsed) -> set[str]:
    """Cross-page repeated-position clustering over metadata["line_layout"]
    (문서 파싱 고도화 Phase 1). Tags each line entry's "role" key in place
    ("header" | "footer" | "footnote" | None) for Phase 2's structure
    analysis to consume later, and returns the set of stripped line texts
    that qualify as running headers/footers (candidates for exclusion from
    parsed_text — footnotes are page-specific, not excluded, just tagged).
    A no-op (returns empty set, tags nothing) when the adapter didn't supply
    line_layout — i.e. HWP/HWPX, or any format without bbox+page geometry."""
    line_layout = parsed.metadata.get("line_layout") or []
    if not line_layout or parsed.page_count < 2:
        return set()

    page_heights = {p.page_number: p.height for p in parsed.pages}
    occurrences: dict[str, set[int]] = {}
    for line in line_layout:
        line["role"] = None
        bbox, page_num = line.get("bbox"), line.get("page_number")
        height = page_heights.get(page_num)
        if not bbox or not height:
            continue
        _, top, _, bottom = bbox
        y_mid_pct = ((top + bottom) / 2) / height
        if y_mid_pct < _HEADER_ZONE_PCT or y_mid_pct > _FOOTER_ZONE_PCT:
            text = line["text"].strip()
            if text:
                occurrences.setdefault(text, set()).add(page_num)

    threshold = max(2, int(parsed.page_count * _MIN_REPEAT_CONSISTENCY))
    repeated = {text for text, pages in occurrences.items() if len(pages) >= threshold}

    for line in line_layout:
        bbox, page_num = line.get("bbox"), line.get("page_number")
        height = page_heights.get(page_num)
        if not bbox or not height:
            continue
        _, top, _, bottom = bbox
        y_mid_pct = ((top + bottom) / 2) / height
        text = line["text"].strip()
        if text in repeated:
            line["role"] = "header" if y_mid_pct < _HEADER_ZONE_PCT else "footer"
        elif y_mid_pct > _FOOTER_ZONE_PCT and _FOOTNOTE_MARKER_RE.match(line["text"]):
            line["role"] = "footnote"

    return repeated


def _strip_excluded_lines(text: str, excluded: set[str]) -> str:
    if not excluded:
        return text
    return "\n".join(line for line in text.split("\n") if line.strip() not in excluded)


def _assemble_full_text(pages, excluded_lines: set[str]) -> tuple[str, dict[str, tuple[int, int]]]:
    """`doc.parsed_text`가 될 최종 문자열과, 그 문자열 안에서 각 `element_id`가
    차지하는 (span_start, span_end) 오프셋을 함께 계산한다. 반환된 문자열은
    반드시 `"\\n\\n".join(...)`으로 조립되므로, structure_analyze가 elements
    경로에서 줄 단위 fuzzy 매칭 없이 정확한 span으로 DocumentNode를 만들 수
    있다. NUL 제거는 각 조각 단위로 먼저 해서 오프셋이 최종 문자열과
    어긋나지 않게 한다."""
    full_text_parts: list[str] = []
    element_spans: dict[str, tuple[int, int]] = {}
    cursor = 0
    for page in pages:
        for block in page.text_blocks:
            block_text = _strip_nul_bytes(_strip_excluded_lines(block.text, excluded_lines))
            if not block_text.strip():
                continue
            if full_text_parts:
                cursor += 2  # "\n\n" separator inserted by the join below
            start = cursor
            cursor += len(block_text)
            if block.element_id:
                element_spans[block.element_id] = (start, cursor)
            full_text_parts.append(block_text)
    return "\n\n".join(full_text_parts), element_spans


def _page_map_for_assembly(pages, excluded_lines: set[str]) -> list[list[int]]:
    """`_assemble_full_text`와 똑같이 블록을 걸러 [[쪽 끝 위치, 쪽 번호], ...]를 만든다.

    예전에는 머리말·꼬리말을 지우기 전 블록 길이로 셌다(process._build_page_map). 지운 글자만큼 쪽 경계가
    parsed_text보다 뒤로 밀려, 988쪽 문서에서 청크 719개 중 130개만 쪽이 맞았다(2026-11-13)."""
    page_map: list[list[int]] = []
    cursor = 0
    current_page: int | None = None
    has_text = False
    for page in pages:
        for block in page.text_blocks:
            block_text = _strip_nul_bytes(_strip_excluded_lines(block.text, excluded_lines))
            if not block_text.strip():
                continue
            if current_page is None:
                current_page = page.page_number
            elif page.page_number != current_page:
                page_map.append([cursor, current_page])
                current_page = page.page_number
            if has_text:
                cursor += 2  # "\n\n" separator, same as _assemble_full_text
            has_text = True
            cursor += len(block_text)
    if current_page is not None:
        page_map.append([cursor, current_page])
    return page_map


_HANGUL_RE = re.compile(r"[가-힣]")
_LATIN_RE = re.compile(r"[a-zA-Z]")


# 글자(한글+영문) 중 한글 비중 기준 — 영문 기술용어가 많은 한국어 문서(AIDE 제안서 62%)도 한국어로 본다.
_KO_MIN_HANGUL_SHARE = 0.4
_EN_MAX_HANGUL_SHARE = 0.1


def _detect_language(text: str) -> str | None:
    """한글/영문 문자 비중 휴리스틱으로 문서 언어를 추정한다(메타 정보 생성
    설계서, 2026-07-23 Phase 1) — 한글이 글자의 40% 이상이면 "ko"(영문 용어가
    섞인 한국어 문서 포함), 10% 이하면 "en", 그 사이는 판단하지 않는다. 텍스트가
    비었거나 글자가 없으면(코드/숫자 위주 문서) None."""
    hangul = len(_HANGUL_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    if hangul == 0 and latin == 0:
        return None
    share = hangul / (hangul + latin)
    if share >= _KO_MIN_HANGUL_SHARE:
        return "ko"
    if share <= _EN_MAX_HANGUL_SHARE:
        return "en"
    return None


def _attach_element_spans(
    elements: list[dict], element_spans: dict[str, tuple[int, int]], full_text: str,
) -> list[dict]:
    """각 요소에 본문 위치(span_start, span_end)를 붙인 새 목록을 돌려준다. 위치가 없는 요소는 None이다.
    그림 요소는 그림 글 블록이 같은 id로 위치를 얻으므로, 비어 있던 글 칸도 그 위치의 글로 채운다.
    예전에는 그림 요소에 위치가 없어 그림 속 글이 어느 구조 노드에도 속하지 못하고 청크에서 빠졌다(2026-11-20)."""
    result: list[dict] = []
    for el in elements:
        span = element_spans.get(el.get("id"))
        updated = {**el, "span_start": span[0] if span else None, "span_end": span[1] if span else None}
        content = el.get("content") or {}
        if span and el.get("type") == "picture" and not (content.get("text") or "").strip():
            figure_text = full_text[span[0]:span[1]]
            updated["content"] = {**content, "text": figure_text, "markdown": figure_text}
        result.append(updated)
    return result


def _match_image_paths(elements: list[dict], image_records: list[dict]) -> None:
    """PICTURE 타입 element의 metadata.image_path를 Document.images(페이지
    번호로 색인된 storage_key)와 best-effort로 매치한다(메타 정보 생성
    설계서, 2026-07-23 Phase 3) — 어댑터의 extract() 시점에는 이미지 인식이
    아직 끝나지 않아 image_path를 채울 수 없으므로(항상 None), 인식이 끝난
    여기서 채운다. 같은 페이지에 이미지가 여러 개면 등장 순서대로 하나씩
    소진 — 완벽한 1:1 매칭 보장은 없다(문서화된 한계)."""
    by_page: dict[int | None, list[str]] = {}
    for record in image_records:
        by_page.setdefault(record.get("page_number"), []).append(record.get("storage_key"))
    for el in elements:
        if el.get("type") != "picture":
            continue
        candidates = by_page.get(el.get("page"))
        if candidates:
            el.setdefault("metadata", {})["image_path"] = candidates.pop(0)


def _strip_nul_bytes(value):
    """Postgres text/json 컬럼은 NUL(\\x00) 문자를 저장할 수 없다(문자열 리터럴이
    C 스타일 NUL-terminated이기 때문) — 스캔 품질이 낮거나 손상된 PDF 등에서
    추출된 텍스트에 섞여 들어오면 db.commit()이 통째로 실패한다(988페이지 문서
    재처리 중 실제로 발생, "This Session's transaction has been rolled back...
    A string literal cannot contain NUL (0x00) characters"). 저장 직전 한 곳에서
    재귀적으로 제거해 어떤 어댑터가 만들어낸 값이든 안전하게 만든다."""
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, list):
        return [_strip_nul_bytes(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_nul_bytes(v) for k, v in value.items()}
    return value


class TextExtractBlock(BaseBlock):
    @property
    def block_type(self) -> str:
        return "text_extract"

    @property
    def block_version(self) -> str:
        # Bumped: detect_implicit_tables/extract_font_signals are now real
        # config toggles forwarded to the adapter, not just always-on — the
        # same document can produce different output depending on config, so
        # a cached result keyed only by config_hash must still be safe (it is,
        # since config_hash already includes these new fields), but the
        # *shape* of a pre-upgrade cached result (no toggles considered) must
        # not replay as if it reflects the current config.
        #
        # 1.5.0: docx_adapter now walks the document body in true order
        # (paragraphs interleaved with tables) instead of emitting all
        # paragraph text before all table text — a cached pre-1.5.0 docx
        # result has content in the wrong order relative to the source and
        # must not be reused (문서 파싱 고도화 회고, 2026-07-23).
        #
        # 1.6.0: pdf_adapter's list-marker-vs-table heuristic no longer
        # requires column 2 to be long prose, and matches font-substituted
        # bullet glyphs / bare unpunctuated numbers as markers too — found by
        # reprocessing a real 988-page document and seeing numbered section
        # indexes with short labels ("01. 색상") still misdetected as tables.
        #
        # 1.7.0: new engine="docling" config option (PDF only) routes through
        # DoclingAdapter, which additionally populates Document.elements — a
        # cached pre-1.7.0 result never has elements set, so it must not be
        # replayed as if it reflects the current config (Docling 도입
        # 설계서, 2026-07-23 Phase 1).
        #
        # 1.8.0: doc.elements[*] now carries span_start/span_end computed
        # deterministically from the same offset math that builds full_text —
        # a cached pre-1.8.0 result's elements have no spans, so
        # structure_analyze (Phase 2) could not build DocumentNodes from them
        # correctly and must not treat such a cached result as current
        # (Docling 도입 설계서, 2026-07-23 Phase 2).
        #
        # 1.9.0: now also stamps Document.page_count/language — a cached
        # pre-1.9.0 result never set these, so it must not be replayed as if
        # it reflects the current config (메타 정보 생성 설계서, 2026-07-23
        # Phase 1).
        #
        # 1.10.0: doc.elements[*] now also carries order/is_caption/
        # table_rows/table_cols/image_path/style(always None) — a cached
        # pre-1.10.0 result's elements lack these keys (메타 정보 생성
        # 설계서, 2026-07-23 Phase 3).
        #
        # 1.11.0: docx_adapter/pdf_adapter now render table text via the
        # shared rows_to_markdown() (escaped cell newlines/pipes + header
        # separator row) instead of a naive " | ".join — a cached
        # pre-1.11.0 result's table text_blocks can have broken row
        # structure whenever a cell contains an embedded newline (9항목
        # 펀치리스트 #6, 2026-07-24).
        #
        # 1.12.0: docx_adapter/pdf_adapter now also extract
        # Document.document_created_at from file core properties/info dict —
        # a cached pre-1.12.0 result never set this (메타 정보 생성.txt 1절,
        # 2026-07-24).
        #
        # 1.13.0: docx_adapter/pdf_adapter's line_layout entries now also
        # carry font_name — a cached pre-1.13.0 result's line_layout lacks
        # this key, so structure_analyze's DocumentNode.style would be
        # missing font_name even though the document was actually re-parsed
        # (메타 정보 생성.txt 2절, 2026-07-24).
        #
        # 1.14.0: docling_adapter now sets pipeline_options.generate_picture_images
        # and passes real PNG bytes into RawImageRegion — previously image_bytes
        # was always None for docling-engine PDFs, so _recognize_document_images
        # silently skipped every picture and Document.images stayed empty even
        # though 구조/요소 tabs correctly showed picture elements (그림 탭 표출
        # 버그, 2026-07-25). A cached pre-1.14.0 docling result has no images and
        # must be reprocessed to pick this up.
        #
        # 1.15.0: docling_adapter now escalates low-text-coverage pages to the
        # same BYOK cloud-VLM-OCR path pdf_adapter.py already had (only when a
        # project/user has a registered OpenAI/Anthropic key — otherwise a
        # no-op, same as before). Docling's own VLM pipeline preset
        # (granite-docling-258M) was evaluated directly against a real
        # infographic-heavy Korean PDF and rejected — it produced repetition-
        # loop garbage and its model card doesn't support Korean at all
        # (Docling VLM 통합 조사, 2026-07-29). A cached pre-1.15.0 docling
        # result never attempted this escalation even when a key is now
        # registered, so it must be reprocessed to pick this up.
        #
        # 1.16.0: pdf_adapter가 칸 선이 불완전한 표(머리글·가운데 열만 칸이 닫히고 첫/셋째 열 본문에는
        # 칸 선이 없는 공고문 표 등)에서 어떤 셀에도 속하지 않는 글자를 본문에 남긴다 — 이전에는 표 영역
        # 전체를 본문에서 지워 그 글자가 통째로 사라졌다(실측: 공고문 2건에서 표 17개, 약 2,500자 손실).
        # 캐시된 1.15.0 이하 PDF 결과는 그 글자가 빠져 있어 재사용하면 안 된다.
        #
        # 1.17.0: (1) Tesseract 설정을 psm3+Otsu → psm4+회색조로 변경 — 실측(32쪽/56질문) F1 0.24→0.63,
        # 검색 hit@1 0.30→0.68, 글자 벌어짐(한 글자 토큰) 40%→5%. (2) engine=docling 인데 텍스트 레이어가
        # 없는 PDF 는 전면 OCR 어댑터로 우회. 캐시된 1.16.0 이하의 스캔 PDF 결과는 OCR 품질이 낮거나
        # 비어 있어 재사용하면 안 된다.
        #
        # 1.18.0: 엔진 선택지에 "auto"(기본) 추가 — 텍스트 레이어 유무로 Docling/전면 OCR 을 고른다. 명시적
        # "docling"은 더 이상 스캔 PDF 를 우회하지 않고 경고만 남긴다. 같은 설정 값의 의미가 바뀌었으므로
        # 캐시된 1.17.0 이하 결과를 재사용하면 안 된다.
        #
        # 1.18.1: OCR 본문을 image_to_data 단어 이어붙이기에서 image_to_string 결과로 교체(한글이
        # 음절 단위로 벌어지던 버그). 같은 입력의 OCR 텍스트가 달라지므로 1.18.0 캐시를 재사용하면
        # 안 된다 — 코드만 고치고 버전을 안 올리면 재처리해도 예전 결과가 그대로 나온다.
        #
        # 1.18.2: Docling 이 그림으로 분류한 영역 안의 글자를 원본 텍스트 레이어에서 그대로 읽어
        # 이미지 OCR 보다 먼저 쓴다(차트 라벨·수치가 깨진 OCR 조각이 되던 문제). 그림 텍스트가 달라진다.
        #
        # 1.19.0: Document.page_count 를 어댑터가 센 원본 쪽수로 기록(DOCX 는 미리보기 PDF 쪽수)하고, 원본
        # 제목 속성을 Document.source_title 로 남기며, 한글 비중 40% 이상이면 한국어로 판정하고, 사용자가
        # 고친 언어는 덮어쓰지 않는다 — 캐시된 이전 결과는 쪽수·제목 속성이 없고 언어 판정이 달랐다.
        #
        # 1.22.0: (2026-11-13 전처리 성능 검토) page_map 을 실제 조립 텍스트 기준으로 만들고, HWP/HWPX 표를
        # 문서 순서 자리에 두며 셀 안 문단을 " / "로 구분하고, Docling 표의 실제 머리글 행을 남기고, OCR 이 %를
        # 9·96으로 읽은 값을 고치고, 잡음뿐인 그림 인식 결과를 본문에서 뺀다 — 이전 캐시는 이 모두가 달랐다.
        # 1.23.0: (2026-11-16 전체 점검) 스캔 PDF의 표와 그림을 따로 찾아 덧붙인다(scan_layout).
        # XLSX, PPTX, TXT, MD, HTML, 이미지 형식을 받는다.
        # 1.26.0: 구형 HWP도 병합 칸 격자와 문단 서식(line_layout)을 채운다
        # 1.27.0: HTML 표의 rowspan/colspan을 지켜 열을 맞추고 합친 칸(spans)을 남긴다(이전엔 값이 엉뚱한 열로 밀렸다)
        # 1.28.0: Docling PDF 표 자리에 선으로 그린 표가 있으면 선 그대로 읽는다(안쪽 표 분리, 빠진 테두리 보충).
        # Docling 표는 합친 칸의 글을 열마다 복사하지 않는다(2026-11-17, 기계설비기술기준매뉴얼 실측).
        # 1.29.0: 가로 선 없이 한 칸에 쌓인 행(설계 외기온·습도 표의 도시 17곳)을 줄마다 행으로 나눈다(2026-11-19).
        # 1.29.1: 숫자 열이 하나뿐이면 다른 칸 줄이 짧을 때만 나누고, 날짜·절 번호는 숫자 칸으로 보지 않는다.
        # 1.30.0: 캡션 없는 표는 바로 위 "[별표 N] …"·"표 N …" 줄을 제목으로 받고, HTML 의 button·select 글은 버린다.
        # 1.31.0: Docling 목차(document_index)의 글을 원본 텍스트 레이어에서 줄마다 읽어 넣는다(예전에는 늘 빈 목차 노드).
        # 1.32.0: 구형 HWP 표 칸은 단 설정(ColumnSet) 안 문단과 칸 안 표의 글까지 읽는다(목차·세부내용 칸이 비던 문제).
        #         <head>·<body> 없는 HTML 의 첫 <header>(표지 제목)를 버리지 않는다.
        #         원본 글이 있는 그림은 그림 인식 상한(40개)과 관계없이 모두 받는다(2026-11-20).
        # 1.33.0: 선 표의 합친 칸을 칸 위치로 알아낸다. 합친 칸은 걸친 줄과 열마다 글을 둔다(표 폭 절반보다 넓은 칸은 첫
        #         열에만). "1Φ220V AC"가 NS형 세 종류 모두의 값으로 읽힌다. 두 줄 머리글은 열마다 한 줄로
        #         합친다. 양옆에 글이 있고 같은 x 에 긴 열 선이 있는 짧은 세로 구분선은 되살린다(KR S-03010 표 2,
        #         "NS형" 아래 세 칸이 한 칸이던 문제). 모든 줄이 빈 열과 글이 시작되지 않는 격자 줄은 뺀다(2026-11-20).
        # 1.33.1: 1.33.0 첫 배포는 가로로 합친 칸을 첫 열에만 뒀다. 그 결과가 캐시에 남지 않도록 올린다.
        # 1.34.0: 칸 안의 표(2행 2열 이상)를 HWP·HWPX·HTML 에서도 바깥 표 뒤에 별도 표로 낸다. 모든 형식에서
        #         바깥 칸에 "[칸 안의 표 k]" 표시를 남기고, 안쪽 표 제목에 들어 있던 칸의 행과 열을 적는다
        #         (NS-AM 검사매뉴얼 재질 규격표가 " / "로 이어진 글이 되던 문제, 2026-11-20).
        # 1.34.1: 1.34.0 은 안쪽 표 제목을 "[표 N]"과 같은 줄에 적어 구조 분석이 그 표를 문단으로 읽었다.
        #         제목을 다음 줄로 옮겼다. 그 결과가 캐시에 남지 않도록 올린다.
        # 1.34.2: HWP·HWPX 쪽 맞춤에서 표의 앞 글로 쪽을 못 찾으면 한 쪽에만 나오는 긴 칸 글(검사번호)로 다음 쪽까지
        #         정한다. 칸 안에서 떼어 낸 표는 다음 쪽까지만 찾는다(NS-AM 04.01~04.03 표가 모두 3쪽에 남던 문제).
        # 1.35.0: 칸 안에서 떼어 낸 표에 parent_table_id(바깥 표 id)와 parent_cell(들어 있던 칸, 0부터)을 남기고,
        #         제목에 바깥 표 번호("[표 1]의")를 적는다(2026-11-20). 옛 결과가 캐시에서 다시 쓰이지 않도록 올린다.
        # 1.36.0: DOCX 의 제목 스타일("Heading N", "Title", "제목 N")과 개요 수준을 line_layout 의 heading_level 로
        #         넘긴다. 글자 크기를 문단에 직접 주지 않은 Word 제목이 본문 문단이 되던 문제(2026-11-20 감사).
        #         HTML 은 "맨 위로" 같은 페이지 이동 링크를 버리고, <summary> 의 칸 사이를 띄운다.
        #         Docling PDF 는 본문 글의 띄어쓰기를 원본 글자 층과 견줘 덜 깨진 쪽을 쓴다("텅레 일의", "V oluntary").
        # 1.37.0: Docling 그림 요소가 그림 글 블록과 같은 id 를 써서 본문 위치와 글을 갖는다. 위치가 없어
        #         그림 속 글이 청크에서 빠지던 문제(디지털협업공장 공고 "[그림 1]", 2026-11-20 감사).
        #         Docling 이 숫자·기호를 옮기거나 빠뜨린 글은 한글이 같으면 원본 글자 층 글로 바꾼다
        #         ("가 에너지원별 사용량 ." → "가. 에너지원별 사용량", 세원화성 에너지진단보고서).
        # 1.38.0: Tesseract 그림 글에서 줄 평균 신뢰도 40 미만 줄을 뺀다(차트 그림의 "wise waso22 45" 같은 잡음,
        #         정민산업 에너지진단보고서, 2026-11-23).
        # 1.39.0: HWP, HWPX 쪽 번호를 원본을 그대로 그린 미리보기 PDF(LibreOffice + H2Orestart)로 매긴다. 예전에는
        #         우리가 읽은 글로 다시 만든 PDF의 쪽을 써서 실제 쪽과 달랐다(2026-11-23).
        # 1.40.0: HWPX 글에서 줄바꿈, 전각 공백, 탭 뒤의 글(XML tail)을 읽는다("중소벤처기업부 장관"의 "장관",
        #         "IEC 63278"이 빠졌다). PDF 표는 표 영역 원본 글자 줄과 견줘 빠진 줄을 칸에 되돌려 넣고, 선 표가 더
        #         많이 빠뜨렸으면 Docling 표를 쓰며, 칸 띄어쓰기를 원본에 맞춘다(table_text_coverage.py, 2026-11-23).
        # 1.41.0: 빠진 줄은 글자와 숫자만 견주고, 선 표와 Docling 표는 되돌려 넣기 전 Docling 칸 글로 견준다.
        #         1.40.0 은 괄호만 다른 줄을 한 번 더 붙이고("가격 (원) 가격원") 글 순서가 뒤섞인 Docling 표를
        #         골라 세원화성 진단보고서 본문이 3천여 자 줄었다(2026-11-23).
        # 1.42.0: HWP·HWPX 그림을 본문에 박힌 자리(그림이 들어 있던 문단이나 표 뒤)에 두고 그 쪽으로 보낸다.
        #         예전에는 모든 그림 글이 1쪽 표지 뒤에 붙었다(NS-AM 검사매뉴얼, hwp_pictures.py, 2026-11-23).
        # 1.43.0: HWP·HWPX 쪽 나눔이 따르는 원본 미리보기 PDF를 한글과 같게 고쳤다(빈 꼬리말, 표 뒤 빈 줄,
        #         preview_odt_fix.py). 블록 코드는 같아도 쪽 결과가 달라지므로 실행 캐시를 다시 쓰지 않게 올린다.
        #         NS-AM 검사매뉴얼이 34쪽(빈 쪽 포함)에서 원본과 같은 19쪽이 된다(2026-11-23).
        # 1.44.0: DOCX 표의 합친 칸을 한 번만 적고 합친 칸 목록(spans)을 남긴다. 예전에는 가로로 합친 칸이 열 수만큼
        #         되풀이됐다(d5 제안서 "직접인건비 소계", docx_adapter._table_grid, 2026-11-24).
        # 1.45.0: HWP·HWPX 쪽 맞춤이 쪽 경계에 걸친 문단, 세로로 합친 칸, 사용자 정의 영역 글머리를 견딘다. 원본을 열지
        #         못한 HWP의 재구성 미리보기를 10~17분 걸리던 hwp5html XSLT 대신 추출과 같은 XML로 그린다. 쪽 결과가
        #         달라지므로 실행 캐시를 다시 쓰지 않게 올린다(scandif 항만수요예측 보고서, 2026-11-25).
        # 1.46.0: 제목 자리 없이 글상자로만 꾸민 PPTX 슬라이드도 위쪽의 큰 짧은 글을 제목으로 잡는다. 예전에는 이런
        #         발표 자료의 제목이 하나도 없었다(scandif DYST 프로세스 정의서, 완료보고, slide_adapter, 2026-11-25).
        #         PDF 선 표가 같은 폭으로 위아래에 놓인 두 표를 한 표로 합치지 않는다(법령심사 2쪽, ruled_tables).
        #         합친 칸을 모든 형식이 같은 규칙(table_merge.fill_columns)으로 두고, 그림 표와 pdfplumber 표도
        #         합친 칸 목록(spans)을 남긴다(사용자 지적, 2026-11-25).
        # 1.47.0: 글자 층이 있는 PDF 에서 OCR 로 읽은 낱말의 한 글자 오인식을 같은 문서 글자 층의 낱말로 바로잡고
        #         ("넥데이터" → "빅데이터"), 기호가 대부분인 그림 OCR 글은 본문에 넣지 않는다(심야버스 분석 요약본, 2026-11-25).
        # 1.48.0: 본문 쪽 글자를 윤곽선으로 그린 PDF 는 자동 모드에서 전면 OCR 엔진으로 보내고(만도·열차·법령심사 보고서),
        #         칸이 모두 빈 표는 내지 않는다. PPTX 레이아웃에 놓인 고정 글(표지 사업명 등)을 처음 쓰는 슬라이드에서
        #         한 번 읽는다(2026-11-25 전체 대조).
        # 1.49.0: HWP·HWPX 에서 본문에 놓인 그림과 내용이 같은 자리 없는 BinData 사본을 버린다. 사본이 첫 쪽에 붙고
        #         그림 중복 제거가 그 사본을 남겨 5쪽 그림이 1쪽에 나왔다(예측분석 설계보고서, 2026-11-26).
        # 1.50.0: 목록 기호를 본문에 되살린다. Docling 목록 항목의 기호(marker), HWPX 글머리표 문단 모양, HTML <ol>/<ul>
        #         번호·글머리표(CSS 가 숨긴 목록 제외), PPTX 문단 글머리표·자동 번호(2026-11-26 목록 기호 대조).
        # 1.51.0: Docling 이 바꿔 적은 글자("•"→"·", 둥근 따옴표→곧은 따옴표, "—"→"-")를 원본 PDF 글자 층의 글자로
        #         되돌린다. 글자 수가 같고 기호 자리만 다를 때만 바꾼다(2026-11-26 기호 대조).
        # 1.52.0: 구형 HWP 의 글머리표 문단 모양(head-shape=bullet) 기호를 문단 글 앞에 넣는다(2026-11-26 기호 대조).
        # 1.53.0: 기호 글꼴 코드(U+F020~F0FF)를 화면 글자로 적는다(symbol_fonts.py). PDF 는 그 글자를 그린 글꼴이
        #         Wingdings·Symbol 일 때, PPTX 는 sym 글꼴이 그럴 때, HWP·HWPX 는 Symbol 이 아니면 Wingdings 로 읽는다.
        #         HWP·HWPX 기호 글머리표도 "•" 대신 Wingdings 글자(❍, ❑, ●)로 적는다(2026-11-26).
        # 1.54.0: PDF 표 제목으로 쓴 caption 항목과 표 바로 위 제목 줄을 본문에 다시 적지 않는다(같은 제목이 두 번
        #         나왔다, 2026-11-26 쪽별 중복 줄 대조).
        # 1.55.0: PDF 차례 상자를 단마다 나눠 읽는다. 왼쪽 단 다음에 오른쪽 단 차례 줄을 적고, 옆 단 본문은 차례에 섞지
        #         않으며, Docling 이 오른쪽 단 항목을 본문 글로 다시 돌려주면 건너뛴다(2026-11-26 Pub120bk 차례 대조).
        #         PDF 그림 영역 안 글에도 기호 글꼴 글자를 적는다. 구형 HWP 문단의 고정폭 빈칸·탭·강제 줄바꿈을 빈칸으로
        #         적는다(예전에는 버려 "-관련 프로세스", "개발분석", "과업 개요1" 처럼 붙었다).
        # 1.56.0: Docling 을 거치지 않는 PDF 읽기(pdf_adapter, pdfplumber)에도 기호 글꼴 글자를 적는다(법령심사 PDF 의
        #         "●" 가 코드로 남았다). PPTX 문단 안 줄바꿈과 필드를 읽는다(2026-11-26).
        # 1.57.0: HWP·HWPX 강제 줄바꿈을 빈칸이 아니라 줄바꿈으로 적는다(원문처럼 줄이 나뉜다, 2026-11-27).
        # 1.58.0: HWP와 HWPX를 확장자가 아니라 파일 내용으로 가린다(이름은 .hwp 인 HWPX 파일, 2026-11-27).
        # 1.59.0: (2026-11-27) PDF 표를 쪽 위에서 아래 순서로 놓고 번호를 문서 처음부터 다시 매긴다(table_order).
        #         칸이 모두 빈 표 안 글자가 윤곽선 도형이면 칸마다 OCR 로 읽는다(outline_table_cells).
        #         같은 자리에 겹쳐 그린 글자를 한 번만 읽는다(휴직규정 "제 조 목적 1 ( )", native_spacing).
        # 1.60.0: (2026-11-27) 윤곽선 글자 표 OCR 을 칸 8개 이상, 평균 신뢰도 60 이상, 그림이 덮지 않은 표로 좁힌다.
        #         도식 틀(칸 2~6개)의 OCR 글이 "BY TI AILII …"처럼 깨져 표로 들어왔다(법령심사 보고서 8쪽).
        #         두 겹 글자층 쪽은 원본 글이 Docling 한글을 다 담으면 원본 글을 쓴다(휴직규정 "제 조 적용범위 2 ( )").
        # 1.61.0: 한글은 같은데 Docling 글에 원본에 없는 기호가 여러 개 끼면(띄어쓰기를 ' 로, 따옴표를 NKo 문자로 읽음) 원본
        #         글자층을 쓴다(native_spacing._has_phantom_symbols, 임금피크제시행내규, 2026-11-27).
        # 1.62.0: Docling 영역의 원본 글을 글자 중심 기준으로 읽는다(영역 윗변에 걸친 줄이 통째로 빠지던 문제, 2026-11-27).
        # 1.63.0: PDF 원본 글자층을 PyMuPDF(AGPL) 대신 pypdfium2(PDFium)로 읽는다(pdf_backend.py, 기능별 전수 대조 후 교체, 2026-11-30).
        return "1.63.0"

    @property
    def category(self) -> str:
        return "입력·추출"

    @property
    def config_schema(self):
        return TextExtractConfig

    def run(self, context: BlockContext) -> BlockResult:
        from app.db.models.document import Document
        from app.db.models.document_revision import DocumentTextRevision
        from app.db.session import get_sync_db
        from app.pipeline.adapters import UnsupportedFileTypeError, get_adapter
        from app.pipeline.adapters.hwpx_structure import sync_layout_pages
        from app.pipeline.job_tracker import complete_job, fail_job, start_job
        from app.pipeline.tasks.process import (
            _apply_preview_page_count,
            _recognize_document_images,
            _repaginate_hwp_like,
            _resolve_vision_credentials,
        )
        from app.core.config import settings
        from app.services.storage import storage_service

        if not context.document_id:
            raise ValueError("실행할 문서가 지정되지 않았습니다.")
        cfg = TextExtractConfig(**(context.config or {}))

        db = get_sync_db()
        current_job = start_job(db, context.document_id, "PARSE")
        try:
            doc = db.get(Document, context.document_id)
            if doc is None:
                raise ValueError("지정된 문서를 찾을 수 없습니다.")

            doc.status = "PARSING"
            doc.updated_at = datetime.utcnow()
            db.commit()

            raw_bytes = storage_service.download_file(settings.minio_bucket_originals, doc.minio_key)
            with tempfile.NamedTemporaryFile(suffix=Path(doc.filename).suffix, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                try:
                    tmp.write(raw_bytes)
                except BaseException:
                    # 디스크 부족 등으로 쓰기가 실패해도 delete=False 임시파일이 남지 않게 한다.
                    tmp_path.unlink(missing_ok=True)
                    raise
            try:
                try:
                    engine, routing_note = resolve_extract_engine(
                        cfg.engine, tmp_path, doc.mime_type or ""
                    )
                    adapter = get_adapter(tmp_path, doc.mime_type or "", engine=engine)
                except UnsupportedFileTypeError as exc:
                    raise BlockExecutionError(
                        str(exc), error_code="FILE_UNSUPPORTED", permanent=True
                    ) from exc
                vision_options = _resolve_vision_credentials(db, doc)
                adapter_options = {
                    **vision_options,
                    "detect_implicit_tables": cfg.detect_implicit_tables,
                    "extract_font_signals": cfg.extract_font_signals,
                    # 어댑터는 임시 파일을 받으므로, 파일 이름이 제목이 되는 형식(CSV)을 위해 원래 이름을 함께 넘긴다
                    "original_filename": doc.original_filename or doc.filename,
                }
                parsed = adapter.extract(tmp_path, adapter_options)
                if routing_note:
                    parsed.warnings.append(routing_note)
                if cfg.scan_layout and _is_scanned_pdf_run(tmp_path, engine, routing_note):
                    from app.pipeline.adapters.scan_layout import enrich_scanned_pdf

                    enrich_scanned_pdf(parsed, tmp_path)
                if parsed.format_id == "pdf" and engine == "legacy":
                    # 선 표, 선 없는 표, OCR 쪽 표가 따로 매긴 번호를 읽기 순서 하나로 맞춘다(2026-11-27).
                    # Docling 경로는 본문과 표가 이미 읽기 순서로 섞여 있고 요소 위치가 블록 순서에 묶여 있어 두지 않는다
                    from app.pipeline.adapters.table_order import renumber_tables

                    renumber_tables(parsed)
                native_layer_text = _pdf_native_text(tmp_path)
            finally:
                tmp_path.unlink(missing_ok=True)

            if parsed.format_id in ("hwp", "hwpx"):
                try:
                    _repaginate_hwp_like(str(doc.id), doc, parsed)
                    sync_layout_pages(parsed)
                except Exception:
                    # degrade to page_number=1, matching parse_document's behavior
                    logger.warning(
                        "HWP 재페이지네이션 실패 — page_number=1로 대체", exc_info=True,
                        extra={"document_id": str(doc.id)},
                    )

            if parsed.format_id == "docx":
                # DOCX 는 쪽 구분이 파일에 없다 — LibreOffice 로 렌더링한 미리보기 PDF 의 쪽수가 실제 쪽수다.
                # 변환이 안 되면 Word 가 파일에 저장해 둔 쪽수(app.xml)로 대신한다.
                try:
                    _apply_preview_page_count(str(doc.id), doc, parsed)
                except Exception:
                    logger.warning(
                        "DOCX 미리보기 쪽수 계산 실패 — 파일 속성의 쪽수를 쓴다", exc_info=True,
                        extra={"document_id": str(doc.id)},
                    )
                # Word 가 직접 저장한 쪽수(단어 수가 있는 문서만 어댑터가 넘긴다)가 LibreOffice 렌더링 쪽수보다
                # 정확하다 — 글꼴이 달라 렌더링 쪽수는 달라질 수 있다.
                word_pages = parsed.metadata.get("document_pages")
                if isinstance(word_pages, int) and word_pages > 0:
                    parsed.page_count = word_pages

            image_records = []
            if cfg.recognize_figures:
                try:
                    image_records = _recognize_document_images(
                        str(doc.id), parsed, vision_options, max_figures=cfg.max_figures,
                    )
                except Exception:
                    logger.exception("image recognition failed", extra={"document_id": str(doc.id)})
                    image_records = []

            # OCR이 %를 9·96으로 읽은 숫자(87.00%→87.009)를 되돌린다. 비율 표에서 모든 값이 그 모양일 때만 고친다.
            from app.pipeline.ocr_cleanup import fix_percent_in_pages

            percent_fixes = fix_percent_in_pages(parsed.pages)
            if percent_fixes:
                parsed.warnings.append(f"OCR이 %를 숫자로 읽은 값 {percent_fixes}개를 고쳤습니다.")

            # 글자 층이 있는 PDF 에서 그림 글자로 된 제목 등을 OCR 이 한 글자씩 틀리게 읽은 낱말을 같은 문서 글자 층의
            # 낱말로 바로잡는다("넥데이터" → "빅데이터", 2026-11-25). 글자 층 낱말은 건드리지 않는다
            if len(native_layer_text) >= _MIN_VOCABULARY_CHARS:
                from app.pipeline.ocr_cleanup import correct_pages_with_vocabulary

                vocabulary_fixes = correct_pages_with_vocabulary(parsed.pages, native_layer_text)
                if vocabulary_fixes:
                    parsed.warnings.append(f"OCR로 읽은 낱말 {vocabulary_fixes}곳을 문서 글자 층의 낱말로 바로잡았습니다.")

            excluded_lines = (
                _detect_header_footer_footnote_lines(parsed)
                if cfg.exclude_headers_footers else set()
            )
            full_text, element_spans = _assemble_full_text(parsed.pages, excluded_lines)
            table_count = sum(len(page.table_candidates) for page in parsed.pages)
            complete_job(
                db, current_job,
                f"텍스트 {len(full_text):,}자, 표 {table_count}개, 그림 {len(image_records)}개 추출"
                f" ({len(parsed.pages)}페이지)",
            )

            doc.parsed_text = full_text
            doc.page_map = _page_map_for_assembly(parsed.pages, excluded_lines)
            doc.extraction_layout = _strip_nul_bytes(parsed.metadata.get("line_layout")) or None
            # Docling 도입 설계서(2026-07-23) Phase 1 — Docling 경로에서만 채워지는
            # 통합 요소 JSON. legacy 어댑터(HWP/HWPX, engine=="legacy")는 이 키를
            # 채우지 않으므로 None으로 남고, structure_analyze(Phase 2)는 그 경우
            # 기존 정규식 경로로 폴백한다.
            raw_elements = _strip_nul_bytes(parsed.metadata.get("elements"))
            if raw_elements:
                # Phase 2 — 위에서 계산한 element_spans로 각 element에
                # span_start/span_end를 붙인다. 매칭되는 span이 없는 요소
                # (예: text_blocks에 항목을 남기지 않는 picture)는 None으로
                # 남아 structure_analyze가 본문 span 없이 처리한다.
                raw_elements = _attach_element_spans(raw_elements, element_spans, full_text)
                # 메타 정보 생성 설계서(2026-07-23) Phase 3 — image_path는
                # image_records가 방금 계산된 지금에서야 채울 수 있다.
                _match_image_paths(raw_elements, image_records)
            doc.elements = raw_elements or None
            doc.ocr_used = bool(parsed.metadata.get("ocr_used", False))
            doc.ocr_page_confidence = [
                {
                    "page_number": page.page_number,
                    "confidence": page.ocr_confidence,
                    "word_count": page.ocr_word_count,
                }
                for page in parsed.pages
                if page.ocr_confidence is not None
            ] or None
            doc.tables = _strip_nul_bytes([
                {
                    "page_number": page.page_number, "rows": table.rows,
                    "id": table.id, "confidence": table.confidence,
                    "detected_as": table.detected_as,
                    **({"spans": table.spans} if getattr(table, "spans", None) else {}),
                    **({"title": table.title} if getattr(table, "title", None) else {}),
                    # 칸 안에서 떼어 낸 표는 바깥 표 id 와 들어 있던 칸(0부터)을 남긴다(2026-11-20)
                    **({"parent_table_id": table.parent_table_id, "parent_cell": getattr(table, "parent_cell", None)}
                       if getattr(table, "parent_table_id", None) else {}),
                }
                for page in parsed.pages
                for table in page.table_candidates
            ]) or None
            doc.images = _strip_nul_bytes(image_records) or None
            # 메타 정보 생성 설계서(2026-07-23) Phase 1 — 문서 내용에서 자동
            # 유도되는 Document 레벨 필드. title은 구조분석(structure_blocks.py)
            # 이후가 더 정확해 여기서는 채우지 않는다.
            # 쪽수는 어댑터가 센 원본 쪽수 — len(parsed.pages)는 요소가 있는 쪽만이라 빈 쪽·이미지 쪽이 빠진다.
            source_page_count = parsed.page_count if parsed.page_count and parsed.page_count > 0 else len(parsed.pages)
            if parsed.format_id in ("hwp", "hwpx") and len(parsed.pages) <= 1:
                # hwp/hwpx 는 쪽 구분이 파일에 없고 미리보기 PDF 로도 나누지 못했다 — 모르는 값을 1 로 적지 않는다.
                source_page_count = None
            doc.page_count = source_page_count
            # 원본 파일이 가진 제목 속성 — 구조분석의 제목 판정(title_resolver)이 후보로 쓴다.
            source_title = re.sub(r"\s+", " ", str(parsed.metadata.get("document_title") or "")).strip()
            doc.source_title = source_title[:500] or None
            # 사용자가 직접 고친 언어(user_edited_fields)는 재처리가 덮어쓰지 않는다.
            if "language" not in (getattr(doc, "user_edited_fields", None) or []):
                doc.language = _detect_language(full_text)
            # 메타 정보 생성.txt 1절 document_created_at — docx/pdf 어댑터만
            # 채울 수 있다(hwp/hwpx는 None). None이면 절대 덮어쓰지 않아
            # hwp/hwpx 문서에 사용자가 PATCH /documents/{id}/metadata로
            # 직접 입력해둔 값이 재처리 시 지워지지 않게 한다.
            extracted_created_at = parsed.metadata.get("document_created_at")
            if extracted_created_at is not None:
                doc.document_created_at = extracted_created_at
            doc.updated_at = datetime.utcnow()

            db.add(DocumentTextRevision(document_id=str(doc.id), source="PARSE", parsed_text=full_text))
            db.commit()

            return BlockResult(
                output={
                    "document_id": str(doc.id),
                    "text": full_text,
                    "chars": len(full_text),
                    "page_count": source_page_count,
                    "ocr_used": doc.ocr_used,
                },
                metrics={"chars": len(full_text), "tables": table_count, "images": len(image_records)},
            )
        except BlockExecutionError as exc:
            # 실패 시점의 세션은 PendingRollback 상태일 수 있다 — 롤백하지 않으면
            # fail_job이 다른 예외를 내며 원래 오류를 가린다.
            db.rollback()
            fail_job(db, current_job, str(exc))
            raise
        except Exception as exc:
            db.rollback()
            fail_job(db, current_job, str(exc))
            raise BlockExecutionError(str(exc), error_code="TEXT_EXTRACTION_FAILED") from exc
        finally:
            db.close()


class OcrConfig(BaseModel):
    force_ocr: bool = False
    engine: str = "auto"
    language: str = "ko+en"
    deskew: bool = True
    denoise: bool = True
    contrast: bool = True
    grayscale: bool = True
    min_confidence: float = 0.0


class OcrBlock(BaseBlock):
    """자리표시자 — 통합 설계서 §3.3④. OCR은 현재 text_extract가 호출하는
    어댑터(pdf_adapter.py) 내부에서 페이지별 커버리지 기준으로 이미 자동
    수행된다. 어댑터를 "형식판별→조건분기→OCR"로 완전히 분리하는 리팩터링은
    위험도가 높아 이번 단계 범위에 넣지 않았다 — 표준 워크플로우 그래프에도
    포함하지 않으며, 이 블록은 카탈로그 완성을 위해 등록만 하고 상류 출력을
    그대로 통과시킨다."""

    @property
    def block_type(self) -> str:
        return "ocr"

    @property
    def category(self) -> str:
        return "입력·추출"

    @property
    def config_schema(self):
        return OcrConfig

    def run(self, context: BlockContext) -> BlockResult:
        upstream = next(iter(context.upstream_outputs.values()), {})
        return BlockResult(output=upstream)
