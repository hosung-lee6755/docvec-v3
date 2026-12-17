"""Docling 어댑터가 쓰는 항목·표 보조 함수: 라벨 구분, 표 격자와 머리 행, 선 있는 표 보완, 표 캡션 (docling_adapter.py에서 분리)."""

import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app.pipeline.adapters.base import (
    RawPage,
    RawTableCandidate,
    RawTextBlock,
)
from app.pipeline.adapters.native_spacing import (
    choose_spacing,
    restore_marker,
)
from app.pipeline.adapters.outline_table_cells import OutlineTableReader
from app.pipeline.adapters.hwpx_structure import grid_from_cells
from app.pipeline.adapters.ruled_tables import RuledTable, find_ruled_tables, match_ruled_table
from app.pipeline.adapters.table_text_coverage import TextLine, missing_lines, refill_cells
from app.pipeline.blocks.table_markdown import rows_to_markdown


# Docling DocItemLabel 값 -> 우리 쪽 block_type/요소 type 매핑. 매핑에 없는
# 라벨(예: caption, footnote 등 세분화된 것들)은 "paragraph"로 취급 —
# structure_analyze(Phase 2)가 이 값을 보고 세분화를 원하면 그때 추가한다.
_TABLE_LABELS = {"table"}
_HEADING_LABELS = {"title", "section_header", "section-header"}
_HEADER_LABELS = {"page_header", "page-header"}
_FOOTER_LABELS = {"page_footer", "page-footer"}
_PICTURE_LABELS = {"picture", "figure"}
_LIST_ITEM_LABELS = {"list_item", "list-item"}
_CAPTION_LABELS = {"caption"}


def _with_list_marker(item, text: str, native_text: str = "") -> str:
    """목록 항목 글 앞에 원문의 기호("◦", "1.", "-")를 되살린다.

    Docling 은 기호를 marker 로 떼어 내고 text 에는 기호 없는 글만 둔다. 공고문의 "◦ (신청 기간)" 이 "(신청 기간)" 으로,
    Pub120 의 "1. A requirement" 가 "A requirement" 로 저장되어 원문의 번호와 글머리표가 RAG 본문에서 사라졌다
    (2026-11-26). Docling 은 원문에 기호가 없어도 기본 기호를 넣을 수 있어, 원래 글(orig)이 그 기호로 시작할 때만 붙인다."""
    marker = (getattr(item, "marker", "") or "").strip()
    orig = (getattr(item, "orig", "") or "").lstrip()
    if not marker or not text or not orig.startswith(marker):
        return text
    glyph = restore_marker(marker, native_text)  # Docling 은 "•" 를 "·" 로 적는다
    if text.startswith((marker, glyph)):
        return text
    return f"{glyph} {text}"


def _item_label(item) -> str:
    label = getattr(item, "label", None)
    if label is None:
        return "text"
    return str(getattr(label, "value", label)).lower()


def _item_page_and_bbox(item) -> tuple[int, tuple[float, float, float, float] | None]:
    prov = getattr(item, "prov", None) or []
    if not prov:
        return 1, None
    first = prov[0]
    page_no = getattr(first, "page_no", None) or getattr(first, "page", None) or 1
    bbox_obj = getattr(first, "bbox", None)
    if bbox_obj is None:
        return page_no, None
    try:
        bbox = (
            float(getattr(bbox_obj, "l", 0.0)),
            float(getattr(bbox_obj, "t", 0.0)),
            float(getattr(bbox_obj, "r", 0.0)),
            float(getattr(bbox_obj, "b", 0.0)),
        )
    except (TypeError, ValueError):
        bbox = None
    return page_no, bbox


def _table_rows(table_item) -> list[list[str]]:
    """표를 [머리글, 행, 행, ...]으로 바꾼다. Docling이 머리글 행을 알아보지 못하면 열 이름이 0, 1, 2…가
    되는데, 그때는 번호 대신 첫 행을 머리글로 쓴다(번호 머리글 표 87개, 2026-11-13 검토)."""
    try:
        df = table_item.export_to_dataframe()
    except Exception:
        return []
    body = [[str(v) for v in row] for row in df.itertuples(index=False)]
    header = [str(c) for c in df.columns]
    if header == [str(i) for i in range(len(header))]:
        return body
    return [header, *body]


