"""인용 위치 표시(전체 점검 1-7, 2026-11-16).

답변이 인용한 청크가 원문의 어느 자리인지, 그 쪽을 그림으로 그리고 근거 영역에 색을 입혀 돌려준다.
브라우저의 PDF 보기(iframe)에는 영역을 그릴 수 없어서 서버에서 그린다.

영역은 두 가지 방법으로 찾는다.
1. Docling이 남긴 요소 좌표(Document.elements의 bbox). 청크가 나온 구조 노드의 element_id로 잇는다.
2. 좌표가 없으면(HWP, DOCX, 예전 엔진) 청크의 줄을 그 쪽의 글자 층에서 찾는다.
글자 층이 없는 스캔본은 둘 다 안 되므로 쪽만 보여 주고, 찾은 영역 수 0을 돌려준다.
"""
from dataclasses import dataclass

RENDER_DPI = 110
_FILL = (1.0, 0.85, 0.2)
_STROKE = (0.9, 0.45, 0.0)
_FILL_OPACITY = 0.3
# 글자 층에서 찾을 때 쓰는 줄의 수와 길이. 줄이 길면 줄바꿈 위치가 달라 못 찾는다
_MAX_SNIPPETS = 12
_SNIPPET_CHARS = 30
_MIN_SNIPPET_CHARS = 6
# 지정한 쪽에서 못 찾았을 때 다른 쪽을 훑는 범위
_MAX_SCAN_PAGES = 300


@dataclass(frozen=True)
class HighlightTarget:
    page_number: int
    # Docling 좌표의 상자들(같은 쪽의 것만)
    boxes: tuple[tuple[float, float, float, float], ...]
    snippets: tuple[str, ...]


def snippets_from(text: str) -> tuple[str, ...]:
    """청크 본문에서 글자 층 검색에 쓸 줄을 고른다. 표의 칸막이 줄과 너무 짧은 줄은 뺀다."""
    out = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("|") or stripped.startswith("[표 "):
            continue
        if len(stripped) < _MIN_SNIPPET_CHARS:
            continue
        out.append(stripped[:_SNIPPET_CHARS])
        if len(out) >= _MAX_SNIPPETS:
            break
    return tuple(out)


def build_target(chunk, node_element_ids: list[str], elements: list | None) -> HighlightTarget:
    """청크와 그 구조 노드, 문서 요소에서 표시할 쪽과 영역을 정한다."""
    wanted = {i for i in [getattr(chunk, "element_id", None), *node_element_ids] if i}
    matched = [
        e for e in (elements or [])
        if isinstance(e, dict) and e.get("id") in wanted and e.get("bbox") and e.get("page")
    ]
    page_number = chunk.page_start or (min(e["page"] for e in matched) if matched else 1)
    boxes = tuple(tuple(float(v) for v in e["bbox"][:4]) for e in matched if e["page"] == page_number)
    return HighlightTarget(
        page_number=page_number, boxes=boxes,
        snippets=snippets_from(chunk.original_text or chunk.chunk_text),
    )


Box = tuple[float, float, float, float]


def _search(page, snippets: tuple[str, ...]) -> list[Box]:
    from app.pipeline.adapters.pdf_backend import search

    return [box for snippet in snippets for box in search(page, snippet)]


def _visible(boxes: list[Box], width: float, height: float) -> list[Box]:
    """넓이가 있고 쪽과 겹치는 상자만."""
    return [b for b in boxes if b[2] > b[0] and b[3] > b[1] and b[0] < width and b[2] > 0 and b[1] < height and b[3] > 0]


def _locate(pdf, page_number: int, target: HighlightTarget) -> tuple[int, list[Box]]:
    """(그릴 쪽, 위쪽 원점 상자들). Docling 상자가 없으면 글자 층에서 찾고, 그 쪽에 없으면 다른 쪽을 훑는다."""
    from app.pipeline.adapters.pdf_backend import pdf_chars, top_left_box

    with pdf.page(page_number) as page:
        height = pdf_chars.page_size(page)[1]
        boxes = [top_left_box(box, height) for box in target.boxes] or _search(page, target.snippets)
    if boxes or not target.snippets:
        return page_number, boxes
    # DOCX와 HWP는 쪽 번호가 미리보기 PDF의 쪽과 어긋날 수 있다. 다른 쪽에서 가장 많이 맞는 쪽(같으면 앞쪽)을 고른다
    best_page, best = page_number, []
    for other in range(1, min(pdf.page_count(), _MAX_SCAN_PAGES) + 1):
        with pdf.page(other) as page:
            found = _search(page, target.snippets)
        if len(found) > len(best):
            best_page, best = other, found
    return best_page, best


def _draw(image, boxes: list[Box], scale: float):
    from PIL import Image, ImageDraw

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    fill = (*(round(v * 255) for v in _FILL), round(_FILL_OPACITY * 255))
    stroke = tuple(round(v * 255) for v in _STROKE)
    pixels = [tuple(round(v * scale) for v in box) for box in boxes]
    shade = ImageDraw.Draw(overlay)
    for box in pixels:
        shade.rectangle(box, fill=fill)
    out = Image.alpha_composite(image.convert("RGBA"), overlay)
    outline = ImageDraw.Draw(out)
    for box in pixels:
        outline.rectangle(box, outline=stroke, width=max(1, round(scale)))
    return out.convert("RGB")


def render_highlight(pdf_bytes: bytes, target: HighlightTarget) -> tuple[bytes, int, int]:
    """(PNG, 실제로 그린 쪽 번호, 표시한 영역 수). 쪽 번호가 범위를 벗어나면 가까운 쪽으로 맞춘다."""
    import io

    from app.pipeline.adapters.pdf_backend import PdfFile, pdf_chars, render

    with PdfFile(pdf_bytes) as pdf:
        count = pdf.page_count()
        if count == 0:
            raise ValueError("빈 PDF입니다")
        page_number, boxes = _locate(pdf, max(1, min(target.page_number, count)), target)
        with pdf.page(page_number) as page:
            boxes = _visible(boxes, *pdf_chars.page_size(page))
            image = render(page, RENDER_DPI)
    out = io.BytesIO()
    _draw(image, boxes, RENDER_DPI / 72).save(out, format="PNG")
    return out.getvalue(), page_number, len(boxes)
