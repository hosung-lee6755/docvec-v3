"""구조 분석 블록: 문서 구조 트리 — 통합 설계서 §3.3⑤ / 문서 파싱 고도화 Phase 2.

`Document.extraction_layout`(어댑터가 노출하는 줄 단위 폰트/위치 신호 — PDF/
DOCX만, HWP/HWPX와 업그레이드 전 문서는 없음)이 있으면 그것을 헤더/제목
판별의 보강 신호로 쓰고, 없으면 순수 텍스트 휴리스틱(번호/기호 패턴 + 줄
단위 분류)만으로 폴백한다 — 두 경로 모두 같은 함수 안에서 분기할 뿐, 별도
블록 타입이나 버전으로 나뉘지 않는다. 정규식이 뭔가를 분류해내면 그 판단이
항상 우선이고(오탐 방지), 정규식이 아무것도 찾지 못했을 때만 폰트 신호(굵고
본문보다 뚜렷이 큰 글자)로 제목을 승격한다.

문단 경계를 빈 줄(두 줄바꿈)로만 판단하지 않는다 — pdf_adapter의 네이티브
추출 경로(pdfplumber.Page.extract_text())는 글자만 좌표순으로 이어붙일 뿐
문단 사이 빈 줄을 보존하지 않으므로(스캔 문서를 OCR한 결과만 우연히 빈
줄을 남긴다), 빈 줄에만 의존하면 네이티브 추출 문서 전체가 항상 문단 1개로
묶여버린다. 대신 각 줄을 개별적으로 분류해 제목/목록 줄에서 문단을 끊고,
연속된 본문 줄만 하나의 PARAGRAPH로 병합한다(빈 줄이 있으면 그 지점에서도
끊는다 — OCR 등으로 실제 빈 줄이 있는 경우 더 세밀하게 나뉘는 효과).
"""
import logging
import uuid

from pydantic import BaseModel

from app.pipeline.blocks.base import BaseBlock, BlockContext, BlockResult
from app.pipeline.blocks.content_blocks import _carry, _upstream_text
from app.pipeline.blocks.structure_refine import refine_element_blocks
from app.pipeline.blocks.title_box import shifted_level, starts_with_roman, title_box_heading
from app.pipeline.blocks.legal_structure import apply_legal_structure, looks_like_regulation
from app.pipeline.blocks.toc_detection import is_toc_title
from app.pipeline.blocks.title_resolver import LeadLine, _is_chapter_heading, resolve_title
from app.pipeline.blocks.structure_rules import (  # noqa: F401  (옮긴 이름을 다시 내보내 기존 import·patch 경로를 유지한다)
    _HEADING_NUMBERED_RE,
    _NUMBER_PARTS_RE,
    _number_depth,
    _HEADING_KOREAN_RE,
    _HEADING_SQUARE_BULLET_RE,
    _LIST_RE,
    _PARSER_LIST_STYLES,
    _TABLE_MARKER_RE,
    _TABLE_MARKER_NUMBER_RE,
    _TOC_ENTRY_RE,
    _TOC_MIN_RUN,
    _TOC_SEARCH_WINDOW,
    _ALIGN_LOOKAHEAD,
    _HEADING_FONT_DELTA,
    _HEADING_LEVEL1_RATIO,
    _detect_toc_line_offsets,
    _titled_toc_offsets,
    _leader_toc_offsets,
    _split_multiline_entries,
    _LineLayoutCursor,
    _resolve_source_table_id,
    _body_font_size,
    _HEADING_MAX_CHARS,
    _DATE_ONLY_RE,
    _HEADING_MAX_LEADING_NUMBER,
    _ADDRESSEE_RE,
    _WIDE_GAP_RE,
    _CITATION_YEAR_RE,
    _NUMBER_THEN_NUMBER_RE,
    _PAREN_NUMBER_LEVEL,
    _REPEATED_LINE_MIN_COUNT,
    _REPEATED_LINE_MIN_KEY,
    _REPEATED_LINE_MAX_CHARS,
    _BULLET_CHARS,
    _PAGE_EDGE_LINES,
    _TABLE_ROW_MIN_PIPES,
    _NON_KEY_RE,
    _is_letter_spaced,
    _plausible_numbered_heading,
    _is_table_line,
    _page_edge_line_starts,
    _running_header_offsets,
    _classify,
    _is_font_only_heading,
    _FontHeadingNester,
    _numbered_heading_sizes,
    _MARKUP_HEADING_SUFFIXES,
    _uses_markup_headings,
)

logger = logging.getLogger(__name__)


