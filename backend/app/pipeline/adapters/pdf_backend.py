"""PDF 읽기 공용 층(pypdfium2, 2026-11-30 PyMuPDF 교체).

PyMuPDF(AGPL)로 하던 일(쪽 수와 문서 정보, 쪽 글, 낱말과 줄, 그린 도형과 그림 위치, 그림 꺼내기, 렌더링,
글 찾기)을 PDFium(BSD/Apache)으로 한다. 글자는 pdf_chars 가 읽고, 글 조립은 pdfplumber 규칙을 따른다.

PDFium 은 스레드에 안전하지 않아 Docling 과 같은 잠금을 쓴다. 잠금은 `PdfFile.page()` 안에서만 잡고, 이 모듈의
쪽 단위 함수(page_text 등)는 그 안에서 부른다. 잠금은 재진입이 안 되므로 `page()` 안에서 다른 PdfFile 이나
PdfSymbolPages 를 부르지 않는다.

좌표는 모두 위쪽 원점(pt)이다. Docling 상자(왼쪽 아래 원점, top > bottom)는 `top_left_box` 로 바꾼다.
"""
from __future__ import annotations

import ctypes
import io
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as raw

from app.pipeline.adapters import pdf_chars

Box = tuple[float, float, float, float]

# 같은 줄로 보는 글자 윗변 차이(글자 크기에 대한 비율)
_SAME_LINE_SHARE = 0.5
# 글자 사이가 이만큼(pt) 넘게 벌어지면 공백으로 본다(pdfplumber x_tolerance 와 같은 값)
_SPACE_GAP = 3.0
# 같은 높이의 낱말이라도 글자 크기의 이 배수보다 멀면 다른 줄 토막으로 나눈다(표 칸, 목차 점선 뒤 쪽 번호)
_LINE_SPLIT_GAP = 1.0
_POINTS_PER_INCH = 72.0
# 글 찾기에서 끼어든 글자로 건너뛸 수 있는 연속 글자 수와, 다른 글상자로 보는 글자 크기 차이(배수)
_SKIP_RUN_MAX = 8
_SIZE_JUMP = 1.2


@dataclass(frozen=True)
class DocumentInfo:
    page_count: int
    title: str | None
    creation_date: str | None  # PDF 날짜 문자열("D:2024...") 그대로


class PdfFile:
    """처음 쓸 때 한 번만 여는 PDFium 문서. 경로나 바이트를 받는다."""

    def __init__(self, source: Path | str | bytes) -> None:
        self._source = source if isinstance(source, bytes) else str(source)
        self._doc: pdfium.PdfDocument | None = None

    def __enter__(self) -> PdfFile:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _open(self) -> pdfium.PdfDocument:
        if self._doc is None:
            self._doc = pdfium.PdfDocument(self._source)
        return self._doc

    def info(self) -> DocumentInfo:
        with pdf_chars.pdfium_lock():
            doc = self._open()
            meta = doc.get_metadata_dict(skip_empty=True)
            return DocumentInfo(len(doc), (meta.get("Title") or "").strip() or None, meta.get("CreationDate"))

    def page_count(self) -> int:
        with pdf_chars.pdfium_lock():
            return len(self._open())

    @contextmanager
    def page(self, page_no: int) -> Iterator[pdfium.PdfPage | None]:
        """1부터 센 쪽. 범위 밖이면 None. 블록 안에서 잠금을 잡고 있다."""
        with pdf_chars.pdfium_lock():
            doc = self._open()
            if page_no < 1 or page_no > len(doc):
                yield None
                return
            page = doc[page_no - 1]
            try:
                yield page
            finally:
                page.close()

    def close(self) -> None:
        if self._doc is not None:
            with pdf_chars.pdfium_lock():
                self._doc.close()
            self._doc = None


def top_left_box(box: Box, page_height: float) -> Box:
    """Docling 상자(왼쪽 아래 원점이면 top > bottom)를 위쪽 원점 (x0, top, x1, bottom) 으로."""
    left, first, right, second = box
    if first > second:
        first, second = page_height - first, page_height - second
    return min(left, right), min(first, second), max(left, right), max(first, second)


def _overlaps(char: dict, clip: Box) -> bool:
    return char["x0"] < clip[2] and char["x1"] > clip[0] and char["top"] < clip[3] and char["bottom"] > clip[1]


def chars_in(page, clip: Box | None = None) -> list[dict]:
    """쪽 글자(pdf_chars.page_chars). clip 을 주면 글자 상자가 그 영역에 걸친 것만(PyMuPDF clip 과 같은 규칙).
    글자 중심 규칙보다 표 영역 905개에서 PyMuPDF 와 글자가 같은 표가 많았다(882 → 893, 2026-11-30)."""
    chars = pdf_chars.page_chars(page)
    return [c for c in chars if _overlaps(c, clip)] if clip else chars


