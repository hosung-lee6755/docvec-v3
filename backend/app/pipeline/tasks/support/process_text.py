"""문서 처리가 쓰는 글 가공 함수: 청킹(크기·의미), 쪽 번호 계산, RAG용 글 정리, HWP류 미리보기 쪽 맞추기 (process.py에서 분리)."""

import bisect
import logging
import re


logger = logging.getLogger(__name__)


# Search up to max_chars / this ratio backward for a paragraph boundary before
# falling back to a hard character cut — see _chunk_text.
_BOUNDARY_LOOKBACK_RATIO = 4


_SENTENCE_END_RE = re.compile(r"[.!?。！？]\s")


def _last_sentence_end(text: str, search_start: int, hard_end: int) -> int | None:
    sentence_end = None
    for m in _SENTENCE_END_RE.finditer(text, search_start, hard_end):
        sentence_end = m.end()
    return sentence_end if sentence_end is not None and sentence_end > search_start else None


def _cut_point(text: str, search_start: int, hard_end: int, sentence_floor: int | None = None) -> int | None:
    """search_start~hard_end 안에서 가장 늦은 자연스러운 자를 곳(그 뒤 첫 글자 위치). 문단, 문장 끝, 줄바꿈, 공백 순.

    sentence_floor가 있으면 줄바꿈이나 공백으로 내려가기 전에 그 지점부터 문장 끝을 한 번 더 찾는다.
    긴 문장이 찾는 구간 전체를 덮으면 띄어쓰기에서 잘려 "in fog; it is lighted ..."처럼
    다음 청크가 문장 중간에서 시작했다(Pub120 실측, 2026-11-23). 청크가 조금 짧아지더라도 문장을 지킨다.
    """
    boundary = text.rfind("\n\n", search_start, hard_end)
    if boundary > search_start:
        return boundary + 2
    sentence_end = _last_sentence_end(text, search_start, hard_end)
    if sentence_end is None and sentence_floor is not None and sentence_floor < search_start:
        sentence_end = _last_sentence_end(text, sentence_floor, hard_end)
    if sentence_end is not None:
        return sentence_end
    for sep in ("\n", " "):
        pos = text.rfind(sep, search_start, hard_end)
        if pos > search_start:
            return pos + 1
    return None


# 문장 하나가 청크 대부분을 차지해 문장 끝에서 자를 수 없을 때, 남은 꼬리가 최대 길이의
# 이 비율 안이면 청크를 그만큼 늘려 문장을 끝까지 담는다("... with all procedures specified" /
# "in the vessel security plan ..." 같은 조각을 막는다, 2026-11-23)
_SENTENCE_OVERRUN_RATIO = 8
_AT_BOUNDARY_RE = re.compile(r"(?:[.!?。！？]\s|\n\n)$")


def _finish_sentence(text: str, end: int, allowance: int) -> int:
    if end >= len(text) or _AT_BOUNDARY_RE.search(text, max(0, end - 2), end):
        return end
    limit = min(len(text), end + allowance)
    if limit == len(text):
        return limit
    m = _SENTENCE_END_RE.search(text, end, limit + 1)
    return m.end() if m else end