def _build_blocks(
    text: str,
    layout_entries: list[dict] | None = None,
    toc_offsets: set[int] | None = None,
    page_map: list | None = None,
    max_level: int | None = None,
    markup_headings: bool = False,
) -> list[tuple[str, int | None, int, int, str, dict | None]]:
    """`markup_headings`는 제목을 태그로 표시하는 형식(HTML, 마크다운)이다. 그 형식에서 본문 글씨로 쓴 번호 줄은
    제목이 아니다.

    줄 단위로 훑어 (node_type, level, span_start, span_end, block_text,
    layout) 튜플 목록을 만든다. HEADING/LIST_ITEM/TABLE(마커)/FOOTNOTE/TOC
    줄은 각각 새 블록을 열고, 연속된 본문 줄은 현재 열린 블록(PARAGRAPH 또는
    TABLE)에 그대로 이어붙인다. 빈 줄을 만나면 진행 중인 블록이 닫힌다.
    `layout`은 병합되지 않는 단일 줄 노드(HEADING/LIST_ITEM/FOOTNOTE/TOC)에만
    채워지고, 여러 줄이 합쳐지는 PARAGRAPH/TABLE 블록은 대표 스타일이 의미가
    없어 항상 None이다."""
    blocks: list[tuple[str, int | None, int, int, str, dict | None]] = []
    offset = 0
    buf_type: str | None = None
    buf_start: int | None = None
    buf_end: int | None = None
    buf_lines: list[str] = []
    toc_offsets = toc_offsets or set()
    body_font_size = _body_font_size(layout_entries) if layout_entries else None
    cursor = _LineLayoutCursor(layout_entries or [])
    header_offsets = _running_header_offsets(text, page_map)
    # 마지막 제목 상자의 수준. 그 뒤의 줄 제목은 이만큼 아래로 내린다(title_box.py)
    box_shift = 0
    # 번호·붙임 표시가 든 제목 상자를 이미 만났는지. 그 뒤의 번호 없는 표어 상자는 제목으로 올리지 않는다
    marked_box_seen = False
    nester =_FontHeadingNester(_numbered_heading_sizes(text, layout_entries), sizes_follow_markup=markup_headings)

    def flush() -> None:
        nonlocal buf_type, buf_start, buf_end, buf_lines, box_shift
        nonlocal marked_box_seen
        box = None
        if buf_type == "TABLE":
            marked = title_box_heading(buf_lines, _HEADING_MAX_CHARS, allow_slogan=False)
            marked_box_seen = marked_box_seen or marked is not None
            box = marked or title_box_heading(buf_lines, _HEADING_MAX_CHARS, allow_slogan=not marked_box_seen)
        if box:
            blocks.append(("HEADING", box[1], buf_start, buf_end, box[0], None))
            box_shift = box[1]
        elif buf_lines:
            blocks.append((buf_type, None, buf_start, buf_end, "\n".join(buf_lines), None))
        buf_type, buf_start, buf_end, buf_lines = None, None, None, []

    for line in text.split("\n"):
        line_start = offset
        line_end = offset + len(line)
        offset = line_end + 1  # split()이 삼킨 '\n' 만큼 보정

        if not line.strip():
            flush()
            continue

        if buf_type == "TABLE":
            # 표 블록 안에서는 줄을 재분류하지 않는다 — 표의 행("1 | 2 | 3"
            # 같은)이 첫 칸이 숫자라는 이유만으로 우연히 제목 패턴과 일치해도
            # 표가 중간에 끊기면 안 된다. pdf_adapter가 표 블록을 이웃 블록과
            # 항상 빈 줄("\n\n")로만 구분해 두므로, 표는 빈 줄에서만 끝난다고
            # 안전하게 가정할 수 있다.
            buf_lines.append(line)
            buf_end = line_end
            continue

        layout = cursor.match(line.strip())

        if line_start in toc_offsets:
            # 목차로 확정된 줄은 정규식이 뭐라고 판단했든(번호 매김 때문에
            # HEADING처럼 보일 수 있음) 덮어써 가짜 제목이 트리에 섞이지
            # 않게 한다.
            flush()
            blocks.append(("TOC", None, line_start, line_end, line, layout))
            continue

        if line_start in header_offsets:
            flush()
            blocks.append(("HEADER", None, line_start, line_end, line, layout))
            continue

        node_type, level = _classify(line, layout, body_font_size)
        if box_shift and starts_with_roman(line) and len(line.strip()) <= _HEADING_MAX_CHARS:
            # 제목 상자를 쓰는 문서에서 로마 숫자로 시작하는 짧은 줄은 장 제목이다. 굵기 신호가 없어도 받는다
            if node_type in ("HEADING", "PARAGRAPH"):
                flush()
                node_type, level, box_shift = "HEADING", 1, 0
        elif node_type == "HEADING" and box_shift:
            level = shifted_level(level, box_shift, max_level)
        if node_type == "HEADING" and markup_headings and layout and not layout.get("is_bold") and (
            _HEADING_NUMBERED_RE.match(line)
        ):
            # 태그 없는 번호 줄은 제목이 아니다. 마크다운 번호 목록("1. 항목")은 목록 항목으로 둔다
            node_type, level = ("LIST_ITEM", None) if _LIST_RE.match(line) else ("PARAGRAPH", None)
        if node_type == "HEADING":
            level = nester.place(level, layout, _is_font_only_heading(line, layout), max_level)
        if node_type in ("HEADING", "LIST_ITEM", "TABLE", "FOOTNOTE"):
            flush()
            if node_type == "TABLE":
                buf_type, buf_start, buf_end, buf_lines = "TABLE", line_start, line_end, [line]
            else:
                blocks.append((node_type, level, line_start, line_end, line, layout))
            continue

        if buf_type is None:
            buf_type = "PARAGRAPH"
            buf_start = line_start
        buf_lines.append(line)
        buf_end = line_end

    flush()
    return blocks


