"""PDF 글자층을 pypdfium2 로 읽어 pdfplumber 글자 모양으로 돌려준다(2026-11-30, PyMuPDF 교체).

PyMuPDF(AGPL)를 걷어 내면서 띄어쓰기 복원(native_spacing)이 쓰던 글자층을 PDFium(BSD/Apache)으로 옮겼다.
돌려주는 글자는 예전 MuPDF rawdict 변환과 같은 모양이다: x0, x1, top, bottom, doctop, text, upright, size, font
(위쪽 원점, pt). 글 조립은 그대로 pdfplumber extract_text 가 맡는다.

PDF 35건 2,851쪽을 MuPDF 결과와 전수 대조해 맞춘 점(2026-11-30). Docling 요소 23,020개 가운데 22,998개의
최종 글이 같았고, 다른 22개 중 15개는 이쪽이 띄어쓰기가 더 맞았다.
- x1: PDFium 느슨한 글자 상자는 글꼴 파일의 글리프 폭을 써서 문장부호가 전각으로 넓어진다(청원경찰복무규정의
  "," 폭 11.6pt, 실제 진행 폭 2.7pt). 그러면 뒤 글자와의 간격이 사라져 띄어쓰기가 빠진다. PDF /W 폭으로 다시 잰다.
- 크기: FPDFText_GetFontSize 는 Tf 값이라 글자 행렬 배율을 곱한다(한글 내보낸 PDF 는 Tf 167 × 0.12).
- 돌리거나 기울인 글자는 글자 사각형(진행 폭 × 글꼴 위아래)의 바깥 상자를 쓴다(선로전환기 표지, 세로 탭).
- 줄 끝 하이픈은 0x02 로 오므로 "-"로, 서로게이트 쌍(수학 글자 𝑋)은 한 글자로 합친다.
- 쪽 밖 글자와 클리핑 밖 글자(화면에 안 보이는 글자, D01 계통도 범례)는 버린다. 양식 안 글자는 바깥 양식들의
  클리핑도 겹쳐 본다(화면 목업 틀 밖으로 잘린 목록, UIUX 가이드라인 660쪽).
- 생성 공백: PDFium 은 원본의 실제 공백 일부를 폭 0 의 생성 공백으로 바꾸고, 글꼴이 바뀌는 자리에는 없던 공백을
  만든다. 간격이 3pt 미만이고 앞 글자 글꼴 공백 폭의 0.5~1.25배인 생성 공백만 공백 글자로 넣는다(전수 측정:
  이 구간에 실제 공백 1,460개 / 지어낸 공백 345개, 0.5 미만에 실제 35개 / 지어낸 569개).
- 겹쳐 그린 글자: PDFium 은 같은 자리에 다시 그린 텍스트 객체를 텍스트 페이지에서 지운다. 지워진 객체(글이 빈
  객체)가 남은 객체와 같은 자리면 그 글자 수를 겹친 글자로 센다(두 겹 글자층 판정, 휴직규정).
- 합자: PDFium 은 ff·fi 합자를 같은 원점의 글자 여럿으로 푼다. 같은 자리 글자 지우기에 걸려 "off" 가 "of" 가 되지
  않게, 같은 텍스트 객체에서 이어 나온 뒷글자는 앞 글자 바로 뒤로 옮긴다.
"""
from __future__ import annotations

import ctypes
import math
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple

import pypdfium2.raw as raw

from app.pipeline.adapters.symbol_fonts import is_symbol_code

try:  # Docling 도 같은 프로세스에서 PDFium 을 쓴다. PDFium 은 스레드에 안전하지 않아 같은 잠금을 나눠 쓴다
    from docling.utils.locks import pypdfium2_lock as _PDFIUM_LOCK
except ImportError:  # pragma: no cover - Docling 이 없는 환경
    _PDFIUM_LOCK = threading.Lock()

Box = tuple[float, float, float, float]

# 기준선에서 글자 윗변까지를 글꼴 크기의 이 비율로 잡는다(pdfplumber 의 글자 높이와 맞춘 어림값, MuPDF 변환 때와 같은 값)
ASCENT_RATIO = 0.8
# 겹쳐 그린 글자를 같은 자리로 보는 좌표 단위(pt)
_DUP_STEP = 0.5
# 생성 공백을 넣는 조건(모듈 설명 참고)
SMALL_GAP = 3.0
SPACE_RATIO_MIN = 0.5
SPACE_RATIO_MAX = 1.25
_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
_HYPHEN_MARK = 0x02
_LINE_BREAKS = (0x0D, 0x0A)