def _chunk_text(
    text: str, max_chars: int = 2000, overlap: int = 200, min_chars: int = 0
) -> list[tuple[str, int, int]]:
    """Returns (chunk_text, start_offset, end_offset) tuples so callers can map a
    chunk back to a source page via _page_number_for_offset.

    Prefers cutting at a paragraph boundary ("\n\n", inserted between blocks by
    text_extract block — see _build_page_map) near the target size, so a [표 N] table
    block or a paragraph isn't split mid-way. Without a paragraph break it cuts after a
    sentence end, then at a line break or space, and only then at a hard character cut
    (2026-11-13: half of the size-based chunks ended mid-sentence).
    """
    if not text.strip():
        return []
    chunks: list[tuple[str, int, int]] = []
    start = 0
    while start < len(text):
        hard_end = min(start + max_chars, len(text))
        end = hard_end
        if hard_end < len(text):
            lookback = max_chars // _BOUNDARY_LOOKBACK_RATIO
            # 문장 끝은 청크가 최대 길이의 1/4보다 짧아지지 않는 곳까지 넓혀 찾는다
            end = _cut_point(
                text, max(start, hard_end - lookback), hard_end, sentence_floor=start + lookback
            ) or hard_end
            end = _finish_sentence(text, end, max_chars // _SENTENCE_OVERRUN_RATIO)
        chunks.append((text[start:end], start, end))
        if end == len(text):
            break
        start = end - overlap if end - overlap > start else end
    if len(chunks) > 1 and len(chunks[-1][0]) < min_chars:
        prev_text, prev_start, _prev_end = chunks[-2]
        last_text, _last_start, last_end = chunks[-1]
        chunks[-2] = (prev_text + last_text, prev_start, last_end)
        chunks.pop()
    return chunks


# Sentence boundaries for semantic chunking: sentence-final punctuation
# followed by whitespace, or a paragraph break.
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?。！？])\s+|\n\n+")
# Adjacent-sentence similarities below this percentile are chunk-boundary
# candidates — adaptive per document rather than a fixed cosine threshold.
_SEMANTIC_SIM_PERCENTILE = 25


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _SENTENCE_BOUNDARY_RE.finditer(text):
        if m.start() > start:
            spans.append((start, m.start()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return [(s, e) for s, e in spans if text[s:e].strip()]


def _chunk_text_semantic(
    text: str, provider, max_chars: int, min_chars: int
) -> list[tuple[str, int, int]]:
    """Semantic chunking: embeds each sentence and cuts where adjacent-sentence
    cosine similarity drops (topic shift), constrained by the collection's
    min/max size settings. Returns the same (chunk, start, end) offset tuples
    as _chunk_text so page attribution keeps working. A single oversize
    "sentence" (e.g. a [표 N] block, which has no sentence enders) is kept
    whole rather than split mid-table."""
    import numpy as np

    if not text.strip():
        return []
    spans = _sentence_spans(text)
    if len(spans) < 3:
        return _chunk_text(text, max_chars=max_chars, overlap=0, min_chars=min_chars)

    sentences = [text[s:e] for s, e in spans]
    vectors = np.asarray(provider.embed(sentences), dtype=float)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-9
    sims = (vectors[:-1] * vectors[1:]).sum(axis=1)
    threshold = float(np.percentile(sims, _SEMANTIC_SIM_PERCENTILE))

    chunks: list[tuple[str, int, int]] = []
    cur_start = spans[0][0]
    for i, (_s, e) in enumerate(spans):
        is_last = i == len(spans) - 1
        cur_len = e - cur_start
        semantic_break = not is_last and sims[i] < threshold and cur_len >= min_chars
        size_break = cur_len >= max_chars
        if is_last or semantic_break or size_break:
            chunks.append((text[cur_start:e], cur_start, e))
            if not is_last:
                cur_start = spans[i + 1][0]
    return chunks


def _build_page_map(pages) -> list[list[int]]:
    """Builds [[end_offset, page_number], ...] pairs matching the exact character
    offsets that `"\n\n".join(...)` (see the text_extract block) produces, so a chunk's
    start_offset into parsed_text can be mapped back to a source page number via
    bisect. One entry per page transition, in ascending end_offset order."""
    blocks = [
        (page.page_number, block.text)
        for page in pages
        for block in page.text_blocks
        if block.text.strip()
    ]
    page_map: list[list[int]] = []
    offset = 0
    current_page: int | None = None
    for i, (page_num, text) in enumerate(blocks):
        if current_page is None:
            current_page = page_num
        elif page_num != current_page:
            page_map.append([offset, current_page])
            current_page = page_num
        if i > 0:
            offset += 2  # separator "\n\n" added by "\n\n".join
        offset += len(text)
    if current_page is not None:
        page_map.append([offset, current_page])
    return page_map


def _page_number_for_offset(page_map: list[list[int]] | None, offset: int) -> int | None:
    if not page_map:
        return None
    end_offsets = [entry[0] for entry in page_map]
    idx = bisect.bisect_right(end_offsets, offset)
    if idx >= len(page_map):
        idx = len(page_map) - 1
    return page_map[idx][1]


def _clean_rag_text(text: str) -> str:
    """Always-on RAG-side cleaning applied to each chunk before embedding —
    the standing subset of 문서데이터 전처리 방안.md §8.2 (제어문자 제거,
    공백/빈 줄 정규화). Runs on chunk TEXT after span boundaries were
    computed against the raw text, so page attribution offsets stay valid,
    and parsed_text itself is never modified (원본 보존)."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    cleaned = "\n".join(
        re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.splitlines()
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# 미리보기 PDF와 글을 맞출 때 빼는 글자. 글자와 숫자만 남긴다(2026-11-25, scandif 항만수요예측 보고서).
# - 사용자 정의 영역(U+E000~U+F8FF)의 HWP 글머리(Wingdings 의  등)는 미리보기에서 글로 뽑히지 않는다.
# - 미리보기는 목차의 탭 채움을 "-----"로 그려 "연구동향3"과 "연구동향-----3"이 어긋났다.
# - 따옴표는 글꼴이 갈리면 PDF 글 순서가 바뀐다("(‘국내조선업생산액’)" → "(‘’국내조선업생산액)").
_MATCH_IGNORED_RE = re.compile(r"[\W_]+")


# 공백을 뺀 문단 글 앞의 표·그림 제목 머리("표7", "<그림3>"). 한컴이 저장한 번호와 미리보기가 다시 매긴 번호가 달라
# (항만수요예측 결과보고서 표 7 → 표 1) 제목 머리를 빼고 맞춘다(2026-11-25)
_CAPTION_LABEL_RE = re.compile(r"^[<〈\[(]?(?:표|그림|table|figure|fig\.?)\d+[>〉\])]?[.:]?", re.IGNORECASE)


def _normalize_ws(text: str) -> str:
    return _MATCH_IGNORED_RE.sub("", text)


# How many leading characters of a paragraph/table to use as the match anchor
# against preview-PDF page text. Empirically a SHORT anchor matches far more
# reliably than a long one here: the preview PDF is an HTML reconstruction, so
# a long run of text is more likely to hit a reflow/wrapping difference
# somewhere inside it and fail to match as one contiguous substring, whereas a
# short anchor stays intact even under reflow while still being distinctive
# enough for real business-document text.
_REPAGINATE_ANCHOR_CHARS = 60
# 표의 앞 글로 쪽을 찾지 못했을 때 쪽을 정하는 데 쓰는 칸 글의 최소 길이(공백 제외). 짧은 칸("구분", "1")은
# 여러 쪽에 나와 쪽을 정할 수 없다
_REPAGINATE_MIN_CELL_CHARS = 8
# 칸 글로는 현재 쪽부터 이만큼 뒤의 쪽까지만 정한다. 같은 표가 여러 쪽에 되풀이되면 우연히 한 쪽에만 나온 칸 하나로
# 멀리 건너뛰고, 쪽은 앞으로만 가므로 뒤의 표가 모두 그 쪽에 묶인다(NS-AM 05.03 의 안쪽 표가 12쪽으로 갔다)
_REPAGINATE_MAX_CELL_JUMP = 1
# 이 길이(공백 제외)보다 짧은 문단 글은 현재 쪽부터 _REPAGINATE_SHORT_MAX_JUMP 쪽 뒤까지만 찾는다. 장마다 되풀이되는
# 짧은 제목을 놓치면 먼 뒤쪽의 같은 제목과 맞아 뒤 블록이 모두 밀렸다(산업단지 분석결과보고서 HWP 3쪽 → 23쪽, 2026-11-25)
_REPAGINATE_SHORT_NEEDLE_CHARS = 12
_REPAGINATE_SHORT_MAX_JUMP = 2


def _page_starting_needle(needle: str, normalized_pages: list[str], start: int, end: int) -> int | None:
    """needle 이 시작하는 쪽. 쪽 끝에서 다음 쪽으로 넘어간 글도 찾도록 다음 쪽 앞부분을 이어 붙여 본다.

    한 쪽 안에서만 찾으면 쪽 경계에 걸친 문단은 어느 쪽에서도 찾지 못하고, 같은 문장이 되풀이된 먼 뒤쪽과 맞아
    뒤 블록이 모두 그 쪽 뒤로 밀렸다(scandif 예측분석 설계보고서 9쪽 → 24쪽, 2026-11-25)."""
    tail = len(needle) - 1
    for i in range(start, end):
        page = normalized_pages[i]
        following = normalized_pages[i + 1][:tail] if i + 1 < len(normalized_pages) else ""
        at = (page + following).find(needle)
        if 0 <= at < len(page):
            return i
    return None


def _table_cell_keys(rows: list[list[str]], spans: list[dict] | None = None) -> list[str]:
    """미리보기 PDF 글과 맞출 칸 글. 칸 안 문단 구분자(" / ")와 칸 안의 표 표시는 미리보기에 없는 글자라 뺀다.

    격자는 세로로 합친 칸의 글을 덮인 줄마다 되풀이해 담는다. 미리보기에는 그 글이 한 번만 나오므로 덮인 자리는
    건너뛴다. 그러지 않으면 첫 칸이 합쳐진 표는 앞 글이 미리보기와 어긋났다(2026-11-25)."""
    from app.pipeline.adapters.hwp_adapter import CELL_PARAGRAPH_SEP
    from app.pipeline.adapters.nested_tables import strip_nested_markers

    covered = {
        (span["row"] + dr, span["col"] + dc)
        for span in spans or []
        for dr in range(span["row_span"])
        for dc in range(span["col_span"])
        if dr or dc
    }
    return [
        _normalize_ws(strip_nested_markers(cell).replace(CELL_PARAGRAPH_SEP, ""))
        for r, row in enumerate(rows)
        for c, cell in enumerate(row)
        if (r, c) not in covered
    ]


def _page_by_distinct_cell(keys: list[str], normalized_pages: list[str], cursor: int) -> int | None:
    """현재 쪽이나 바로 다음 쪽 가운데 한 쪽에만 나오는 긴 칸 글이 있는 쪽. 표의 앞 글로 찾지 못했을 때 쓴다.

    NS-AM 검사매뉴얼(2026-11-20)은 모든 표의 머리 칸이 같고 미리보기의 글 순서가 달라 앞 글로는 찾지 못했다.
    그래서 검사번호 04.01~04.03 표가 모두 이전 쪽(3쪽)에 남았다. 검사번호 칸은 한 쪽에만 나온다."""
    seen: set[str] = set()
    for key in keys:
        if len(key) < _REPAGINATE_MIN_CELL_CHARS or key in seen:
            continue
        seen.add(key)
        hits = [i for i in range(cursor, len(normalized_pages)) if key in normalized_pages[i]]
        if len(hits) == 1 and hits[0] - cursor <= _REPAGINATE_MAX_CELL_JUMP:
            return hits[0]
    return None


def _apply_preview_page_count(document_id: str, doc, parsed) -> None:
    """DOCX 는 파일에 쪽 구분이 없다 — 원문 대조 탭과 같은 LibreOffice 미리보기 PDF(없으면 이때 만들어 캐시)의
    쪽수를 실제 쪽수로 쓴다. PDF 변환이 안 되면(HTML 미리보기로 대체) 아무것도 바꾸지 않는다."""
    from app.services.preview_service import pdf_pages_text_for, preview_url_for

    preview_url_for(document_id, doc.filename, doc.minio_key)
    pages_text = pdf_pages_text_for(document_id)
    if pages_text:
        parsed.page_count = len(pages_text)


def _repaginate_hwp_like(document_id: str, doc, parsed) -> None:
    """HWP/HWPX adapters return everything as a single RawPage numbered 1 —
    these formats have no page boundaries of their own (see hwp_adapter.py).
    This derives real per-page attribution for RAG citations from the same
    LibreOffice-rendered preview PDF already used by the 원문 대조 tab
    (preview_service.py): each paragraph/table text block is located, in
    document order, within that PDF's per-page text. Mutates parsed.pages in
    place. Leaves parsed.pages untouched (still the single page_number=1 page)
    if the preview PDF can't be generated or matched, so citations degrade to
    today's behavior rather than fail the whole parse."""
    from app.pipeline.adapters.base import RawPage
    from app.services.preview_service import pdf_pages_text_for, preview_url_for

    if len(parsed.pages) != 1:
        return

    only_page = parsed.pages[0]
    blocks = [b for b in only_page.text_blocks if b.text.strip()]
    if not blocks:
        return

    try:
        # Also warms the preview cache used by the 원문 대조 tab, so the first
        # user visit to that tab for this document doesn't pay the LibreOffice
        # conversion cost again.
        preview_url_for(document_id, doc.filename, doc.minio_key)
    except Exception:
        logger.exception(
            "HWP/HWPX preview generation failed; RAG citations keep page_number=1",
            extra={"document_id": document_id},
        )
        return

    pages_text = pdf_pages_text_for(document_id)
    if not pages_text:
        return

    normalized_pages = [_normalize_ws(p["text"]) for p in pages_text]

    table_iter = iter(only_page.table_candidates)
    cursor = 0
    unmatched = 0
    assigned: list[tuple] = []  # (block, page_number)
    for block in blocks:
        if block.block_type == "table":
            # block.text is "[표 N]\n{cell | cell | cell}" for display — that
            # header and " | " separator never appear in the PDF's linearized
            # table text, so matching on block.text directly would never hit.
            # Match on the raw cell text instead (order matches table_candidates
            # 1:1 — see hwp_adapter.py's enumerate(table_candidates) loop).
            from app.pipeline.adapters.nested_tables import is_inner_table_title

            table = next(table_iter)
            cell_keys = _table_cell_keys(table.rows, table.spans)
            needle = "".join(cell_keys)[:_REPAGINATE_ANCHOR_CHARS]
            # 칸 안에서 떼어 낸 표는 바깥 표 바로 뒤에 있다. 뒤쪽의 같은 표와 맞아 멀리 건너뛰지 않게 다음 쪽까지만 찾는다
            # (NS-AM 05.03 의 성능 표가 12쪽으로 갔다, 2026-11-20)
            search_end = (
                min(len(normalized_pages), cursor + 1 + _REPAGINATE_MAX_CELL_JUMP)
                if is_inner_table_title(table.title) else len(normalized_pages)
            )
        else:
            cell_keys = []
            needle = _CAPTION_LABEL_RE.sub("", _normalize_ws(block.text), count=1)[:_REPAGINATE_ANCHOR_CHARS]
            # 짧은 글(장마다 되풀이되는 "1. 분석 개요" 같은 제목)은 먼 뒤쪽의 같은 글과 맞기 쉬워 가까운 쪽에서만 찾는다
            search_end = (
                min(len(normalized_pages), cursor + 1 + _REPAGINATE_SHORT_MAX_JUMP)
                if len(needle) < _REPAGINATE_SHORT_NEEDLE_CHARS else len(normalized_pages)
            )
        found_at = _page_starting_needle(needle, normalized_pages, cursor, search_end) if needle else None
        if found_at is None and cell_keys:
            found_at = _page_by_distinct_cell(cell_keys, normalized_pages, cursor)
        if found_at is None:
            # No match from the current page onward — likely reconstruction
            # drift (whitespace, a block spanning a page break). Stay on the
            # current page rather than guessing forward or rewinding, so
            # ordering stays monotonic and a bad match can't cascade.
            found_at = cursor
            unmatched += 1
        cursor = found_at
        assigned.append((block, pages_text[found_at]["page_number"]))

    if unmatched:
        logger.info(
            "HWP/HWPX repagination: %d/%d blocks had no direct match in the preview PDF",
            unmatched, len(blocks), extra={"document_id": document_id},
        )

    pages_by_number: dict[int, RawPage] = {}
    for block, page_number in assigned:
        block.page_number = page_number
        page = pages_by_number.get(page_number)
        if page is None:
            page = RawPage(
                page_number=page_number,
                width=only_page.width,
                height=only_page.height,
                text_blocks=[],
                table_candidates=[],
                image_regions=[],
            )
            pages_by_number[page_number] = page
        page.text_blocks.append(block)

    # Each RawTableCandidate has a matching "[표 N]" text block created in the
    # same order in hwp_adapter.py — reuse the page number already resolved
    # for that block rather than re-deriving/re-matching the rendered text.
    table_pages = [page_number for block, page_number in assigned if block.block_type == "table"]
    for table, page_number in zip(only_page.table_candidates, table_pages):
        table.page_number = page_number
        pages_by_number[page_number].table_candidates.append(table)

    # 그림은 어댑터가 정해 둔 자리(그림이 들어 있던 문단, region.anchor)의 쪽으로 간다. 자리를 모르는 그림은
    # 첫 쪽에 둔다(예전에는 모든 그림이 첫 쪽에 붙어 NS-AM 검사매뉴얼의 그림 글이 표지 뒤에 몰렸다, 2026-11-23)
    first_page_number = next(iter(pages_by_number)) if pages_by_number else 1
    page_of_block = {id(block): page_number for block, page_number in assigned}
    for region in only_page.image_regions:
        page_number = page_of_block.get(id(region.anchor), first_page_number)
        region.page_number = page_number
        pages_by_number.setdefault(
            page_number,
            RawPage(
                page_number=page_number,
                width=only_page.width,
                height=only_page.height,
                text_blocks=[],
                table_candidates=[],
                image_regions=[],
            ),
        ).image_regions.append(region)

    parsed.pages = [pages_by_number[n] for n in sorted(pages_by_number)]
    # 쪽수는 렌더링된 PDF 의 전체 쪽수 — 텍스트 블록이 없는 쪽(빈 쪽·그림 쪽)도 쪽으로 센다.
    parsed.page_count = len(pages_text)