# Document.elements(Docling 경로)가 있을 때 아래 타입 매핑으로 DocumentNode를
# 직접 구성한다. _classify()의 정규식 재분류를 전혀 거치지 않으므로, "목차가
# 제목/문단으로 오분류"되는 문제의 원인 자체(정규식이 목차 줄을 번호매김
# 패턴으로 오인)가 이 경로에서는 애초에 발생하지 않는다 — Docling이 목차를
# 별도 네이티브 타입(document_index)으로 이미 분리해 주므로 그걸 그대로
# TOC로 옮기면 된다.
_ELEMENT_TOC_TYPES = {"document_index"}
_ELEMENT_HEADING_TYPES = {"title", "section_header", "section-header"}
_ELEMENT_TABLE_TYPES = {"table"}
_ELEMENT_LIST_TYPES = {"list_item", "list-item"}
_ELEMENT_PICTURE_TYPES = {"picture", "figure"}
_ELEMENT_CAPTION_TYPES = {"caption"}
_ELEMENT_FOOTNOTE_TYPES = {"footnote"}
_ELEMENT_HEADER_TYPES = {"page_header", "page-header"}
_ELEMENT_FOOTER_TYPES = {"page_footer", "page-footer"}
# node_type에 도달했지만 본문이 비어 있으면 만들지 않는 타입들 — TABLE/IMAGE/
# TOC는 비어 있어도(TOC는 Phase 1에서 발견한 실제 갭 — document_index 요소의
# content가 현재 항상 빈 문자열) 구조상 반드시 노드가 남아야 한다.
_ELEMENT_SKIP_IF_EMPTY_TYPES = {
    "PARAGRAPH", "HEADING", "LIST_ITEM", "CAPTION", "FOOTNOTE", "HEADER", "FOOTER",
}


def _node_type_for_element(el_type: str) -> str:
    if el_type in _ELEMENT_TOC_TYPES:
        return "TOC"
    if el_type in _ELEMENT_HEADING_TYPES:
        return "HEADING"
    if el_type in _ELEMENT_TABLE_TYPES:
        return "TABLE"
    if el_type in _ELEMENT_LIST_TYPES:
        return "LIST_ITEM"
    if el_type in _ELEMENT_PICTURE_TYPES:
        return "IMAGE"
    if el_type in _ELEMENT_CAPTION_TYPES:
        return "CAPTION"
    if el_type in _ELEMENT_FOOTNOTE_TYPES:
        return "FOOTNOTE"
    if el_type in _ELEMENT_HEADER_TYPES:
        return "HEADER"
    if el_type in _ELEMENT_FOOTER_TYPES:
        return "FOOTER"
    return "PARAGRAPH"


def _original_heading_font_sizes(doc) -> dict[str, float]:
    """PDF 원본 텍스트 레이어에서 제목 요소의 실제 글자 크기를 읽는다. PDF 가 아니거나 못 읽으면 빈 사전이다."""
    if "pdf" not in (getattr(doc, "mime_type", "") or "").lower():
        return {}
    from app.core.config import settings
    from app.pipeline.blocks.pdf_heading_fonts import heading_font_sizes
    from app.services.storage import storage_service

    try:
        raw = storage_service.download_file(settings.minio_bucket_originals, doc.minio_key)
    except Exception:
        logger.warning("structure_analyze: failed to download original PDF for %s", doc.id, exc_info=True)
        return {}
    return heading_font_sizes(raw, doc.elements)