@contextmanager
def pdfium_lock() -> Iterator[None]:
    """PDFium 호출을 감싸는 잠금. 재진입이 안 되므로 잠금 안에서 다시 부르지 않는다."""
    with _PDFIUM_LOCK:
        yield


def rounded(value: float) -> float:
    return round(value / _DUP_STEP) * _DUP_STEP


def page_size(page) -> tuple[float, float]:
    """자르기 상자 기준 쪽 너비와 높이(pt)."""
    left, bottom, right, top = page.get_cropbox()
    return right - left, top - bottom


def _font_key(font) -> int | None:
    return ctypes.cast(font, ctypes.c_void_p).value


def _base_font_name(font, cache: dict) -> str:
    """기본 글꼴 이름. 바이트를 latin-1 로 풀고 서브셋 접두어("ABCDEF+")를 뗀다(MuPDF 와 같은 표기)."""
    key = _font_key(font)
    if key not in cache:
        size = raw.FPDFFont_GetBaseFontName(font, None, 0)
        name = ""
        if size > 0:
            buf = ctypes.create_string_buffer(size)
            raw.FPDFFont_GetBaseFontName(font, buf, size)
            name = _SUBSET_PREFIX.sub("", buf.raw[:size].rstrip(b"\x00").decode("latin-1"))
        cache[key] = name
    return cache[key]


def _family_name(font, cache: dict) -> str | None:
    """내장 글꼴 파일 안의 실제 가족 이름("Wingdings"). 이름을 가린 글꼴("CIDFont+F4")을 알아보는 데 쓴다."""
    key = _font_key(font)
    if key not in cache:
        size = raw.FPDFFont_GetFamilyName(font, None, 0)
        name = None
        if size > 0:
            buf = ctypes.create_string_buffer(size)
            raw.FPDFFont_GetFamilyName(font, buf, size)
            name = buf.raw[:size].rstrip(b"\x00").decode("utf-8", "replace") or None
        cache[key] = name
    return cache[key]


