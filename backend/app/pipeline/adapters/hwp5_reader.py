"""구형 HWP(HWP 5.0 바이너리) 읽기(2026-12-02, pyhwp 대체).

예전에는 pyhwp(AGPL-3.0, 2020년 이후 릴리스 없음)가 만든 XML 모델을 읽었다. 납품하면 소스 공개 의무가 생길 수 있어,
한글과컴퓨터가 공개한 "한글 문서 파일 형식 5.0" 문서대로 직접 읽는다. 결과는 추출과 미리보기 코드가 읽던 XML 모델의
필요한 부분과 같은 모양의 xml.etree 트리다. 요소와 속성 이름은 그 코드가 읽는 이름을 그대로 쓴다.

    HwpDoc
      DocInfo / IdMappings(글꼴 무리별 개수) / FaceName, CharShape(FontFace), ParaShape, Style, Bullet, BinData
      BodyText / SectionDef(바탕쪽 ListHeader) / ColumnSet / Paragraph / LineSeg / Text, ControlChar, 컨트롤

컨트롤은 본문 글 속 자리에 둔다. 표(TableControl: TableCaption, TableBody/TableRow/TableCell), 그리기 개체
(GShapeObjectControl: 그림의 PictureInfo), 머리말·꼬리말(Header/Footer), 각주·미주(FootNote/EndNote), 자동 번호
(AutoNumbering)를 만든다. 그리기 개체 안의 글상자 글은 예전처럼 읽지 않는다(그림 참조만 둔다).

파일은 OLE 복합 문서다. FileHeader의 압축 비트가 켜져 있으면 DocInfo와 BodyText/SectionN 스트림이 raw deflate로
압축되어 있다. 스트림은 레코드(태그 10비트, 깊이 10비트, 크기 12비트)의 나열이고, 깊이로 부모와 자식을 잇는다.
배포용 문서(본문이 ViewText에 암호화)와 암호 문서는 읽지 않는다.
"""
from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

# 레코드 태그(HWPTAG_BEGIN = 0x10)
TAG_ID_MAPPINGS = 0x11
TAG_BIN_DATA = 0x12
TAG_FACE_NAME = 0x13
TAG_CHAR_SHAPE = 0x15
TAG_BULLET = 0x18
TAG_PARA_SHAPE = 0x19
TAG_STYLE = 0x1A
TAG_PARA_HEADER = 0x42
TAG_PARA_TEXT = 0x43
TAG_PARA_CHAR_SHAPE = 0x44
TAG_CTRL_HEADER = 0x47
TAG_LIST_HEADER = 0x48
TAG_TABLE = 0x4D
TAG_SHAPE_COMPONENT = 0x4C
TAG_SHAPE_COMPONENT_PICTURE = 0x55

_SIGNATURE = b"HWP Document File"
_FLAG_COMPRESSED = 0x1
_FLAG_PASSWORD = 0x2
_FLAG_DISTRIBUTION = 0x4

# 문단 글 속 제어 문자. 확장 컨트롤과 인라인 컨트롤은 8글자(16바이트)를 차지하고, 문자 컨트롤은 1글자다
_EXTENDED_CONTROLS = frozenset({1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23})
_INLINE_CONTROLS = frozenset({4, 5, 6, 7, 8, 9, 19, 20})
_CONTROL_SPAN = 8
_CHAR_NAMES = {10: "LINE_BREAK", 13: "PARAGRAPH_BREAK", 24: "HYPHEN", 30: "NONBREAK_SPACE", 31: "FIXWIDTH_SPACE"}
_INLINE_NAMES = {8: "TITLE_MARK", 9: "TAB"}

# IdMappings 의 개수 배열 순서(앞 여덟 개만 쓴다)
_ID_MAPPING_NAMES = ("bindata", "ko-fonts", "en-fonts", "cn-fonts", "jp-fonts", "other-fonts", "symbol-fonts", "user-fonts")
_FONT_FACE_GROUPS = ("ko", "en", "cn", "jp", "other", "symbol", "user")
_HEAD_SHAPES = ("none", "outline", "number", "bullet")
_AUTO_NUMBER_KINDS = ("page", "footnote", "endnote", "picture", "table", "equation")
_BIN_DATA_EMBEDDING = 1


