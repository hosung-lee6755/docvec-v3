"""테스트용 PDF 를 pypdfium2 로 만든다(2026-11-30, PyMuPDF 교체로 fitz.new_page/insert_text 를 대신한다).

좌표는 위쪽 원점(pt)이다. 글은 PyMuPDF insert_text 처럼 (x, 기준선 y) 에 놓는다. 글꼴은 표준 14 글꼴 이름
("Helvetica", "Helvetica-Bold")이나 TrueType 파일 경로(한글은 HANGUL_FONT)를 쓴다.
"""
from __future__ import annotations

import ctypes
import re
from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as raw

HANGUL_FONT = "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"


@dataclass(frozen=True)
class Text:
    x: float
    y: float  # 기준선, 위쪽 원점
    text: str
    size: float = 11.0
    font: str = "Helvetica"


@dataclass(frozen=True)
class Rect:
    x0: float
    top: float
    x1: float
    bottom: float
    fill: tuple[int, int, int] | None = (0, 0, 0)
    stroke: float = 0.0  # 0 이면 테두리를 긋지 않는다


@dataclass(frozen=True)
class Line:
    x0: float
    y0: float
    x1: float
    y1: float
    width: float = 0.8


@dataclass(frozen=True)
class Picture:
    x0: float
    top: float
    x1: float
    bottom: float
    color: tuple[int, int, int] = (200, 30, 30)


@dataclass(frozen=True)
class Page:
    width: float = 300.0
    height: float = 200.0
    items: tuple = field(default_factory=tuple)


class _Fonts:
    """문서 하나에서 쓰는 글꼴. TrueType 바이트는 문서를 저장할 때까지 살아 있어야 한다."""

    def __init__(self, pdf) -> None:
        self._pdf = pdf
        self._fonts: dict = {}
        self._buffers: list = []

    def get(self, name: str):
        if name not in self._fonts:
            if name.lower().endswith((".ttf", ".otf")):
                data = Path(name).read_bytes()
                buffer = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
                self._buffers.append(buffer)
                self._fonts[name] = raw.FPDFText_LoadFont(
                    self._pdf.raw, buffer, len(data), raw.FPDF_FONT_TRUETYPE, 1)
            else:
                self._fonts[name] = raw.FPDFText_LoadStandardFont(self._pdf.raw, name.encode("ascii"))
        return self._fonts[name]


def _add_text(pdf, page, height: float, item: Text, fonts: _Fonts) -> None:
    obj = raw.FPDFPageObj_CreateTextObj(pdf.raw, fonts.get(item.font), ctypes.c_float(item.size))
    data = (item.text + "\x00").encode("utf-16-le")
    raw.FPDFText_SetText(obj, ctypes.cast(ctypes.c_char_p(data), raw.FPDF_WIDESTRING))
    raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, item.x, height - item.y)
    raw.FPDFPage_InsertObject(page.raw, obj)


def _add_rect(page, height: float, item: Rect) -> None:
    obj = raw.FPDFPageObj_CreateNewRect(
        ctypes.c_float(item.x0), ctypes.c_float(height - item.bottom),
        ctypes.c_float(item.x1 - item.x0), ctypes.c_float(item.bottom - item.top))
    if item.fill is not None:
        raw.FPDFPageObj_SetFillColor(obj, *item.fill, 255)
    if item.stroke:
        raw.FPDFPageObj_SetStrokeColor(obj, 0, 0, 0, 255)
        raw.FPDFPageObj_SetStrokeWidth(obj, ctypes.c_float(item.stroke))
    fill_mode = raw.FPDF_FILLMODE_ALTERNATE if item.fill is not None else raw.FPDF_FILLMODE_NONE
    raw.FPDFPath_SetDrawMode(obj, fill_mode, 1 if item.stroke else 0)
    raw.FPDFPage_InsertObject(page.raw, obj)


def _add_line(page, height: float, item: Line) -> None:
    obj = raw.FPDFPageObj_CreateNewPath(ctypes.c_float(item.x0), ctypes.c_float(height - item.y0))
    raw.FPDFPath_LineTo(obj, ctypes.c_float(item.x1), ctypes.c_float(height - item.y1))
    raw.FPDFPageObj_SetStrokeColor(obj, 0, 0, 0, 255)
    raw.FPDFPageObj_SetStrokeWidth(obj, ctypes.c_float(item.width))
    raw.FPDFPath_SetDrawMode(obj, raw.FPDF_FILLMODE_NONE, 1)
    raw.FPDFPage_InsertObject(page.raw, obj)


def _add_picture(pdf, page, height: float, item: Picture) -> None:
    from PIL import Image

    image = pdfium.PdfImage.new(pdf)
    image.set_bitmap(pdfium.PdfBitmap.from_pil(Image.new("RGB", (8, 8), item.color)))
    width, tall = item.x1 - item.x0, item.bottom - item.top
    image.set_matrix(pdfium.PdfMatrix().scale(width, tall).translate(item.x0, height - item.bottom))
    page.insert_obj(image)


def _set_title(path: Path, title: str) -> None:
    """문서 정보의 제목을 증분 갱신으로 덧붙인다(PDFium 에는 문서 정보를 쓰는 API 가 없다)."""
    data = path.read_bytes()
    previous = int(re.findall(rb"startxref\s+(\d+)", data)[-1])
    root = re.findall(rb"/Root\s+(\d+\s+\d+)\s+R", data)[-1].decode()
    number = int(re.findall(rb"/Size\s+(\d+)", data)[-1])
    encoded = (b"\xfe\xff" + title.encode("utf-16-be")).hex().upper()
    body = data if data.endswith(b"\n") else data + b"\n"
    obj = f"{number} 0 obj\n<< /Title <{encoded}> >>\nendobj\n".encode()
    xref_at = len(body) + len(obj)
    tail = (
        f"xref\n{number} 1\n{len(body):010d} 00000 n \ntrailer\n"
        f"<< /Size {number + 1} /Root {root} R /Info {number} 0 R /Prev {previous} >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    path.write_bytes(body + obj + tail)


def build_pdf(path: Path, pages: list[Page], title: str | None = None) -> Path:
    """pages 를 그린 PDF 를 path 에 저장하고 path 를 돌려준다."""
    pdf = pdfium.PdfDocument.new()
    fonts = _Fonts(pdf)
    try:
        for spec in pages:
            page = pdf.new_page(spec.width, spec.height)
            for item in spec.items:
                if isinstance(item, Text):
                    _add_text(pdf, page, spec.height, item, fonts)
                elif isinstance(item, Rect):
                    _add_rect(page, spec.height, item)
                elif isinstance(item, Line):
                    _add_line(page, spec.height, item)
                elif isinstance(item, Picture):
                    _add_picture(pdf, page, spec.height, item)
            page.gen_content()
            page.close()
        pdf.save(str(path))
    finally:
        pdf.close()
    if title:
        _set_title(path, title)
    return path


def text_pdf(path: Path, lines: list[tuple[float, float, str]], size: float = 11.0,
             width: float = 300.0, height: float = 200.0) -> Path:
    """한 쪽에 (x, 기준선 y, 글) 줄들을 그린 PDF."""
    return build_pdf(path, [Page(width, height, tuple(Text(x, y, t, size) for x, y, t in lines))])