def _line_breaks(prev: dict, char: dict) -> bool:
    size = max(prev["size"], char["size"], 1.0)
    return abs(char["top"] - prev["top"]) > size * _SAME_LINE_SHARE or char["x0"] < prev["x0"] - size * 0.25


def _join_line(chars: list[dict]) -> str:
    out = [chars[0]["text"]]
    for prev, char in zip(chars, chars[1:]):
        if char["text"] != " " and prev["text"] != " " and char["x0"] - prev["x1"] > _SPACE_GAP:
            out.append(" ")
        out.append(char["text"])
    return " ".join("".join(out).split())


def stream_text(chars: list[dict]) -> str:
    """그려진 순서대로 읽은 글(줄마다 한 줄). PyMuPDF get_text() 의 저장 순서 읽기에 해당한다."""
    lines: list[list[dict]] = []
    for char in chars:
        if lines and not _line_breaks(lines[-1][-1], char):
            lines[-1].append(char)
        else:
            lines.append([char])
    texts = (_join_line(line) for line in lines)
    return "\n".join(t for t in texts if t)


def sorted_text(chars: list[dict]) -> str:
    """위에서 아래, 왼쪽에서 오른쪽으로 읽은 글. PyMuPDF get_text(sort=True) 에 해당한다."""
    from pdfplumber.utils import extract_text

    return extract_text(chars) if chars else ""


def page_text(page, clip: Box | None = None) -> str:
    return stream_text(chars_in(page, clip))


def page_texts(page) -> tuple[str, str]:
    """(저장 순서 글, 위치 정렬 글). 원본 재현율이 쪽마다 더 잘 맞는 순서를 고른다."""
    chars = pdf_chars.page_chars(page)
    return stream_text(chars), sorted_text(chars)


def _rows(chars: list[dict]) -> list[list[dict]]:
    """같은 높이(윗변 차이가 글자 크기의 _SAME_LINE_SHARE 이하)의 글자 묶음. 묶음 안은 왼쪽부터."""
    rows: list[list[dict]] = []
    for char in sorted(chars, key=lambda c: (c["top"], c["x0"])):
        size = max(char["size"], 1.0)
        if rows and abs(char["top"] - rows[-1][0]["top"]) <= size * _SAME_LINE_SHARE:
            rows[-1].append(char)
        else:
            rows.append([char])
    return [sorted(row, key=lambda c: c["x0"]) for row in rows]


def _segments(row: list[dict]) -> list[list[dict]]:
    """한 높이의 글자를 줄 토막으로 나눈다. 공백 글자가 메운 간격은 잇고, 비어 있는 간격이 글자 크기의
    _LINE_SPLIT_GAP 배보다 넓으면 나눈다(표의 옆 칸, 목차 점선 뒤 쪽 번호). PyMuPDF 의 줄 단위와 같게 맞췄다."""
    segments: list[list[dict]] = [[row[0]]]
    for prev, char in zip(row, row[1:]):
        if char["x0"] - prev["x1"] > max(prev["size"], char["size"], 1.0) * _LINE_SPLIT_GAP:
            segments.append([char])
        else:
            segments[-1].append(char)
    return segments


def _words(segment: list[dict]) -> list[list[dict]]:
    """줄 토막의 낱말. 공백 글자나 _SPACE_GAP 보다 넓은 간격에서 나눈다(영역 원본 글 읽기와 같은 규칙)."""
    words: list[list[dict]] = []
    prev = None
    for char in segment:
        if char["text"].isspace():
            prev = None
            continue
        if prev is None or char["x0"] - prev["x1"] > _SPACE_GAP:
            words.append([char])
        else:
            words[-1].append(char)
        prev = char
    return words


def page_words(page, clip: Box | None = None) -> list[tuple]:
    """낱말 (x0, top, x1, bottom, 글, 블록, 줄, 낱말 번호). PyMuPDF get_text("words") 모양이다."""
    out: list[tuple] = []
    line_no = 0
    for row in _rows(chars_in(page, clip)):
        for segment in _segments(row):
            for word_no, word in enumerate(_words(segment)):
                out.append((min(c["x0"] for c in word), min(c["top"] for c in word), max(c["x1"] for c in word),
                            max(c["bottom"] for c in word), "".join(c["text"] for c in word), 0, line_no, word_no))
            line_no += 1
    return out


Matrix = pdf_chars.Matrix
_IDENTITY = pdf_chars.IDENTITY
_MAX_FORM_DEPTH = pdf_chars.MAX_FORM_DEPTH
_matrix = pdf_chars.object_matrix
_compose = pdf_chars.compose
_transform = pdf_chars.transform_box