class Hwp5ReadError(ValueError):
    """HWP 5.0 문서로 읽을 수 없다(형식이 다르거나, 암호·배포용 문서이거나, 레코드가 깨졌다)."""


@dataclass(eq=False)
class _Node:
    tag: int
    level: int
    data: bytes
    children: list[_Node] = field(default_factory=list)


def _u16(data: bytes, offset: int, default: int = 0) -> int:
    return struct.unpack_from("<H", data, offset)[0] if len(data) >= offset + 2 else default


def _u32(data: bytes, offset: int, default: int = 0) -> int:
    return struct.unpack_from("<I", data, offset)[0] if len(data) >= offset + 4 else default


def _i32(data: bytes, offset: int, default: int = 0) -> int:
    return struct.unpack_from("<i", data, offset)[0] if len(data) >= offset + 4 else default


def _wstr(data: bytes, offset: int) -> tuple[str, int]:
    """WORD 길이 + UTF-16 글자들. (글, 다음 위치)."""
    length = _u16(data, offset)
    start = offset + 2
    end = start + 2 * length
    return data[start:end].decode("utf-16-le", errors="replace"), end


def _records(data: bytes) -> list[_Node]:
    """레코드를 깊이에 따라 나무로 묶는다. 최상위 레코드 목록을 돌려준다."""
    roots: list[_Node] = []
    stack: list[_Node] = []
    pos = 0
    while pos + 4 <= len(data):
        header = _u32(data, pos)
        pos += 4
        tag, level, size = header & 0x3FF, (header >> 10) & 0x3FF, (header >> 20) & 0xFFF
        if size == 0xFFF:
            size = _u32(data, pos)
            pos += 4
        if pos + size > len(data):
            raise Hwp5ReadError("레코드 크기가 스트림 끝을 넘는다")
        node = _Node(tag, level, data[pos:pos + size])
        pos += size
        while stack and stack[-1].level >= level:
            stack.pop()
        (stack[-1].children if stack else roots).append(node)
        stack.append(node)
    return roots


# ---------------------------------------------------------------- DocInfo

def _flatten(nodes: list[_Node]):
    for node in nodes:
        yield node
        yield from _flatten(node.children)


def _doc_info(nodes: list[_Node]) -> ET.Element:
    """DocInfo. 글꼴, 글자 모양 같은 항목은 ID_MAPPINGS 레코드의 자식으로 나온다."""
    doc_info = ET.Element("DocInfo")
    mappings = ET.SubElement(doc_info, "IdMappings")
    for node in _flatten(nodes):
        if node.tag == TAG_ID_MAPPINGS:
            for index, name in enumerate(_ID_MAPPING_NAMES):
                mappings.set(name, str(_i32(node.data, 4 * index)))
        elif node.tag == TAG_BIN_DATA:
            mappings.append(_bin_data(node.data))
        elif node.tag == TAG_FACE_NAME:
            mappings.append(ET.Element("FaceName", {"name": _wstr(node.data, 1)[0]}))
        elif node.tag == TAG_CHAR_SHAPE:
            mappings.append(_char_shape(node.data))
        elif node.tag == TAG_PARA_SHAPE:
            attr = _u32(node.data, 0)
            mappings.append(ET.Element("ParaShape", {
                "head-shape": _HEAD_SHAPES[(attr >> 23) & 0x3],
                "numbering-bullet-id": str(_u16(node.data, 30)),
            }))
        elif node.tag == TAG_STYLE:
            local_name, offset = _wstr(node.data, 0)
            name, _ = _wstr(node.data, offset)
            mappings.append(ET.Element("Style", {"local-name": local_name, "name": name}))
        elif node.tag == TAG_BULLET:
            mappings.append(ET.Element("Bullet", {"char": node.data[12:14].decode("utf-16-le", errors="replace")}))
    return doc_info


