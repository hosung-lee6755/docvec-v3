"""글자를 윤곽선으로 그린 쪽 찾기. 이런 쪽은 글자 층이 비어 Docling 이 본문을 읽지 못한다(2026-11-25)."""
from app.pipeline.adapters.pdf_outline_text import outline_text_pages, outline_text_share
from tests.unit.pdf_factory import Page, Rect, Text, build_pdf


def _pdf(tmp_path):
    text_page = Page(612, 792, (Text(50, 80, "Native text layer line " * 4),))
    # 글자 윤곽선 대신 작은 도형을 많이 그린다
    outline_page = Page(612, 792, tuple(Rect(50 + i, 100, 52 + i, 110) for i in range(150)))
    return build_pdf(tmp_path / "mixed.pdf", [text_page, outline_page, Page(612, 792)])


def test_outline_text_pages_finds_pages_drawn_without_a_text_layer(tmp_path):
    assert outline_text_pages(_pdf(tmp_path)) == [2]


def test_outline_text_share_counts_against_all_pages(tmp_path):
    assert outline_text_share(_pdf(tmp_path)) == 1 / 3


def test_unreadable_file_has_no_outline_pages(tmp_path):
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"not a pdf")
    assert outline_text_pages(broken) == [] and outline_text_share(broken) == 0.0