def _object_text(obj, textpage) -> str:
    size = raw.FPDFTextObj_GetText(obj, textpage, None, 0)
    if size <= 2:
        return ""
    buf = (ctypes.c_ushort * (size // 2))()
    raw.FPDFTextObj_GetText(obj, textpage, buf, size)
    return bytes(buf).decode("utf-16-le", "replace").rstrip("\x00")


Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
# 양식 객체 안으로 내려가는 최대 깊이(자기 자신을 부르는 양식에서 멈추게)
MAX_FORM_DEPTH = 15


def object_matrix(handle) -> Matrix:
    m = raw.FS_MATRIX()
    if not raw.FPDFPageObj_GetMatrix(handle, ctypes.byref(m)):
        return IDENTITY
    return m.a, m.b, m.c, m.d, m.e, m.f


def compose(inner: Matrix, outer: Matrix) -> Matrix:
    a, b, c, d, e, f = inner
    A, B, C, D, E, F = outer
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)


def transform_box(box: Box, m: Matrix) -> Box:
    """(x0, y0, x1, y1) 상자를 행렬로 옮긴 바깥 상자."""
    if m == IDENTITY:
        return box
    xs, ys = [], []
    for x in (box[0], box[2]):
        for y in (box[1], box[3]):
            xs.append(x * m[0] + y * m[2] + m[4])
            ys.append(x * m[1] + y * m[3] + m[5])
    return min(xs), min(ys), max(xs), max(ys)


def _intersect(first: Box | None, second: Box | None) -> Box | None:
    if first is None or second is None:
        return first if second is None else second
    return max(first[0], second[0]), max(first[1], second[1]), min(first[2], second[2]), min(first[3], second[3])


def _own_clip(obj, outer: Matrix) -> Box | None:
    """객체 클리핑 경로들이 겹친 영역(PDF 좌표, 아래쪽 원점). 양식 안 객체의 클리핑은 양식 좌표라 outer 로 옮긴다."""
    clip = raw.FPDFPageObj_GetClipPath(obj)
    if not clip:
        return None
    box: Box | None = None
    x, y = ctypes.c_float(), ctypes.c_float()
    for path in range(raw.FPDFClipPath_CountPaths(clip)):
        xs, ys = [], []
        for index in range(raw.FPDFClipPath_CountPathSegments(clip, path)):
            segment = raw.FPDFClipPath_GetPathSegment(clip, path, index)
            if segment and raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
                xs.append(x.value)
                ys.append(y.value)
        if xs:
            box = _intersect(box, transform_box((min(xs), min(ys), max(xs), max(ys)), outer))
    return box


def _text_clips(page) -> dict[int, Box | None]:
    """텍스트 객체(주소)마다 화면에 그려지는 클리핑 영역(PDF 좌표). 양식 안 객체는 자기 클리핑에 양식들의 클리핑을
    겹친다. 화면 목업처럼 양식 바깥에서 잘라 낸 글이 텍스트 페이지에는 그대로 남기 때문이다(UIUX 가이드라인
    660~662쪽 목록 카드, 2026-11-30)."""
    clips: dict[int, Box | None] = {}

    def walk(handles, outer: Matrix, inherited: Box | None, depth: int) -> None:
        for handle in handles:
            kind = raw.FPDFPageObj_GetType(handle)
            clip = _intersect(inherited, _own_clip(handle, outer))
            if kind == raw.FPDF_PAGEOBJ_FORM and depth < MAX_FORM_DEPTH:
                children = [raw.FPDFFormObj_GetObject(handle, i) for i in range(raw.FPDFFormObj_CountObjects(handle))]
                walk(children, compose(object_matrix(handle), outer), clip, depth + 1)
            elif kind == raw.FPDF_PAGEOBJ_TEXT:
                clips[_font_key(handle)] = clip

    walk([raw.FPDFPage_GetObject(page.raw, i) for i in range(raw.FPDFPage_CountObjects(page.raw))], IDENTITY, None, 0)
    return clips


def _duplicate_chars(page, textpage) -> int:
    """텍스트 페이지에서 지워진(겹쳐 그린) 객체의 글자 수 추정. 같은 자리에 남은 객체의 글자 수로 센다."""
    kept: dict[tuple, int] = {}
    empty: list[tuple] = []
    left, bottom, right, top = (ctypes.c_float() for _ in range(4))
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
        raw.FPDFPageObj_GetBounds(obj.raw, ctypes.byref(left), ctypes.byref(bottom), ctypes.byref(right), ctypes.byref(top))
        box = (round(left.value, 1), round(bottom.value, 1), round(right.value, 1), round(top.value, 1))
        text = "".join(_object_text(obj.raw, textpage).split())
        if text:
            kept[box] = max(kept.get(box, 0), len(text))
        else:
            empty.append(box)
    return sum(kept.get(box, 0) for box in empty)


def _keep_generated_space(gap: float, space_width: float) -> bool:
    if gap >= SMALL_GAP:
        # 공백 글자가 없어도 extract_text 가 띄운다. 넣으면 다른 객체 글자가 그 사이에 그려진 자리에 끼어든다
        # (세원화성 표지 "[ 세원화성 ( 주)]": 괄호를 먼저, 한글을 나중에 그렸다)
        return False
    if space_width <= 0:
        return True
    return SPACE_RATIO_MIN <= gap / space_width < SPACE_RATIO_MAX


class _CharReader:
    """한 쪽의 텍스트 페이지를 차례로 읽어 글자 목록을 만든다. 호출하는 쪽이 pdfium_lock 을 잡는다."""

    def __init__(self, page, textpage) -> None:
        self.page = page
        self.tp = textpage.raw
        self.left, _, _, self.top_edge = page.get_cropbox()
        self.width, self.height = page_size(page)
        self.fonts: dict = {}
        self.families: dict = {}
        self.clips: dict | None = None  # 처음 클리핑을 볼 때 쪽 전체를 한 번 훑어 채운다
        self.rect, self.mtx = raw.FS_RECTF(), raw.FS_MATRIX()
        self.ox, self.oy = ctypes.c_double(), ctypes.c_double()
        self.width_buf = ctypes.c_float()

    def _glyph_width(self, font, code: int, nominal: float) -> float | None:
        if font and raw.FPDFFont_GetGlyphWidth(font, code, ctypes.c_float(nominal), ctypes.byref(self.width_buf)):
            return self.width_buf.value
        return None

    def _x_span(self, font, code: int, nominal: float, x0: float) -> tuple[float, float]:
        mtx = self.mtx
        width = self._glyph_width(font, code, nominal)
        if width is None:
            return x0, self.rect.right - self.left
        if abs(mtx.b) < 1e-6 and abs(mtx.c) < 1e-6 and mtx.a > 0:
            return x0, x0 + width * mtx.a
        ascent, descent = ctypes.c_float(), ctypes.c_float()
        raw.FPDFFont_GetAscent(font, ctypes.c_float(nominal), ctypes.byref(ascent))
        raw.FPDFFont_GetDescent(font, ctypes.c_float(nominal), ctypes.byref(descent))
        xs = [u * mtx.a + v * mtx.c for u in (0.0, width) for v in (descent.value, ascent.value)]
        return x0 + min(xs), x0 + max(xs)

    def code_at(self, index: int, count: int) -> tuple[int, int]:
        """(글자 코드, 읽은 글자 칸 수). 서로게이트 쌍을 합치고 줄 끝 하이픈 표시를 "-" 로 바꾼다."""
        code = raw.FPDFText_GetUnicode(self.tp, index)
        if 0xD800 <= code < 0xDC00 and index + 1 < count:
            low = raw.FPDFText_GetUnicode(self.tp, index + 1)
            if 0xDC00 <= low < 0xE000:
                return 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00), 2
        if code == _HYPHEN_MARK and raw.FPDFText_IsHyphen(self.tp, index) == 1:
            return 0x2D, 1
        return code, 1

    def _hidden(self, text_obj, x0: float, x1: float, top: float, size: float) -> bool:
        if x1 < 0 or x0 > self.width or top + size < 0 or top > self.height:
            return True
        if self.clips is None:
            self.clips = _text_clips(self.page)
        key = _font_key(text_obj)
        if key not in self.clips:  # 객체 순회에서 못 본 객체(없어야 한다)는 자기 클리핑만 본다
            self.clips[key] = _own_clip(text_obj, IDENTITY)
        clip = self.clips[key]
        if clip is None:
            return False
        # 가로는 글자가 클리핑에 걸치면 남기고, 세로는 글자 가운데가 클리핑 밖이면 버린다. 옆으로 잘린 글자는 알아볼
        # 수 있지만(HTML 미리보기 오른쪽 끝을 넘은 줄의 "처음"), 틀 경계에 윗부분 몇 픽셀만 걸친 줄은 읽을 수 없다
        # (UIUX 661쪽 목록 아래 줄). 두 경우 모두 PyMuPDF 판정과 같다(2026-11-30 전수 대조).
        middle_y = top + size / 2
        left, top_edge = self.left, self.top_edge
        return x1 < clip[0] - left or x0 > clip[2] - left or not top_edge - clip[3] <= middle_y <= top_edge - clip[1]

    def char_at(self, index: int, code: int) -> dict | None:
        """index 글자의 글자 정보. 쪽 밖이나 클리핑 밖이면 None."""
        tp, mtx = self.tp, self.mtx
        raw.FPDFText_GetLooseCharBox(tp, index, ctypes.byref(self.rect))
        raw.FPDFText_GetCharOrigin(tp, index, ctypes.byref(self.ox), ctypes.byref(self.oy))
        raw.FPDFText_GetMatrix(tp, index, ctypes.byref(mtx))
        nominal = raw.FPDFText_GetFontSize(tp, index)
        text_obj = raw.FPDFText_GetTextObject(tp, index)
        font = raw.FPDFTextObj_GetFont(text_obj) if text_obj else None
        x0, x1 = self._x_span(font, code, nominal, self.ox.value - self.left)
        size = nominal * math.sqrt(abs(mtx.a * mtx.d - mtx.b * mtx.c))
        origin_y = self.top_edge - self.oy.value
        top = origin_y - size * ASCENT_RATIO
        if text_obj and self._hidden(text_obj, x0, x1, top, size):
            return None
        angle = raw.FPDFText_GetCharAngle(tp, index)
        space_width = self._glyph_width(font, 0x20, nominal)
        ch = chr(code)
        char = {
            "x0": x0, "x1": x1, "top": top, "bottom": top + size, "doctop": top, "text": ch,
            "upright": abs(angle) < 1e-3 or abs(angle - 2 * math.pi) < 1e-3, "size": size,
            "font": _base_font_name(font, self.fonts) if font else "", "origin_y": origin_y,
            "space_width": space_width * math.hypot(mtx.a, mtx.b) if space_width else 0.0,
        }
        if font and is_symbol_code(ch):
            char["family"] = _family_name(font, self.families)
        return char