def _bin_data(data: bytes) -> ET.Element:
    """그림 등 BinData 항목. 문서 안에 들어 있으면 스트림 이름(BIN0001)과 확장자를 남긴다."""
    elem = ET.Element("BinData")
    if _u16(data, 0) & 0xF == _BIN_DATA_EMBEDDING:
        ext, _ = _wstr(data, 4)
        ET.SubElement(elem, "BinDataEmbedding", {"storage-id": f"BIN{_u16(data, 2):04X}", "ext": ext})
    return elem


def _char_shape(data: bytes) -> ET.Element:
    """글자 모양. 언어 무리별 글꼴 번호 7개 뒤에 장평·자간·상대크기·위치(각 7바이트)가 오고, 기준 크기와 속성이 잇따른다."""
    attr = _u32(data, 46)
    elem = ET.Element("CharShape", {
        "basesize": str(_i32(data, 42)),
        "italic": "1" if attr & 0x1 else "0",
        "bold": "1" if attr & 0x2 else "0",
    })
    ET.SubElement(elem, "FontFace", {group: str(_u16(data, 2 * index)) for index, group in enumerate(_FONT_FACE_GROUPS)})
    return elem


# ---------------------------------------------------------------- BodyText

def _ctrl_id(node: _Node) -> str:
    return node.data[:4][::-1].decode("latin-1")


def _lists(children: list[_Node]) -> list[tuple[_Node, list[_Node]]]:
    """컨트롤 자식 레코드에서 (문단 목록 머리, 그 뒤에 잇따르는 문단들)을 차례로 뽑는다."""
    out: list[tuple[_Node, list[_Node]]] = []
    for node in children:
        if node.tag == TAG_LIST_HEADER:
            out.append((node, []))
        elif node.tag == TAG_PARA_HEADER and out:
            out[-1][1].append(node)
    return out


def _paragraph_list(parent: ET.Element, tag: str, paragraphs: list[_Node]) -> ET.Element:
    elem = ET.SubElement(parent, tag)
    for paragraph in paragraphs:
        elem.append(_paragraph(paragraph))
    return elem


def _table(node: _Node) -> ET.Element:
    """표. 표 레코드(TAG_TABLE) 앞의 문단 목록은 캡션, 뒤의 문단 목록은 칸이다. 칸 머리에 열, 행, 합친 수가 있다."""
    control = ET.Element("TableControl")
    table_index = next((i for i, child in enumerate(node.children) if child.tag == TAG_TABLE), None)
    cells: list[ET.Element] = []
    # 레코드 내용이 같은 칸 머리가 있어도 자리를 헷갈리지 않게, 표 레코드 앞뒤로 나눠 묶는다
    split = len(node.children) if table_index is None else table_index
    for _list_header, paragraphs in _lists(node.children[:split]):
        _paragraph_list(control, "TableCaption", paragraphs)
    for list_header, paragraphs in _lists(node.children[split:]):
        data = list_header.data
        cell = ET.Element("TableCell", {
            "col": str(_u16(data, 8)), "row": str(_u16(data, 10)),
            "colspan": str(_u16(data, 12)), "rowspan": str(_u16(data, 14)),
        })
        for paragraph in paragraphs:
            cell.append(_paragraph(paragraph))
        cells.append(cell)
    body = ET.SubElement(control, "TableBody")
    if table_index is None:
        return control
    table = node.children[table_index].data
    row_counts = [_u16(table, 18 + 2 * index) for index in range(_u16(table, 4))]
    position = 0
    for count in row_counts:
        row = ET.SubElement(body, "TableRow")
        row.extend(cells[position:position + count])
        position += count
    if position < len(cells):  # 행별 칸 수가 맞지 않으면 남은 칸을 마지막 행에 둔다(격자는 칸의 행 번호로 만든다)
        row = body[-1] if len(body) else ET.SubElement(body, "TableRow")
        row.extend(cells[position:])
    return control