def _bounds(handle) -> Box:
    left, bottom, right, top = (ctypes.c_float() for _ in range(4))
    raw.FPDFPageObj_GetBounds(handle, *(ctypes.byref(v) for v in (left, bottom, right, top)))
    return left.value, bottom.value, right.value, top.value


def _walk(handles, outer: Matrix, kinds: set[int], depth: int = 0) -> Iterator[tuple[object, Box]]:
    """(객체 핸들, 쪽 좌표 상자). 양식 객체 안의 객체는 양식 행렬을 거쳐 쪽 좌표로 바꾼다.
    PDFium 의 양식 안 객체 상자는 양식 좌표라 그대로 쓰면 자리가 틀린다."""
    for handle in handles:
        kind = raw.FPDFPageObj_GetType(handle)
        if kind == raw.FPDF_PAGEOBJ_FORM and depth < _MAX_FORM_DEPTH:
            inner = _compose(_matrix(handle), outer)
            children = (raw.FPDFFormObj_GetObject(handle, i) for i in range(raw.FPDFFormObj_CountObjects(handle)))
            yield from _walk(children, inner, kinds, depth + 1)
        elif kind in kinds:
            yield handle, _transform(_bounds(handle), outer)


def _objects(page, kinds: set[int]) -> Iterator[tuple[object, Box]]:
    handles = (raw.FPDFPage_GetObject(page.raw, i) for i in range(raw.FPDFPage_CountObjects(page.raw)))
    yield from _walk(handles, _IDENTITY, kinds)