def _build_blocks_from_elements(
    elements: list[dict],
) -> list[tuple[str, int | None, int | None, int | None, str, dict | None]]:
    """`_build_blocks()`를 Docling 경로에서 대체한다. 물리적 줄 단위로 훑어
    합치는 legacy 경로와 달리, Docling의 각 요소는 이미 하나의 의미 단위
    (한 문단/한 표/한 목록 항목)이므로 여러 요소를 하나의 노드로 병합하지
    않는다 — 요소 하나가 곧 노드 하나. `layout`은 항상 채워지며(legacy 경로와
    달리 병합이 없어 대표값이 항상 의미 있음), page_number 외에 이 요소의
    원본 id도 "element_id" 키로 실어 보낸다 — TABLE 노드의 source_table_id를
    "[표 N]" 마커 파싱 없이 바로 연결하기 위함(run()에서 사용)."""
    blocks: list[tuple[str, int | None, int | None, int | None, str, dict | None]] = []
    for el in elements:
        node_type = _node_type_for_element(el.get("type", ""))
        text = (el.get("content") or {}).get("text") or ""
        if node_type in _ELEMENT_SKIP_IF_EMPTY_TYPES and not text.strip():
            continue

        level = None
        if node_type == "HEADING":
            level = (el.get("metadata") or {}).get("level") or 1

        layout = {
            "page_number": el.get("page"),
            "font_size": None,
            "is_bold": node_type == "HEADING",
            "is_italic": False,
            "element_id": el.get("id"),
        }
        blocks.append((node_type, level, el.get("span_start"), el.get("span_end"), text, layout))
    return blocks


def _page_map_for_text(doc, text: str) -> list | None:
    """page_map은 원문(parsed_text) 위치 기준이다. 구조 분석이 받은 텍스트가 원문과 다르면 쪽 끝 위치를 옮긴다."""
    page_map = getattr(doc, "page_map", None)
    parsed = getattr(doc, "parsed_text", None)
    if not page_map or not parsed or parsed == text:
        return page_map
    from app.pipeline.page_alignment import OffsetMapper

    mapper = OffsetMapper(parsed, text)
    return [[mapper.map(end), page] for end, page in page_map]


def _node_page_locator(doc, text: str):
    """요소에 쪽 정보가 없는 경로(HWP/HWPX, 스캔 PDF OCR, legacy PDF)의 노드 쪽 번호를 page_map으로 찾는다.
    예전에는 이 경로의 노드가 모두 쪽 번호 없이 저장돼 원문 대조가 되지 않았다(2026-11-16).
    page_map 항목이 하나뿐이면(DOCX처럼 쪽을 모르는 형식) 모두 1쪽으로 보여 오해를 사므로 쓰지 않는다."""
    page_map = getattr(doc, "page_map", None)
    if not page_map or len(page_map) < 2:
        return None
    from app.pipeline.page_alignment import PageLocator

    return PageLocator(getattr(doc, "parsed_text", None) or text, page_map, text)


def _extract_title(
    built_blocks: list[tuple[str, int | None, int | None, int | None, str, dict | None]],
) -> str | None:
    """트리의 첫 HEADING 블록 텍스트를 문서 제목으로 삼는다 — legacy/elements
    두 경로 모두 `_build_blocks*()`가 만드는 동일한 6-tuple shape를 그대로
    받으므로 경로 분기가 필요 없다. 헤딩이 하나도 없으면 None(프론트가
    original_filename로 폴백 표시)."""
    for node_type, _level, _start, _end, block_text, _layout in built_blocks:
        if node_type == "HEADING" and block_text.strip():
            return block_text.strip()[:500]
    return None


_HEADING_STYLE_PREFIXES = ("title", "section_header", "section-header", "heading")


def _title_lead_lines(doc, built_blocks) -> list[LeadLine]:
    """제목 판정이 볼 앞쪽 줄 — 1쪽 레이아웃(글자 크기·제목 표시)이 있으면 그것을, 없으면(HWPX 등)
    트리의 앞쪽 블록 텍스트를 쓴다. 장 번호가 붙은 heading("1. 사업개요")은 제목 표시를 달지 않는다."""
    layout = [
        entry for entry in (doc.extraction_layout or [])
        if entry.get("page_number") == 1 and entry.get("role") not in ("header", "footer") and entry.get("text")
    ]
    if len(layout) >= 2:
        return [
            LeadLine(
                text=entry["text"], size=entry.get("font_size"),
                is_heading=str(entry.get("style_name") or "").lower().startswith(_HEADING_STYLE_PREFIXES),
            )
            for entry in layout
        ]
    lines: list[LeadLine] = []
    for node_type, _level, _start, _end, block_text, _layout in built_blocks[:12]:
        if node_type in ("TABLE", "TOC"):
            continue
        is_heading = node_type == "HEADING" and not _is_chapter_heading(block_text)
        lines.extend(
            LeadLine(text=line, is_heading=is_heading) for line in block_text.splitlines() if line.strip()
        )
    return lines