def _shape_children(node: _Node, parent: ET.Element, list_tag: str) -> None:
    """그리기 개체 레코드를 문서 순서대로 옮긴다. 문단 목록은 개체 바로 아래면 캡션, 도형 아래면 글상자다.
    그림은 PictureInfo(bindata-id)로, 묶음 개체의 하위 도형은 다시 들어가 읽는다."""
    current_list: ET.Element | None = None
    for child in node.children:
        if child.tag == TAG_LIST_HEADER:
            current_list = ET.SubElement(parent, list_tag)
        elif child.tag == TAG_PARA_HEADER and current_list is not None:
            current_list.append(_paragraph(child))
        elif child.tag == TAG_SHAPE_COMPONENT_PICTURE:
            ET.SubElement(parent, "PictureInfo", {"bindata-id": str(_u16(child.data, 71))})
        elif child.tag == TAG_SHAPE_COMPONENT:
            _shape_children(child, parent, "TextboxParagraphList")


def _shape_object(node: _Node) -> ET.Element:
    """그리기 개체. 캡션과 글상자 문단, 그림 참조를 남긴다(추출과 미리보기는 개체 안 글을 읽지 않는다)."""
    control = ET.Element("GShapeObjectControl")
    _shape_children(node, control, "GShapeObjectCaption")
    return control


def _control(node: _Node | None) -> ET.Element | None:
    """문단 글 속 확장 컨트롤 자리에 둘 요소. 글이 없는 컨트롤(구역·단 정의, 필드 시작 등)은 None."""
    if node is None:
        return None
    chid = _ctrl_id(node)
    if chid == "tbl ":
        return _table(node)
    if chid == "gso ":
        return _shape_object(node)
    if chid in ("head", "foot"):
        elem = ET.Element("Header" if chid == "head" else "Footer")
        list_tag = "HeaderParagraphList" if chid == "head" else "FooterParagraphList"
        for _list_header, paragraphs in _lists(node.children):
            _paragraph_list(elem, list_tag, paragraphs)
        return elem
    if chid in ("fn  ", "en  "):
        elem = ET.Element("FootNote" if chid == "fn  " else "EndNote")
        for _list_header, paragraphs in _lists(node.children):
            _paragraph_list(elem, "ListHeader", paragraphs)
        return elem
    if chid == "atno":
        kind = _u32(node.data, 4) & 0xF
        return ET.Element("AutoNumbering", {
            "kind": _AUTO_NUMBER_KINDS[kind] if kind < len(_AUTO_NUMBER_KINDS) else "unknown",
            "number": str(_u16(node.data, 8)),
        })
    return None


@dataclass
class _Runs:
    """문단 글을 글자 모양이 바뀌는 자리마다 끊어 <Text>로 낸다."""
    parent: ET.Element
    shapes: list[tuple[int, int]]
    units: list[int] = field(default_factory=list)
    shape_id: int = 0

    def shape_at(self, position: int) -> int:
        current = self.shapes[0][1] if self.shapes else 0
        for start, shape_id in self.shapes:
            if start > position:
                break
            current = shape_id
        return current

    def add(self, unit: int, position: int) -> None:
        shape_id = self.shape_at(position)
        if self.units and shape_id != self.shape_id:
            self.flush()
        self.shape_id = shape_id
        self.units.append(unit)

    def flush(self) -> None:
        if self.units:
            text = ET.SubElement(self.parent, "Text", {"charshape-id": str(self.shape_id)})
            text.text = struct.pack(f"<{len(self.units)}H", *self.units).decode("utf-16-le", errors="replace")
        self.units = []


