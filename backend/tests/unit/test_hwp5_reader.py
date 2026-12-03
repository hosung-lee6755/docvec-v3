"""구형 HWP 5.0 읽기(hwp5_reader.py, 2026-12-02 pyhwp 대체).

레코드를 바이트로 직접 만들어 넣고, 추출과 미리보기가 읽는 XML 모델 모양이 나오는지 본다. 실제 문서 28건에서는
pyhwp 로 만든 결과와 추출·미리보기가 같음을 따로 대조했다(설계 문서 8장)."""
import struct
import zlib
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from app.pipeline.adapters import hwp5_reader as r


def rec(tag: int, level: int, payload: bytes = b"") -> bytes:
    size = len(payload)
    if size >= 0xFFF:
        return struct.pack("<II", tag | (level << 10) | (0xFFF << 20), size) + payload
    return struct.pack("<I", tag | (level << 10) | (size << 20)) + payload


def wchars(text: str) -> bytes:
    return text.encode("utf-16-le")


def ctrl_char(code: int, chid: str = "") -> bytes:
    """확장·인라인 컨트롤은 8글자(코드, 컨트롤 id 4바이트, 나머지, 코드)를 차지한다."""
    return struct.pack("<H", code) + chid[::-1].encode("latin-1").ljust(12, b"\0") + struct.pack("<H", code)


def para_header(parashape: int = 0, style: int = 0) -> bytes:
    return struct.pack("<IIHBB", 0, 0, parashape, style, 0) + b"\0" * 10


def paragraph(level: int, text: bytes, *, shapes=((0, 0),), controls: bytes = b"", parashape: int = 0, style: int = 0) -> bytes:
    shape_bytes = b"".join(struct.pack("<II", pos, sid) for pos, sid in shapes)
    return (
        rec(r.TAG_PARA_HEADER, level, para_header(parashape, style))
        + rec(r.TAG_PARA_TEXT, level + 1, text + wchars("\r"))
        + rec(r.TAG_PARA_CHAR_SHAPE, level + 1, shape_bytes)
        + controls
    )


def ctrl_header(level: int, chid: str, rest: bytes = b"") -> bytes:
    return rec(r.TAG_CTRL_HEADER, level, chid[::-1].encode("latin-1") + rest)


def list_header(level: int, extra: bytes = b"") -> bytes:
    return rec(r.TAG_LIST_HEADER, level, struct.pack("<hIH", 1, 0, 0) + extra)


def cell(level: int, row: int, col: int, text: str, rowspan: int = 1, colspan: int = 1) -> bytes:
    return list_header(level, struct.pack("<HHHH", col, row, colspan, rowspan)) + paragraph(level, wchars(text))


def table_record(level: int, row_counts: list[int]) -> bytes:
    payload = struct.pack("<IHH", 0, len(row_counts), max(row_counts)) + b"\0" * 10
    payload += b"".join(struct.pack("<H", n) for n in row_counts) + b"\0\0"
    return rec(r.TAG_TABLE, level, payload)


def body(stream: bytes):
    return r._body_text([r._records(stream)])


def texts(elem) -> list[str]:
    return [t.text for t in elem.iter("Text")]


def test_records_follow_levels_and_long_sizes():
    long_payload = b"x" * 5000
    roots = r._records(rec(0x42, 0, b"a") + rec(0x43, 1, long_payload) + rec(0x42, 0, b"b"))

    assert [(n.tag, n.data[:1]) for n in roots] == [(0x42, b"a"), (0x42, b"b")]
    assert roots[0].children[0].data == long_payload


def test_records_reject_a_size_past_the_stream_end():
    with pytest.raises(r.Hwp5ReadError):
        r._records(struct.pack("<I", 0x42 | (10 << 20)) + b"short")


def test_paragraph_splits_text_by_char_shape_and_names_control_chars():
    text = wchars("제목") + ctrl_char(9) + wchars("본문") + wchars("\n") + wchars("끝")
    tree = body(paragraph(0, text, shapes=((0, 3), (10, 7)), parashape=5, style=2))

    para = tree.find("SectionDef/ColumnSet/Paragraph")
    assert (para.get("parashape-id"), para.get("style-id")) == ("5", "2")
    items = [(e.tag, e.get("charshape-id") or e.get("name"), e.text) for e in para.find("LineSeg")]
    assert items == [
        ("Text", "3", "제목"), ("ControlChar", "TAB", None), ("Text", "7", "본문"),
        ("ControlChar", "LINE_BREAK", None), ("Text", "7", "끝"), ("ControlChar", "PARAGRAPH_BREAK", None),
    ]