def _space_after(prev: dict, nxt: dict) -> dict | None:
    """prev 와 nxt 사이 생성 공백을 공백 글자로 넣을지 정해 공백 글자를 돌려준다."""
    if abs(prev["top"] - nxt["top"]) >= 1 or nxt["x0"] < prev["x1"] - 0.01:
        return None
    gap = nxt["x0"] - prev["x1"]
    if not _keep_generated_space(gap, prev["space_width"]):
        return None
    width = prev["space_width"] or prev["size"] * 0.25
    return {**prev, "x0": prev["x1"], "x1": min(nxt["x0"], prev["x1"] + width), "text": " "}


class _Previous(NamedTuple):
    """바로 앞에 읽은 글자. origin_x0 은 합자 첫 글자의 원래 x0(뒷글자를 옮기기 전)."""
    index: int
    text_obj: int
    char: dict
    origin_x0: float


def _is_ligature_part(previous: _Previous, index: int, text_obj: int, char: dict) -> bool:
    """합자 글리프 하나(ff, fi, ffi)를 PDFium 은 같은 원점에 놓인 글자 여럿으로 푼다. 바로 앞 글자와 같은 텍스트
    객체에서 이어 나왔고 원점이 같은 글자면 그 뒷글자다. 겹쳐 그린 글자층은 다른 텍스트 객체라 여기에 들지 않는다
    ("off" 가 "of" 로 읽히던 문제, 산업단지 완료보고 미리보기 11쪽, 2026-11-30)."""
    prev = previous.char
    return (
        previous.index == index - 1 and previous.text_obj == text_obj
        and rounded(previous.origin_x0) == rounded(char["x0"]) and rounded(prev["origin_y"]) == rounded(char["origin_y"])
        and prev["text"].isalpha() and char["text"].isalpha()
    )