def _paragraph(node: _Node) -> ET.Element:
    header = node.data
    style_id = header[10] if len(header) > 10 else 0
    paragraph = ET.Element("Paragraph", {"parashape-id": str(_u16(header, 8)), "style-id": str(style_id)})
    line = ET.SubElement(paragraph, "LineSeg")
    text = next((c.data for c in node.children if c.tag == TAG_PARA_TEXT), b"")
    shape_data = next((c.data for c in node.children if c.tag == TAG_PARA_CHAR_SHAPE), b"")
    shapes = [struct.unpack_from("<II", shape_data, i) for i in range(0, len(shape_data) - 7, 8)]
    controls = iter([c for c in node.children if c.tag == TAG_CTRL_HEADER])
    units = struct.unpack(f"<{len(text) // 2}H", text[: len(text) // 2 * 2])
    runs = _Runs(line, shapes)
    position = 0
    while position < len(units):
        unit = units[position]
        if unit >= 32:
            runs.add(unit, position)
            position += 1
            continue
        runs.flush()
        if unit in _EXTENDED_CONTROLS:
            elem = _control(next(controls, None))
            if elem is not None:
                line.append(elem)
            position += _CONTROL_SPAN
        elif unit in _INLINE_CONTROLS:
            if unit in _INLINE_NAMES:
                ET.SubElement(line, "ControlChar", {"name": _INLINE_NAMES[unit]})
            position += _CONTROL_SPAN
        else:
            if unit in _CHAR_NAMES:
                ET.SubElement(line, "ControlChar", {"name": _CHAR_NAMES[unit]})
            position += 1
    runs.flush()
    return paragraph


def _section_master_pages(paragraph: _Node) -> list[list[_Node]]:
    """구역 정의(secd) 컨트롤에 딸린 바탕쪽 문단 목록들."""
    out = []
    for child in paragraph.children:
        if child.tag == TAG_CTRL_HEADER and _ctrl_id(child) == "secd":
            out.extend(paragraphs for _list_header, paragraphs in _lists(child.children))
    return out


def _body_text(sections: list[list[_Node]]) -> ET.Element:
    body = ET.Element("BodyText")
    for nodes in sections:
        columns = None
        for node in nodes:
            if node.tag != TAG_PARA_HEADER:
                continue
            master_pages = _section_master_pages(node)
            if columns is None or (master_pages and len(columns)):
                section = ET.SubElement(body, "SectionDef")
                for paragraphs in master_pages:
                    _paragraph_list(section, "ListHeader", paragraphs)
                columns = ET.SubElement(section, "ColumnSet")
            columns.append(_paragraph(node))
    return body


# ---------------------------------------------------------------- 파일

def _stream(ole, name: str, compressed: bool) -> bytes:
    data = ole.openstream(name).read()
    if not compressed:
        return data
    try:
        return zlib.decompress(data, -15)
    except zlib.error as exc:
        raise Hwp5ReadError(f"{name} 스트림 압축을 풀 수 없다: {exc}") from exc


def read_hwp5(file_path: str | Path) -> ET.Element:
    """HWP 5.0 파일을 읽어 HwpDoc 트리를 돌려준다. 읽을 수 없으면 Hwp5ReadError."""
    import olefile

    if not olefile.isOleFile(str(file_path)):
        raise Hwp5ReadError("OLE 복합 문서가 아니다")
    with olefile.OleFileIO(str(file_path)) as ole:
        if not ole.exists("FileHeader"):
            raise Hwp5ReadError("FileHeader 스트림이 없다")
        file_header = ole.openstream("FileHeader").read()
        if not file_header.startswith(_SIGNATURE):
            raise Hwp5ReadError("HWP 문서 서명이 없다")
        flags = _u32(file_header, 36)
        if flags & (_FLAG_PASSWORD | _FLAG_DISTRIBUTION):
            raise Hwp5ReadError("암호가 걸렸거나 배포용으로 저장된 문서는 읽을 수 없다")
        compressed = bool(flags & _FLAG_COMPRESSED)
        section_names = sorted(
            (e for e in ole.listdir() if len(e) == 2 and e[0] == "BodyText" and e[1].startswith("Section")),
            key=lambda e: int(e[1][len("Section"):] or 0),
        )
        doc_info = _records(_stream(ole, "DocInfo", compressed))
        sections = [_records(_stream(ole, "/".join(e), compressed)) for e in section_names]
    root = ET.Element("HwpDoc")
    root.append(_doc_info(doc_info))
    root.append(_body_text(sections))
    return root
