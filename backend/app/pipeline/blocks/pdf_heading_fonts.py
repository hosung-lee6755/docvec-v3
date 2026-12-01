"""Docling 제목 요소의 실제 글자 크기를 원본 PDF 텍스트 레이어에서 읽는다.

구조 보정(structure_refine)은 bbox 높이·너비로 글자 크기를 어림하는데, "□"처럼 폭이 넓은 기호가 섞이면 크게 잡힌다.
디지털협업공장 공고문(2026-11-20)에서 "1. 사업 개요"(10.7pt)가 11.0, 바로 아래 "□ 사업 개요"(10.7pt)가 13.0으로
어림돼 장 제목이 □ 제목보다 낮은 단계가 됐다. 텍스트 레이어가 있으면 그 크기를 쓴다.
"""
import logging
from collections import Counter

logger = logging.getLogger(__name__)

HEADING_ELEMENT_TYPES = frozenset({"title", "section_header", "section-header"})


# 영역 테두리에 걸친 글자를 놓치지 않을 여유(pt)
_CLIP_PAD = 1.0


def dominant_span_size(page, bbox) -> float | None:
    """bbox(Docling 좌표, 어느 원점이든) 안 글자들이 가장 많이 쓴 글자 크기(소수 첫째 자리).
    PDFium 쪽(pdf_backend)이며 호출하는 쪽이 잠금을 잡는다."""
    from app.pipeline.adapters import pdf_backend

    x0, top, x1, bottom = pdf_backend.top_left_box(tuple(bbox), pdf_backend.pdf_chars.page_size(page)[1])
    clip = (x0 - _CLIP_PAD, top - _CLIP_PAD, x1 + _CLIP_PAD, bottom + _CLIP_PAD)
    counts = Counter(round(c["size"], 1) for c in pdf_backend.chars_in(page, clip) if c["text"].strip())
    return counts.most_common(1)[0][0] if counts else None


def heading_font_sizes(pdf_bytes: bytes, elements: list[dict]) -> dict[str, float]:
    """제목 요소 id → 실제 글자 크기. 원본을 못 읽거나 텍스트 레이어가 없으면 빈 사전(어림값을 쓴다)."""
    targets = [
        el for el in elements
        if el.get("type") in HEADING_ELEMENT_TYPES and el.get("bbox") and len(el["bbox"]) == 4 and el.get("page")
    ]
    if not targets or not pdf_bytes:
        return {}
    try:
        from app.pipeline.adapters.pdf_backend import PdfFile

        sizes: dict[str, float] = {}
        with PdfFile(pdf_bytes) as pdf:
            for el in targets:
                with pdf.page(el["page"]) as page:
                    size = dominant_span_size(page, el["bbox"]) if page is not None else None
                if size:
                    sizes[el["id"]] = size
        return sizes
    except Exception:
        logger.warning("heading font sizes: failed to read the original PDF", exc_info=True)
        return {}