def _outline_cell_texts(page_height: float, cells: list, reader: OutlineTableReader, page_no: int) -> list[str] | None:
    """칸마다 OCR 글(칸 순서). 윤곽선 글자 표가 아니거나 하나도 읽지 못하면 None 이다."""
    if not page_height or not cells:
        return None
    boxes = [_cell_box(cell, page_height) for cell in cells]
    known = [box for box in boxes if box is not None]
    texts = reader.read(page_no, known)
    if not texts:
        return None
    return [texts.get(box, "") if box is not None else "" for box in boxes]


def _table_grid(table_item, texts: list[str] | None = None) -> tuple[list[list[str]], list[dict] | None]:
    """표 칸 목록으로 격자를 만든다. 합친 칸의 글은 HWP·HTML 표와 같은 규칙으로 둔다.

    export_to_dataframe()은 여러 열에 걸친 칸의 글을 열마다 복사해, 실측한 문서에서 같은 글이 한 행에
    일곱 번 들어갔다(2026-11-17). 세로로 합친 칸만 행마다 글을 두고 가로로 합친 칸은 첫 열에만 둔다.
    칸 정보가 없으면 예전처럼 DataFrame으로 만든다.

    머리 행이 여러 줄이면("냉방" 아래 "건구온도", "습구온도") 열마다 한 줄로 합친다. 큰 표를 나눌 때는
    첫 행만 조각마다 되풀이하므로, 두 줄로 두면 둘째 줄 열 이름이 둘째 조각부터 사라진다.

    texts 는 칸마다 쓸 글(table_cells 와 같은 순서)이다. 원본 글자 층에서 빠진 줄을 되돌려 넣은 글을 넘긴다.
    """
    cells = getattr(getattr(table_item, "data", None), "table_cells", None)
    if not cells:
        return _table_rows(table_item), None
    texts = texts if texts is not None and len(texts) == len(cells) else [(c.text or "") for c in cells]
    pairs = list(zip(cells, texts))
    header_count = _header_row_count(cells)
    if header_count < 2:
        rows, spans = grid_from_cells([_cell_tuple(c, text=t) for c, t in pairs])
        return rows, spans or None
    body = [(c, t) for c, t in pairs if c.start_row_offset_idx >= header_count]
    context = [_cell_tuple(c, row_shift=header_count, text=t) for c, t in pairs]  # 머리글 줄은 음수 번호
    body_rows, body_spans = grid_from_cells([_cell_tuple(c, row_shift=header_count, text=t) for c, t in body], context)
    header = _merged_header([c for c in cells if c.start_row_offset_idx < header_count])
    width = max(len(header), *(len(r) for r in body_rows)) if body_rows else len(header)
    rows = [header + [""] * (width - len(header)), *(r + [""] * (width - len(r)) for r in body_rows)]
    spans = [{**s, "row": s["row"] + 1} for s in body_spans]
    return rows, spans or None


# 이보다 많은 줄을 머리 행으로 보지 않는다(본문 전체가 머리 행으로 표시된 표를 막는다)
_MAX_HEADER_ROWS = 3


def _cell_tuple(cell, row_shift: int = 0, text: str | None = None) -> tuple[int, int, int, int, str]:
    return (
        cell.start_row_offset_idx - row_shift, cell.start_col_offset_idx,
        max(cell.row_span, 1), max(cell.col_span, 1), ((cell.text if text is None else text) or "").strip(),
    )


def _cell_box(cell, page_height: float):
    """Docling 칸 좌표를 위쪽 원점으로 바꾼다. 좌표가 없으면 None."""
    bbox = getattr(cell, "bbox", None)
    if bbox is None or not page_height:
        return None
    try:
        box = bbox.to_top_left_origin(page_height=page_height)
        return (float(box.l), float(box.t), float(box.r), float(box.b))
    except (AttributeError, TypeError, ValueError):
        return None