def test_table_has_caption_rows_and_cell_addresses():
    controls = (
        ctrl_header(1, "tbl ")
        + list_header(2) + paragraph(2, wchars("표 1. 물동량"))
        + table_record(2, [2, 1])
        + cell(2, 0, 0, "항만", rowspan=2) + cell(2, 0, 1, "2024") + cell(2, 1, 1, "2025")
    )
    tree = body(paragraph(0, wchars("앞") + ctrl_char(11, "tbl ") + wchars("뒤"), controls=controls))

    table = tree.find(".//TableControl")
    assert texts(table.find("TableCaption")) == ["표 1. 물동량"]
    rows = table.findall("TableBody/TableRow")
    assert [[(c.get("row"), c.get("col"), c.get("rowspan"), c.get("colspan")) for c in row] for row in rows] == [
        [("0", "0", "2", "1"), ("0", "1", "1", "1")], [("1", "1", "1", "1")],
    ]
    assert texts(rows[1]) == ["2025"]
    line = tree.find(".//Paragraph/LineSeg")
    assert [e.tag for e in line][:3] == ["Text", "TableControl", "Text"]  # 표는 글 속 자기 자리에 둔다


def test_header_footer_footnote_and_auto_number_sit_in_the_text():
    controls = (
        ctrl_header(1, "head") + list_header(2) + paragraph(2, wchars("머리말"))
        + ctrl_header(1, "fn  ") + list_header(2) + paragraph(2, wchars("각주"))
        + ctrl_header(1, "atno", struct.pack("<IH", 4, 3))
        + ctrl_header(1, "secd")
    )
    text = ctrl_char(16, "head") + ctrl_char(17, "fn  ") + ctrl_char(18, "atno") + ctrl_char(2, "secd") + wchars("본문")
    tree = body(paragraph(0, text, controls=controls))

    line = tree.find(".//ColumnSet/Paragraph/LineSeg")
    assert [e.tag for e in line] == ["Header", "FootNote", "AutoNumbering", "Text", "ControlChar"]
    assert texts(line.find("Header/HeaderParagraphList")) == ["머리말"]
    assert texts(line.find("FootNote/ListHeader")) == ["각주"]
    assert (line.find("AutoNumbering").get("kind"), line.find("AutoNumbering").get("number")) == ("table", "3")


def test_shape_object_keeps_caption_textbox_and_picture_references_in_order():
    picture = rec(r.TAG_SHAPE_COMPONENT_PICTURE, 3, b"\0" * 71 + struct.pack("<H", 2))
    inner_picture = rec(r.TAG_SHAPE_COMPONENT_PICTURE, 4, b"\0" * 71 + struct.pack("<H", 5))
    controls = (
        ctrl_header(1, "gso ")
        + list_header(2) + paragraph(2, wchars("그림 1"))
        + rec(r.TAG_SHAPE_COMPONENT, 2, b"\0" * 8) + picture
        + rec(r.TAG_SHAPE_COMPONENT, 3, b"\0" * 8) + inner_picture
        + list_header(3) + paragraph(3, wchars("글상자"))
    )
    tree = body(paragraph(0, ctrl_char(11, "gso "), controls=controls))

    shape = tree.find(".//GShapeObjectControl")
    assert texts(shape.find("GShapeObjectCaption")) == ["그림 1"]
    assert [p.get("bindata-id") for p in shape.iter("PictureInfo")] == ["2", "5"]
    assert texts(shape.find("TextboxParagraphList")) == ["글상자"]


def test_section_master_page_paragraphs_come_before_the_section_body():
    controls = ctrl_header(1, "secd") + list_header(2) + paragraph(2, wchars("바탕쪽"))
    stream = paragraph(0, ctrl_char(2, "secd") + wchars("첫 문단"), controls=controls) + paragraph(0, wchars("둘째"))
    tree = body(stream)

    section = tree.find("SectionDef")
    assert [child.tag for child in section] == ["ListHeader", "ColumnSet"]
    assert texts(section) == ["바탕쪽", "첫 문단", "둘째"]


def _face(name: str) -> bytes:
    return rec(r.TAG_FACE_NAME, 1, b"\0" + struct.pack("<H", len(name)) + wchars(name))


