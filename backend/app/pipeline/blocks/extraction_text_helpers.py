"""텍스트 추출 블록이 쓰는 순수 보조 함수: PDF 글자 층 읽기, 머리글·바닥글·각주 줄 찾기, 본문 조립, 언어 판별 (extraction_blocks.py에서 분리)."""

import logging
import re
from pathlib import Path


logger = logging.getLogger(__name__)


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