def _refilled_cell_texts(table_item, page_height: float, lines: list[TextLine]) -> list[str] | None:
    """Docling 칸 글에 원본 글자 층에서 빠진 줄을 칸 좌표로 되돌려 넣은 칸 글 목록(table_cells 순서).
    칸 정보가 없거나 빠진 줄이 없으면 None(그대로 쓴다)."""
    cells = getattr(getattr(table_item, "data", None), "table_cells", None)
    if not cells or not lines:
        return None
    texts = [(c.text or "") for c in cells]
    dropped = missing_lines(lines, texts)
    if not dropped:
        return None
    return refill_cells([_cell_box(c, page_height) for c in cells], texts, dropped)


def _respaced_cell_texts(table_item, page_height: float, texts: list[str], read_region) -> list[str]:
    """칸마다 칸 영역의 원본 글자와 견줘 띄어쓰기가 덜 깨진 쪽을 쓴다(본문의 choose_spacing 과 같은 규칙).
    Docling 칸 글은 "Display는화면에서가장"처럼 줄이 바뀌는 자리와 낱말 사이 공백을 잃는다(UIUX 가이드라인 80쪽)."""
    cells = getattr(getattr(table_item, "data", None), "table_cells", None) or []
    respaced = list(texts)
    for index, cell in enumerate(cells):
        box = _cell_box(cell, page_height)
        if box is not None and respaced[index].strip():
            respaced[index] = choose_spacing(respaced[index], read_region(box))
    return respaced


def _ruled_table_texts(table: RuledTable) -> list[str]:
    nested = [cell for inner in table.nested for row in inner.rows for cell in row]
    return [table.title or "", *(cell for row in table.rows for cell in row), *nested]


def _docling_misses_less(table_item, ruled: RuledTable, lines: list[TextLine]) -> bool:
    """선 표보다 Docling 표가 원본 줄을 덜 빠뜨렸는가. 칸 안 표가 있는 선 표는 그대로 쓴다.

    빠진 줄을 되돌려 넣기 전 Docling 칸 글로 견준다. 넣은 뒤 글로 견주면 Docling 쪽 빠진 줄이 늘 0에 가까워,
    칸 순서를 지킨 선 표 대신 글 순서가 뒤섞인 Docling 표를 골랐다(세원화성 진단보고서 53쪽, 2026-11-23)."""
    if ruled.nested or not lines:
        return False
    cells = getattr(getattr(table_item, "data", None), "table_cells", None) or []
    docling_texts = [(c.text or "") for c in cells]
    return len(missing_lines(lines, docling_texts)) < len(missing_lines(lines, _ruled_table_texts(ruled)))


def _header_row_count(cells) -> int:
    """맨 위에서부터 칸이 모두 열 머리(column_header)인 줄 수."""
    by_row: dict[int, list] = {}
    for cell in cells:
        by_row.setdefault(cell.start_row_offset_idx, []).append(cell)
    count = 0
    while count < _MAX_HEADER_ROWS and by_row.get(count) and all(
        getattr(c, "column_header", False) for c in by_row[count]
    ):
        count += 1
    return count


def _merged_header(header_cells) -> list[str]:
    """여러 줄 머리 행을 열마다 위에서 아래 순서로 이어 붙인 한 줄로 만든다. 같은 글은 한 번만 쓴다."""
    width = max(c.start_col_offset_idx + max(c.col_span, 1) for c in header_cells)
    parts: list[list[str]] = [[] for _ in range(width)]
    for cell in sorted(header_cells, key=lambda c: (c.start_row_offset_idx, c.start_col_offset_idx)):
        text = (cell.text or "").strip()
        for col in range(cell.start_col_offset_idx, cell.start_col_offset_idx + max(cell.col_span, 1)):
            if text and text not in parts[col]:
                parts[col].append(text)
    return [" ".join(p) for p in parts]