def _apply_document_title(doc, built_blocks) -> None:
    """Document.title 을 판정해 채운다. 사용자가 직접 고친 제목(user_edited_fields)은 덮어쓰지 않는다."""
    if "title" in (getattr(doc, "user_edited_fields", None) or []):
        return
    doc.title = resolve_title(
        _title_lead_lines(doc, built_blocks),
        filename=getattr(doc, "original_filename", None) or getattr(doc, "filename", None) or "",
        embedded_title=getattr(doc, "source_title", None),
        ocr_used=bool(getattr(doc, "ocr_used", False)),
        fallback_heading=_extract_title(built_blocks),
    )


def _apply_document_type(db, doc, built_blocks: list) -> list:
    """문서 유형을 정해 판별값을 문서에 남기고, 규정이면 조문 구조를 입힌 블록 목록을 돌려준다.

    유형은 사용자가 지정한 값(문서, 컬렉션 기본값)을 먼저 쓴다. 판별값은 지정값이 있어도 기록해 화면에서
    "자동 판별: 규정·법령"처럼 보여 줄 수 있게 한다(services/document_type.py)."""
    from app.services.document_type import GENERAL, REGULATION, chosen_document_type, collection_default_type

    texts = [block[4] for block in built_blocks if block[0] != "TOC"]
    doc.detected_document_type = REGULATION if looks_like_regulation(texts) else GENERAL
    chosen = chosen_document_type(getattr(doc, "document_type", None), collection_default_type(db, doc))
    if (chosen or doc.detected_document_type) != REGULATION:
        return built_blocks
    return apply_legal_structure(built_blocks)


class StructureAnalyzeConfig(BaseModel):
    detect_headings: bool = True
    # 2026-11-20 3 → 5. 글자 크기로 나누는 무리는 그대로 셋이고, 4·5단계는 점 번호·기호 순서와 HWP 개요 수준으로 정한다
    heading_max_level: int = 5
    detect_lists: bool = True
    # 문서 파싱 고도화 Phase 2 — 이제 실질 동작(이전엔 no-op).
    detect_toc: bool = True
    use_font_signals: bool = True
    preserve_clause_number: bool = True