def _after(prev: dict, char: dict) -> dict:
    """char 를 prev 바로 뒤로 옮긴 새 글자(폭은 그대로)."""
    width = char["x1"] - char["x0"]
    return {**char, "x0": prev["x1"], "x1": prev["x1"] + width}


def page_chars(page, counts: dict | None = None) -> list[dict]:
    """쪽의 글자 목록. counts 를 주면 읽은 글자 수("chars")와 겹쳐 그린 글자 수("duplicates")를 적는다.
    호출하는 쪽이 pdfium_lock 을 잡는다."""
    textpage = page.get_textpage()
    try:
        reader = _CharReader(page, textpage)
        count = textpage.count_chars()
        out: list[dict] = []
        seen: set[tuple] = set()
        pending: dict | None = None
        previous: _Previous | None = None
        index = 0
        while index < count:
            code = raw.FPDFText_GetUnicode(reader.tp, index)
            if code == 0 or code in _LINE_BREAKS:
                pending, index = None, index + 1
                continue
            if raw.FPDFText_IsGenerated(reader.tp, index) == 1:
                if code == 0x20 and out:
                    pending = out[-1]
                index += 1
                continue
            code, step = reader.code_at(index, count)
            char = reader.char_at(index, code)
            text_obj = ctypes.cast(raw.FPDFText_GetTextObject(reader.tp, index), ctypes.c_void_p).value or 0
            origin_x0 = char["x0"] if char is not None else 0.0
            if char is not None and previous is not None and _is_ligature_part(previous, index, text_obj, char):
                origin_x0, char = previous.origin_x0, _after(previous.char, char)
            previous = _Previous(index, text_obj, char, origin_x0) if char is not None else None
            index += step
            if char is None:
                pending = None
                continue
            key = (char["text"], rounded(char["x0"]), rounded(char["origin_y"]))
            if key in seen:
                if counts is not None:
                    counts["duplicates"] = counts.get("duplicates", 0) + 1
                continue
            seen.add(key)
            space = _space_after(pending, char) if pending is not None else None
            pending = None
            for item in (space, char):
                if item is not None:
                    out.append(item)
                    if counts is not None:
                        counts["chars"] = counts.get("chars", 0) + 1
        if counts is not None:
            counts["duplicates"] = counts.get("duplicates", 0) + _duplicate_chars(page, reader.tp)
        return out
    finally:
        textpage.close()


def symbol_spans(chars: list[dict]) -> tuple[list[tuple[str, str]], dict[str, str | None]]:
    """기호 글꼴 코드 글자들의 (글꼴 이름, 글) 묶음과 글꼴 이름 → 내장 글꼴 실제 가족 이름."""
    symbol = [c for c in chars if is_symbol_code(c["text"])]
    return [(c["font"], c["text"]) for c in symbol], {c["font"]: c.get("family") for c in symbol}