def _top_left_bbox(item, page_height: float) -> tuple[float, float, float, float] | None:
    """Docling 좌표(아래쪽 원점일 수 있다)를 pdfplumber와 같은 위쪽 원점 좌표로 바꾼다."""
    prov = getattr(item, "prov", None) or []
    if not prov or not page_height:
        return None
    try:
        box = prov[0].bbox.to_top_left_origin(page_height=page_height)
        return (float(box.l), float(box.t), float(box.r), float(box.b))
    except (AttributeError, TypeError, ValueError):
        return None


class _RuledTableSource:
    """Docling 표 자리에 선으로 그린 표가 있으면 그것을 돌려준다. 쪽마다 한 번만 읽는다."""

    def __init__(self, file_path: Path, warnings: list[str]) -> None:
        self._path = file_path
        self._warnings = warnings
        self._pdf = None
        self._pages: dict[int, list[RuledTable]] = {}
        self._used: set[int] = set()
        self._open_failed = False

    def _tables(self, page_no: int) -> list[RuledTable]:
        if page_no in self._pages:
            return self._pages[page_no]
        self._pages[page_no] = []
        if self._open_failed:
            return []
        try:
            if self._pdf is None:
                import pdfplumber

                self._pdf = pdfplumber.open(self._path)
        except Exception as exc:  # noqa: BLE001 - 암호화나 손상 PDF. 한 번만 알리고 Docling 결과를 쓴다
            self._open_failed = True
            self._warnings.append(f"ruled table reader could not open the PDF: {exc}")
            return []
        page = None
        try:
            page = self._pdf.pages[page_no - 1]
            self._pages[page_no] = find_ruled_tables(page)
        except Exception as exc:  # noqa: BLE001 - 선 표를 못 읽으면 Docling 결과를 그대로 쓴다
            self._warnings.append(f"page {page_no} ruled table read failed: {exc}")
        finally:
            if page is not None:
                page.close()  # 쪽마다 캐시한 문자와 선을 바로 놓는다(큰 문서의 메모리)
        return self._pages[page_no]

    def lookup(self, page_no: int, bbox) -> tuple[RuledTable | None, bool]:
        """(쓸 선 표, 이미 낸 선 표와 같은 자리인가)."""
        if self._path.suffix.lower() != ".pdf":
            return None, False
        match = match_ruled_table(self._tables(page_no), bbox)
        if match is None:
            return None, False
        if id(match) in self._used:
            return None, True
        self._used.add(id(match))
        return match, False

    def close(self) -> None:
        if self._pdf is not None:
            self._pdf.close()


def _table_caption(item, doc) -> str | None:
    try:
        caption = item.caption_text(doc)
    except (AttributeError, TypeError, ValueError):
        return None
    caption = " ".join((caption or "").split())
    return caption or None


# 표 바로 위 줄이 표 제목인지 보는 머리("[별표 1]", "<표 3-1>", "[표 2]", "별표 4", "표 9")
_CAPTION_LINE_RE = re.compile(
    r"^(?:\[\s*별\s*표\s*[\d\-]+\s*\]|<\s*표\s*[\d\-.]+\s*>|\[\s*표\s*[\d\-.]+\s*\]|별\s*표\s*[\d\-]+|표\s*[\d\-.]+)\s*\S"
)
_CAPTION_MAX_CHARS = 80


def _squashed(text: str) -> str:
    return "".join((text or "").split())


@dataclass(frozen=True)
class _TocBand:
    """옆 단까지 읽은 차례의 쪽, 높이 범위(아래·위), Docling 차례 영역의 오른쪽 끝, 옆 단 차례 줄(공백 뺀 글)."""
    page_no: int
    span: tuple[float, float]
    right_edge: float
    side_lines: tuple[str, ...]


# 차례 띠 안에 드는지 볼 때 위아래로 허용하는 여유(pt)
_TOC_BAND_PAD = 2.0


def _vertical_span(bbox) -> tuple[float, float]:
    if not bbox:
        return (0.0, 0.0)
    return (min(bbox[1], bbox[3]), max(bbox[1], bbox[3]))