def object_text(page) -> str:
    """텍스트 객체를 그려진 순서대로 하나씩 읽어 객체마다 한 줄로 이은 글(PyMuPDF get_text() 의 글상자 단위 읽기).

    PDFium 텍스트 페이지는 같은 높이에 놓인 다른 객체의 글자를 한 줄로 합쳐, 슬라이드 도식의 글상자나 표 칸 글이
    서로 이어 붙는다. 같은 자리에 겹쳐 그려 텍스트 페이지에서 지워진 객체는 글이 비어 빠진다."""
    textpage = page.get_textpage()
    try:
        parts: list[str] = []
        for handle, _ in _objects(page, {raw.FPDF_PAGEOBJ_TEXT}):
            size = raw.FPDFTextObj_GetText(handle, textpage.raw, None, 0)
            if size <= 2:  # 끝 널 문자(2바이트)만 있으면 빈 글
                continue
            buffer = (ctypes.c_ushort * (size // 2))()
            raw.FPDFTextObj_GetText(handle, textpage.raw, buffer, size)
            text = bytes(buffer)[:size - 2].decode("utf-16-le", errors="ignore")
            if text.strip():
                parts.append(" ".join(text.split()))
        return "\n".join(parts)
    finally:
        textpage.close()


def _to_top_left(page, box: Box) -> Box:
    page_left, _, _, page_top = page.get_cropbox()
    left, bottom, right, top = box
    return left - page_left, page_top - top, right - page_left, page_top - bottom


def drawing_boxes(page) -> list[Box]:
    """그린 도형(경로 객체, 양식 안 것 포함)의 상자."""
    return [_to_top_left(page, box) for _, box in _objects(page, {raw.FPDF_PAGEOBJ_PATH})]


def image_boxes(page) -> list[Box]:
    """그림 객체(양식 안 것 포함)가 놓인 상자."""
    return [_to_top_left(page, box) for _, box in _objects(page, {raw.FPDF_PAGEOBJ_IMAGE})]


def _encoded_image(page, handle) -> bytes | None:
    """그림 객체의 원본 부호화 바이트(JPEG 등). 꺼낼 수 없으면 PNG 로 다시 부호화한다."""
    image = pdfium.PdfImage(handle, page=page, pdf=page.pdf)
    buffer = io.BytesIO()
    try:
        image.extract(buffer)
        data = buffer.getvalue()
        if data:
            return data
    except Exception:  # noqa: BLE001 - 특수 필터는 비트맵으로 다시 부호화한다
        pass
    bitmap = image.get_bitmap(render=False)
    out = io.BytesIO()
    bitmap.to_pil().save(out, format="PNG")
    return out.getvalue()


def page_images(page) -> list[tuple[Box, bytes]]:
    """쪽의 그림(상자, 부호화 바이트). 같은 그림을 여러 번 그렸으면 한 번만 넣는다."""
    out: list[tuple[Box, bytes]] = []
    seen: set[bytes] = set()
    for handle, box in _objects(page, {raw.FPDF_PAGEOBJ_IMAGE}):
        data = _encoded_image(page, handle)
        if not data or data in seen:
            continue
        seen.add(data)
        out.append((_to_top_left(page, box), data))
    return out


def render(page, dpi: int, clip: Box | None = None):
    """쪽(또는 clip 영역)을 dpi 로 그린 PIL 그림(RGB)."""
    scale = dpi / _POINTS_PER_INCH
    crop = (0, 0, 0, 0)
    if clip is not None:
        width, height = pdf_chars.page_size(page)
        crop = (max(0.0, clip[0]), max(0.0, height - clip[3]), max(0.0, width - clip[2]), max(0.0, clip[1]))
    return page.render(scale=scale, crop=crop).to_pil().convert("RGB")


def render_png(page, dpi: int, clip: Box | None = None) -> bytes:
    out = io.BytesIO()
    render(page, dpi, clip).save(out, format="PNG")
    return out.getvalue()


def _line_boxes(chars: list[dict]) -> list[Box]:
    """글자들을 줄마다 묶은 상자."""
    boxes: list[list[dict]] = []
    for char in chars:
        if boxes and not _line_breaks(boxes[-1][-1], char):
            boxes[-1].append(char)
        else:
            boxes.append([char])
    return [(min(c["x0"] for c in line), min(c["top"] for c in line),
             max(c["x1"] for c in line), max(c["bottom"] for c in line)) for line in boxes]


def _searchable(text: str) -> str:
    """찾기에 쓰는 글자만 남긴다. 공백과 사용자 영역 문자(아이콘 글꼴, PDFium 은 글로 내지 않는다)는 뺀다."""
    return "".join(ch for ch in text if not ch.isspace() and unicodedata.category(ch) != "Co")


def _interloper(anchor: dict, char: dict) -> bool:
    """그려진 순서에서 찾는 글 사이에 끼어든 다른 글상자의 글자인가. 앞서 맞춘 글자와 다른 줄에 있거나 글자 크기가
    크게 다르면 그렇게 본다(슬라이드 제목 두 줄 사이에 그려진 장식 글자, 본문 줄에 겹쳐 놓은 각주 번호)."""
    small, large = sorted((max(anchor["size"], 1.0), max(char["size"], 1.0)))
    return _line_breaks(anchor, char) or large > small * _SIZE_JUMP


def _match_at(texts: list[str], chars: list[dict], start: int, target: str) -> list[int] | None:
    """texts[start] 부터 target 을 맞춰 본 글자 자리들. 끼어든 글자는 연속 _SKIP_RUN_MAX 자까지 건너뛰는데,
    앞뒤로 맞춘 두 글자 모두와 다른 줄이거나 크기가 달라야 한다(다음 줄 첫머리 글자를 건너뛰지 않게)."""
    matched = [start]
    index = start + 1
    for wanted in target[1:]:
        first_skip = index
        while index < len(texts) and texts[index] != wanted:
            if index - first_skip >= _SKIP_RUN_MAX or not _interloper(chars[matched[-1]], chars[index]):
                return None
            index += 1
        if index >= len(texts) or not all(_interloper(chars[i], chars[index]) for i in range(first_skip, index)):
            return None
        matched.append(index)
        index += 1
    return matched


def search(page, needle: str) -> list[Box]:
    """쪽 글에서 needle 을 찾은 자리들(대소문자와 공백, 줄바꿈 무시). 찾은 글이 여러 줄이면 줄마다 상자 하나.

    청크 줄은 PDF 의 줄바꿈 자리를 공백으로 이어 적으므로 공백을 빼고 견준다. 글자는 그려진 순서대로 잇되,
    그 순서에 다른 글상자 글자가 끼어 있으면 건너뛴다(PyMuPDF 대조에서 놓친 15쪽 중 7쪽, 2026-11-30)."""
    chars = [c for c in pdf_chars.page_chars(page) if _searchable(c["text"])]
    texts = [c["text"].casefold() for c in chars]
    target = _searchable(needle).casefold()
    if any(len(text) != 1 for text in texts):  # 대소문자 바꿈으로 길이가 달라지는 글자(ß 등)가 있으면 그대로 견준다
        texts, target = [c["text"] for c in chars], _searchable(needle)
    boxes: list[Box] = []
    start = 0
    while target and start < len(texts):
        matched = _match_at(texts, chars, start, target) if texts[start] == target[0] else None
        if matched:
            boxes.extend(_line_boxes([chars[i] for i in matched]))
            start = matched[-1] + 1
        else:
            start += 1
    return boxes


def image_to_pdf_bytes(path: Path) -> bytes:
    """그림 파일을 장마다 한 쪽인 PDF 로(여러 장 TIFF 는 장마다 한 쪽)."""
    from PIL import Image, ImageSequence

    with Image.open(path) as image:
        frames = [frame.convert("RGB") for frame in ImageSequence.Iterator(image)]
        resolution = float((image.info.get("dpi") or (_POINTS_PER_INCH,))[0] or _POINTS_PER_INCH)
    out = io.BytesIO()
    frames[0].save(out, format="PDF", save_all=True, append_images=frames[1:], resolution=resolution)
    return out.getvalue()