class StructureAnalyzeBlock(BaseBlock):
    @property
    def block_type(self) -> str:
        return "structure_analyze"

    @property
    def block_version(self) -> str:
        # Bumped: extraction_layout(있으면) 기반 폰트 신호/목차/각주 분류에
        # 이어, TABLE 노드에 source_table_id도 이제 채운다(문서 파싱 고도화
        # Phase 3) — 캐시된 이전 결과를 재생하면 안 된다.
        #
        # 1.3.0: Document.elements(Docling 경로)가 있으면 _classify() 정규식
        # 경로를 완전히 건너뛰고 _build_blocks_from_elements()로 직접 트리를
        # 구성한다 — 목차(document_index)가 이제 TOC로 바로 매핑되어 제목/
        # 문단으로 오분류되던 문제가 이 경로에서는 발생하지 않는다(Docling
        # 도입 설계서, 2026-07-23 Phase 2). elements가 없는 문서는 기존 경로
        # 그대로.
        #
        # 1.4.0: 트리 구성 후 첫 HEADING 노드의 텍스트를 Document.title로
        # 스탬프한다 — 캐시된 이전 결과는 title을 채우지 않았으므로 재생하면
        # 안 된다(메타 정보 생성 설계서, 2026-07-23 Phase 1).
        #
        # 1.5.0: DocumentNode.element_id를 이제 영속화한다(elements 경로만) —
        # chunk_strategies.py(Phase 4)가 이 값으로 DocumentChunk.element_id를
        # 채운다. 캐시된 이전 결과는 이 컬럼이 항상 None이었다.
        #
        # 1.6.0: DocumentNode.style에 style_name/font_name도 채운다(legacy
        # 경로만, extraction_layout에서 전달) — 캐시된 이전 결과는 이 두
        # 키가 없었다(메타 정보 생성.txt 2절, 2026-07-24).
        #
        # 1.7.0: Document.title 을 "첫 HEADING"이 아니라 title_resolver(내장 제목·표지 줄·글자 크기·
        # 파일명)로 정하고, 사용자가 고친 제목(user_edited_fields)은 덮어쓰지 않는다 — 캐시된 이전
        # 결과는 표지 연도·장 제목이 제목이 된 값이다.
        #
        # 1.11.0: Docling 경로의 제목 레벨을 bbox 글자 크기로 다시 정하고, 목차 쪽 제목은 TOC로, 쪽 가장자리
        # 반복 문구는 HEADER/FOOTER로 바꾸며, 한 글자 문단은 버린다(structure_refine.py, 2026-11-13).
        #
        # 1.12.0: 목차 쪽의 문단과 목록 항목도 다른 쪽 제목과 같으면 TOC로 바꾼다(2026-11-13).
        #
        # 1.13.0: 요소에 쪽 정보가 없는 경로의 노드 쪽 번호를 page_map으로 채운다(2026-11-16).
        # 같은 날 legacy 경로의 번호 제목 판정을 좁히고(_plausible_numbered_heading), 여러 번 반복되는 짧은 줄을
        # 쪽 가장자리에서 여러 쪽에 반복되는 짧은 줄을 머리말(HEADER)로 표시한다(_running_header_offsets).
        #
        # 1.15.0: 번호로 시작하는 한 줄짜리 표(제목 상자)를 제목으로 올리고 그 아래 줄 제목의 수준을 내린다
        # (title_box.py). 글자를 한 자씩 띄운 번호 제목("1. 목    적")도 제목으로 받는다(2026-11-17).
        # 1.16.0: "목차"/"차례" 제목 뒤 항목이 본문에 다시 나오면 쪽 번호가 없어도 목차로 본다.
        # 가운뎃점 리더("······ 3")도 목차 줄로 받는다(toc_detection.py, 2026-11-17).
        # 1.17.0: 여러 줄을 담은 글꼴 항목을 줄마다 나눠 짝짓는다. HTML 문서 뒤쪽의 큰 제목(번호 없는
        # "부록 A. 용어" 등)이 글꼴 정보를 잃고 문단이 되던 문제. 번호 없이 글꼴로만 잡힌 제목은 모두 수준 1이던
        # 것을, 앞선 더 큰 제목의 한 단계 아래(같은 크기면 형제)에 두어 번호 제목 아래로 들어가게 한다(2026-11-19).
        # 1.18.0: Docling PDF 제목의 글자 크기를 원본 텍스트 레이어에서 읽고(pdf_heading_fonts.py), 같은 크기면
        # 제목 기호 순서(1. > □ > ○ > -)로 단계를 나눈다. "1. 사업 개요" 아래 "□ 사업 개요"가 장 제목보다 높은
        # 단계로 잡혀 청크 절 경로에서 장 제목이 빠지던 문제(2026-11-20).
        # 1.18.1: "6." 다음 "7."처럼 번호가 이어지고 크기가 8% 안이면 같은 단계로 맞춘다(자율형공장 공고문 7장).
        # 1.19.0: 점 번호 깊이("3." < "3.2" < "3.2.1")로 단계를 나눈다. 번호의 부모-자식 관계가 이어지는 제목에만
        # 적용하고, 하위 절이 없는 장은 앞뒤 장과 번호가 이어지면 같은 단계로 둔다. "해설 N"·"부록 N" 같은 묶음 제목은
        # 그 아래 번호 장보다 한 단계 위에 둔다(KRS SG, KR S-03010 등 규격 문서, 2026-11-20).
        # 1.20.0: 제목 단계 상한을 3에서 5로 올린다. 글자 크기 무리는 셋까지만 나누고, "1.1.2"처럼 네 겹 이상인
        # 번호와 하위 기호 제목만 4·5단계로 내린다(KR S-03010 해설 아래 1.1.2, 2026-11-20).
        # 1.21.0: 같은 크기의 "1." 아래 "가.", 그 아래 "(1)"·"1)" 제목을 한 단계씩 내린다(세원화성 에너지진단보고서).
        #         "○○○ 귀하" 같은 수신인 줄은 제목으로 보지 않는다(제안요청서, 2026-11-20 감사).
        #         쪽 가장자리 줄을 셀 때 표 줄을 빼서, 표가 뒤에 붙은 쪽의 꼬리말도 머리말·꼬리말로 잡는다.
        # 1.22.0: Docling 이 일반 글로 읽은 장 구분 쪽의 "PART 01"과 같은 쪽 바로 뒤의 장 이름을 1단계 제목 하나로
        #         합친다(경기도 데이터분석 사례집, 2026-11-20 감사).
        # 1.23.0: 제목 길이(50자)를 넘는 □ 줄은 본문 문장이므로 문단으로 둔다. 붙임·참고 표시 상자("참고1 | 법령체계
        #         개편(안)")와 번호 없는 표어 상자(" | 제명을 바꾼다! (…)")도 제목 상자로 읽는다(title_box.py, 2026-11-24).
        # 1.23.1: 번호·붙임 제목 상자를 이미 쓴 문서에서는 표어 상자를 제목으로 올리지 않는다. 조사료 지침의 주체 표시
        #         상자("시·도(시·군), 농협경제지주…")가 1단계 제목이 되어 장 밖으로 튀어나왔다(2026-11-24).
        # 1.24.0: 붙임표 번호 절 제목("1-1. 개발 범위")을 점 번호처럼 제목으로 받는다(AIDE 제안서 DOCX, 2026-11-25).
        # 1.25.0: 파서가 목록 항목으로 읽은 줄(Docling list_item)은 번호가 붙어도 목록 항목으로 둔다. 목록 기호를 본문에
        #         되살리면서 "1. 데이터 파이프라인" 같은 짧은 항목이 제목이 되지 않게 했다(2026-11-26).
        # 1.26.0: 줄 전체가 "목차"/"차례"인 제목은 목차(TOC) 노드로 둔다. 본문이 "목 차" 아래로 들어가 검색 결과의
        #         절 경로가 "목 차 > …"로 보였다(행정·공공기관 예방점검 가이드 청크 313개, 2026-11-27).
        # 1.27.0: 문서 유형을 정해 detected_document_type 을 기록하고, 규정·법령이면 편·장·절·관·조 번호 체계로 제목 단계를
        #         다시 매기며 "제1조(목적) 본문"을 조 제목과 본문으로 나눈다(legal_structure.py, 2026-11-27).
        # 1.28.0: 제목 글꼴 크기를 pypdfium2(PDFium) 글자층에서 읽는다(pdf_heading_fonts.py, 2026-11-30).
        return "1.28.0"

    @property
    def category(self) -> str:
        return "구조·보호"

    @property
    def config_schema(self):
        return StructureAnalyzeConfig

    def run(self, context: BlockContext) -> BlockResult:
        from app.db.models.document import Document
        from app.db.models.document_node import DocumentNode
        from app.db.session import get_sync_db

        if not context.document_id:
            raise ValueError("실행할 문서가 지정되지 않았습니다.")
        cfg = StructureAnalyzeConfig(**(context.config or {}))
        text = _upstream_text(context)

        db = get_sync_db()
        try:
            doc = db.get(Document, context.document_id)
            if doc is None:
                raise ValueError("지정된 문서를 찾을 수 없습니다.")

            # 헤더/꼬리말(role)은 이미 parsed_text 조립 단계에서 제외됐으므로
            # extraction_layout에는 남아있어도 여기서는 무시 — 표는 텍스트에
            # "[표 N]" 마커로만 남고 line_layout에는 애초에 없다(어댑터가 표
            # bbox를 제외하고 계산하므로).
            layout_entries = None
            if cfg.use_font_signals and doc.extraction_layout:
                layout_entries = [
                    line for line in doc.extraction_layout
                    if line.get("role") not in ("header", "footer")
                ]
            toc_offsets = _detect_toc_line_offsets(text) if cfg.detect_toc else set()

            # 이 문서의 이전 run이 만든 트리는 재처리 시 대체 — chunk_split의
            # 기존 재생성 패턴과 동일한 이유(중복 방지).
            db.query(DocumentNode).filter(DocumentNode.document_id == doc.id).delete()

            root_id = str(uuid.uuid4())
            db.add(DocumentNode(
                id=root_id, document_id=doc.id, run_id=context.run_id, node_type="DOCUMENT",
                level=0, sort_order=0, parent_node_id=None,
                span_start=0, span_end=len(text),
            ))

            sort_order = 1
            stack: list[tuple[int, str]] = [(0, root_id)]
            node_count = 1

            # Docling 도입 설계서(2026-07-23) Phase 2 — Document.elements가
            # 있으면(engine=="docling"로 처리된 PDF) 그것을 직접 소비하고,
            # 없으면(HWP/HWPX, 또는 legacy 엔진) 기존 정규식 경로로 완전히
            # 폴백한다 — 회귀 없음.
            built_blocks = (
                refine_element_blocks(
                    _build_blocks_from_elements(doc.elements), doc.elements, cfg.heading_max_level,
                    font_sizes=_original_heading_font_sizes(doc),
                )
                if doc.elements
                else _build_blocks(
                    text, layout_entries, toc_offsets, _page_map_for_text(doc, text), cfg.heading_max_level,
                    markup_headings=_uses_markup_headings(getattr(doc, "original_filename", None)),
                )
            )
            built_blocks = _apply_document_type(db, doc, built_blocks)

            page_locator = _node_page_locator(doc, text)
            for node_type, level, span_start, span_end, block_text, layout in built_blocks:
                if node_type == "HEADING" and not cfg.detect_headings:
                    node_type, level = "PARAGRAPH", None
                if node_type == "LIST_ITEM" and not cfg.detect_lists:
                    node_type, level = "PARAGRAPH", None
                if node_type == "TOC" and not cfg.detect_toc:
                    # elements 경로는 document_index를 항상 TOC로 매핑하므로
                    # (legacy 경로의 toc_offsets 계산과 달리 조건 없음), 여기서
                    # 사용자가 끈 detect_toc 설정을 동일하게 반영한다.
                    node_type = "PARAGRAPH"
                if node_type == "HEADING" and level is not None and level > cfg.heading_max_level:
                    # 설정된 최대 레벨을 넘는 번호 매김은 제목이 아니라 본문
                    # 취급(예: 조항 번호를 제목으로 오인하지 않도록).
                    node_type, level = "PARAGRAPH", None
                if node_type == "HEADING" and is_toc_title(block_text):
                    # "목 차" 제목 줄은 목차 영역의 머리다. 제목으로 두면 뒤에 1단계 제목이 다시 나오지 않는 문서에서
                    # 본문 전체가 "목차" 아래로 들어가, 청크 313개의 절 경로가 "목 차 > …"였다(예방점검 가이드, 2026-11-27)
                    node_type, level = ("TOC", None) if cfg.detect_toc else ("PARAGRAPH", None)

                if node_type == "HEADING":
                    while len(stack) > 1 and stack[-1][0] >= level:
                        stack.pop()
                    parent_id = stack[-1][1]
                else:
                    parent_id = stack[-1][1]

                node_id = str(uuid.uuid4())
                style = None
                if layout:
                    style = {
                        "font_size": layout.get("font_size"),
                        "is_bold": layout.get("is_bold"),
                        "is_italic": layout.get("is_italic"),
                        # 메타 정보 생성.txt 2절 style/font_name — legacy(비-Docling)
                        # 경로는 extraction_layout에서 실제 값을 전달받지만(docx의
                        # style_name, docx/pdf의 font_name), elements(Docling) 경로는
                        # _build_blocks_from_elements()가 layout에 이 키를 아예 넣지
                        # 않아 항상 None — Docling 라이브러리가 폰트 정보를 노출하지
                        # 않는 알려진 제약(자동 생성 불가, PATCH로 수동 입력).
                        "style_name": layout.get("style_name"),
                        "font_name": layout.get("font_name"),
                    }
                source_table_id = None
                if node_type == "TABLE":
                    # elements 경로는 요소 자기 id가 곧 RawTableCandidate.id라
                    # "[표 N]" 마커를 파싱할 필요가 없다(Docling 도입 설계서
                    # Phase 2) — legacy 경로만 마커 파싱으로 폴백.
                    element_id = layout.get("element_id") if layout else None
                    source_table_id = element_id or _resolve_source_table_id(block_text, doc.tables)
                db.add(DocumentNode(
                    id=node_id, document_id=doc.id, run_id=context.run_id, node_type=node_type,
                    level=level, sort_order=sort_order, parent_node_id=parent_id,
                    span_start=span_start, span_end=span_end,
                    text=block_text[:2000],
                    page_number=(layout or {}).get("page_number") or (
                        page_locator.page_for(span_start) if page_locator and span_start is not None else None
                    ),
                    style=style,
                    source_table_id=source_table_id,
                    # 메타 정보 생성 설계서(2026-07-23) Phase 4 — chunk_strategies.py가
                    # DocumentChunk.element_id를 스탬프할 때 여기서 읽어간다.
                    # legacy 경로(layout 없음/element_id 없음)는 항상 None.
                    element_id=layout.get("element_id") if layout else None,
                ))
                sort_order += 1
                node_count += 1
                if node_type == "HEADING":
                    stack.append((level, node_id))

            _apply_document_title(doc, built_blocks)

            db.commit()

            return BlockResult(
                output={**_carry(context), "text": text, "node_count": node_count},
                metrics={"node_count": node_count},
            )
        finally:
            db.close()