def test_doc_info_items_are_read_from_id_mapping_children():
    counts = struct.pack("<8i", 1, 2, 1, 0, 0, 0, 1, 0)
    char_shape = rec(r.TAG_CHAR_SHAPE, 1, struct.pack("<7H", 1, 0, 0, 0, 0, 0, 0) + b"\0" * 28
                     + struct.pack("<iI", 1500, 0x3))
    para_shape = rec(r.TAG_PARA_SHAPE, 1, struct.pack("<I", 3 << 23) + b"\0" * 26 + struct.pack("<H", 1))
    style = rec(r.TAG_STYLE, 1, struct.pack("<H", 4) + wchars("개요 1") + struct.pack("<H", 9) + wchars("Outline 1"))
    bullet = rec(r.TAG_BULLET, 1, b"\0" * 12 + wchars(""))
    bindata = rec(r.TAG_BIN_DATA, 1, struct.pack("<HHH", 1, 0x1A, 3) + wchars("png"))
    stream = (rec(r.TAG_ID_MAPPINGS, 0, counts) + bindata + _face("바탕") + _face("돋움") + _face("Arial")
              + _face("Symbol") + char_shape + para_shape + style + bullet)

    info = r._doc_info(r._records(stream))

    mappings = info.find("IdMappings")
    assert (mappings.get("ko-fonts"), mappings.get("symbol-fonts")) == ("2", "1")
    assert [f.get("name") for f in mappings.iter("FaceName")] == ["바탕", "돋움", "Arial", "Symbol"]
    shape = mappings.find("CharShape")
    assert (shape.get("basesize"), shape.get("bold"), shape.get("italic"), shape.find("FontFace").get("ko")) == (
        "1500", "1", "1", "1")
    assert (mappings.find("ParaShape").get("head-shape"), mappings.find("ParaShape").get("numbering-bullet-id")) == (
        "bullet", "1")
    assert (mappings.find("Style").get("local-name"), mappings.find("Style").get("name")) == ("개요 1", "Outline 1")
    assert mappings.find("Bullet").get("char") == ""
    embedding = mappings.find("BinData/BinDataEmbedding")
    assert (embedding.get("storage-id"), embedding.get("ext")) == ("BIN001A", "png")


class FakeOle:
    def __init__(self, streams: dict[str, bytes]):
        self.streams = streams

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exists(self, name):
        return name in self.streams

    def openstream(self, name):
        import io
        return io.BytesIO(self.streams[name])

    def listdir(self):
        return [name.split("/") for name in self.streams]


@contextmanager
def fake_ole(streams: dict[str, bytes], *, is_ole: bool = True):
    import olefile

    with patch.object(olefile, "isOleFile", return_value=is_ole), \
         patch.object(olefile, "OleFileIO", return_value=FakeOle(streams)):
        yield


def file_header(flags: int) -> bytes:
    return b"HWP Document File".ljust(32, b"\0") + struct.pack("<II", 0x05000000, flags)


def deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-15)
    return compressor.compress(data) + compressor.flush()


def test_read_hwp5_inflates_streams_and_orders_sections_by_number():
    streams = {
        "FileHeader": file_header(0x1),
        "DocInfo": deflate(rec(r.TAG_ID_MAPPINGS, 0, b"\0" * 32)),
        "BodyText/Section10": deflate(paragraph(0, wchars("열한째"))),
        "BodyText/Section2": deflate(paragraph(0, wchars("셋째"))),
        "BodyText/Section0": deflate(paragraph(0, wchars("첫째"))),
    }
    with fake_ole(streams):
        root = r.read_hwp5("a.hwp")

    assert root.tag == "HwpDoc" and root.find("DocInfo/IdMappings") is not None
    assert texts(root.find("BodyText")) == ["첫째", "셋째", "열한째"]


@pytest.mark.parametrize("flags", [0x2, 0x4])
def test_read_hwp5_refuses_password_or_distribution_documents(flags):
    with fake_ole({"FileHeader": file_header(flags)}), pytest.raises(r.Hwp5ReadError):
        r.read_hwp5("a.hwp")


def test_read_hwp5_refuses_non_hwp_files():
    with fake_ole({}, is_ole=False), pytest.raises(r.Hwp5ReadError):
        r.read_hwp5("a.hwp")
    with fake_ole({"FileHeader": b"not a hwp"}), pytest.raises(r.Hwp5ReadError):
        r.read_hwp5("a.hwp")
    with fake_ole({"FileHeader": file_header(0x1), "DocInfo": b"not deflate"}), pytest.raises(r.Hwp5ReadError):
        r.read_hwp5("a.hwp")