def _already_in_toc(bands: list[_TocBand], page_no: int, bbox, text: str) -> bool:
    """글 항목이 같은 쪽 차례의 옆 단(차례 영역 오른쪽, 같은 높이)에 있고 그 글이 옆 단 차례 줄 하나에 이미 들어 있는지."""
    squashed = _squashed(text)
    if not squashed or not bbox:
        return False
    low, high = _vertical_span(bbox)
    left = min(bbox[0], bbox[2])
    return any(
        band.page_no == page_no and band.span[0] - _TOC_BAND_PAD <= low and high <= band.span[1] + _TOC_BAND_PAD
        and left >= band.right_edge - _TOC_BAND_PAD and any(squashed in line for line in band.side_lines)
        for band in bands
    )


def _caption_refs(item) -> set[str]:
    """표 항목이 가리키는 caption 항목들의 참조("#/texts/3")."""
    refs = getattr(item, "captions", None) or []
    return {ref.cref for ref in refs if getattr(ref, "cref", None)}


def _take_preceding_caption(page: RawPage, elements: list[dict]) -> str | None:
    """_preceding_caption 이 고른 줄을 표 제목으로 가져가며 그 줄의 본문 블록과 요소를 뺀다. 예전에는 그 줄이 본문에도
    남아 "[별표 1] 표 2 …" 가 두 번 나왔다(기계설비 매뉴얼, 2026-11-26 쪽별 중복 줄 대조)."""
    line = _preceding_caption(page)
    if line is None:
        return None
    block = page.text_blocks.pop()
    elements[:] = [element for element in elements if element["id"] != block.element_id]
    return line


def _preceding_caption(page: RawPage) -> str | None:
    """캡션이 없는 표의 제목으로 쓸, 같은 쪽에서 바로 앞에 나온 제목 줄. 기계설비 매뉴얼에서 제목 없는 표 169개 중
    50개가 "[별표 1] 표 2 냉·난방설비의 …" 같은 줄을 바로 위에 두었다(2026-11-19)."""
    if not page.text_blocks or page.text_blocks[-1].block_type == "table":
        return None
    line = " ".join(page.text_blocks[-1].text.split())
    if len(line) > _CAPTION_MAX_CHARS or not _CAPTION_LINE_RE.match(line):
        return None
    return line


def _emit_table(page: RawPage, elements: list[dict], section_path: list[str], rows: list[list[str]],
                spans: list[dict] | None, bbox, detected_as: str, title: str | None = None,
                parent_table_id: str | None = None, parent_cell: dict | None = None) -> str:
    """표 하나를 표 후보, 본문 블록, 요소로 남기고 표 id 를 돌려준다. 제목이 있으면 표 글 맨 위에 한 줄로 둔다.
    칸 안에서 떼어 낸 표는 바깥 표 id 와 들어 있던 칸을 함께 남긴다(nested_tables.py)."""
    table_id = str(uuid4())
    page.table_candidates.append(RawTableCandidate(
        page_number=page.page_number, rows=rows, bbox=bbox, id=table_id, spans=spans, title=title,
        parent_table_id=parent_table_id, parent_cell=parent_cell,
    ))
    markdown = rows_to_markdown(rows)
    if title:
        markdown = f"{title}\n{markdown}"
    # 표도 다른 요소처럼 text_blocks에 한 항목을 남겨야 element_spans가 맞는다(Phase 1 검증 중 발견).
    page.text_blocks.append(
        RawTextBlock(text=markdown, page_number=page.page_number, bbox=bbox, block_type="table", element_id=table_id)
    )
    elements.append({
        "id": table_id, "page": page.page_number, "type": "table", "bbox": bbox,
        "content": {"text": markdown, "markdown": markdown},
        "metadata": {
            "section_path": list(section_path), "is_header": False,
            "is_footer": False, "confidence": 1.0, "detected_as": detected_as,
            "order": len(elements), "is_caption": False,
            "table_rows": len(rows), "table_cols": len(rows[0]) if rows else 0,
            "style": None,
        },
    })
    return table_id
