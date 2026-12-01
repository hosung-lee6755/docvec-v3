"""PDFium 으로 PDF 를 읽는 공용 층(pdf_backend, 2026-11-30 PyMuPDF 교체)."""
from PIL import Image

from app.pipeline.adapters import pdf_backend as pb
from app.pipeline.adapters import pdf_chars
from tests.unit.pdf_factory import Page, Picture, Rect, Text, build_pdf, text_pdf


def test_info_reports_page_count(tmp_path):
    path = build_pdf(tmp_path / "two.pdf", [Page(), Page()])

    with pb.PdfFile(path) as pdf:
        info = pdf.info()

    assert info.page_count == 2
    assert info.title is None


def test_page_out_of_range_yields_none(tmp_path):
    path = text_pdf(tmp_path / "one.pdf", [(20, 50, "Hello")])

    with pb.PdfFile(path) as pdf, pdf.page(3) as page:
        assert page is None


def test_page_text_keeps_lines_and_spaces_and_clip_takes_only_the_area(tmp_path):
    path = text_pdf(tmp_path / "t.pdf", [(20, 50, "Voluntary reporting area"), (20, 150, "Footer line")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        whole = pb.page_text(page)
        clipped = pb.page_text(page, (10, 35, 290, 60))
        stream, ordered = pb.page_texts(page)

    assert whole == "Voluntary reporting area\nFooter line"
    assert clipped == "Voluntary reporting area"
    assert stream == whole and ordered.splitlines() == whole.splitlines()


def test_words_on_one_height_split_into_separate_lines_when_far_apart(tmp_path):
    # 목차 점선 뒤 쪽 번호, 표의 옆 칸처럼 멀리 떨어진 낱말은 다른 줄 토막이다(PyMuPDF 줄 단위와 같게)
    path = text_pdf(tmp_path / "w.pdf", [(20, 50, "Chapter one"), (250, 50, "12")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        words = pb.page_words(page)

    assert [w[4] for w in words] == ["Chapter", "one", "12"]
    assert words[0][6] == words[1][6] != words[2][6]
    assert words[1][7] == 1 and words[2][7] == 0


def test_drawings_and_pictures_are_found_where_they_are_drawn(tmp_path):
    page = Page(items=(Rect(10, 20, 60, 40), Picture(100, 30, 180, 90)))
    path = build_pdf(tmp_path / "shapes.pdf", [page])

    with pb.PdfFile(path) as pdf, pdf.page(1) as pdf_page:
        drawings = pb.drawing_boxes(pdf_page)
        pictures = pb.image_boxes(pdf_page)
        images = pb.page_images(pdf_page)

    assert [tuple(round(v) for v in box) for box in drawings] == [(10, 20, 60, 40)]
    assert [tuple(round(v) for v in box) for box in pictures] == [(100, 30, 180, 90)]
    assert len(images) == 1 and images[0][1]


def test_render_scales_by_dpi_and_clip_crops_the_area(tmp_path):
    path = build_pdf(tmp_path / "r.pdf", [Page(width=144, height=72, items=(Rect(0, 0, 72, 72),))])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        whole = pb.render(page, 144)
        left = pb.render(page, 144, (0, 0, 72, 72))

    assert whole.size == (288, 144)
    assert left.size == (144, 144)
    assert left.convert("L").getpixel((70, 70)) < 50  # 검은 사각형 안


def test_search_ignores_case_spaces_and_line_breaks(tmp_path):
    # 청크 줄은 PDF 줄바꿈 자리를 공백으로 이어 적는다. 줄마다 상자 하나를 돌려준다
    path = text_pdf(tmp_path / "s.pdf", [(20, 50, "Article one of"), (20, 70, "the regulation")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        across = pb.search(page, "one of the REGULATION")
        missing = pb.search(page, "not there")
        blank = pb.search(page, "   ")

    assert len(across) == 2
    assert across[0][1] < across[1][1]
    assert missing == [] and blank == []


def test_search_skips_text_of_another_box_drawn_between_the_lines(tmp_path):
    # 슬라이드 제목 두 줄 사이에 오른쪽 장식 글이 그려진 순서로 끼어 있어도 제목을 찾는다
    page = Page(items=(
        Text(20, 50, "Overview of", size=18), Text(400, 60, "IV", size=18), Text(20, 70, "the plan", size=18),
    ))
    path = build_pdf(tmp_path / "slide.pdf", [page])

    with pb.PdfFile(path) as pdf, pdf.page(1) as pdf_page:
        boxes = pb.search(pdf_page, "Overview of the plan")

    assert len(boxes) == 2
    assert all(box[2] < 400 for box in boxes)  # 장식 글은 상자에 넣지 않는다


def test_search_skips_a_footnote_mark_of_another_size(tmp_path):
    page = Page(items=(Text(20, 50, "see note", size=10), Text(57, 47, "1", size=14), Text(64, 50, ")", size=10)))
    path = build_pdf(tmp_path / "mark.pdf", [page])

    with pb.PdfFile(path) as pdf, pdf.page(1) as pdf_page:
        assert len(pb.search(pdf_page, "see note)")) == 1


def test_search_does_not_skip_the_first_word_of_the_next_line(tmp_path):
    path = text_pdf(tmp_path / "next.pdf", [(20, 50, "Overview of"), (20, 70, "a plan")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        assert pb.search(page, "Overview of plan") == []


def _form_clipped_pdf(path):
    """양식(Form XObject)을 바깥에서 위쪽 띠(y 200~300)로 잘라 그린 쪽. 양식 안 "Hidden" 줄은 잘려 보이지 않는다."""
    form = b"BT /F1 12 Tf 20 250 Td (Shown) Tj ET BT /F1 12 Tf 20 50 Td (Hidden) Tj ET"
    page = b"q 0 200 300 100 re W n /Fm1 Do Q"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Resources<</XObject<</Fm1 5 0 R>>>>/Contents 4 0 R>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(page), page),
        b"<</Type/XObject/Subtype/Form/BBox[0 0 300 300]/Resources<</Font<</F1 6 0 R>>>>/Length %d>>stream\n%s\nendstream"
        % (len(form), form),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    path.write_bytes(bytes(out))
    return path


def test_text_inside_a_form_clipped_from_outside_is_not_read(tmp_path):
    # 화면 목업처럼 양식을 바깥 클리핑으로 잘라 그리면, 잘린 글은 PDFium 텍스트 페이지에 남아도 읽지 않는다
    path = _form_clipped_pdf(tmp_path / "form_clip.pdf")

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        text = pb.page_text(page)
        objects = pb.object_text(page)

    assert "Shown" in text and "Hidden" not in text
    assert "Shown" in objects  # 재현율용 객체 단위 읽기는 그린 순서대로 객체 글을 모은다


def test_object_text_keeps_each_text_object_on_its_own_line(tmp_path):
    # 같은 높이의 두 글상자를 텍스트 페이지는 한 줄로 합치지만, 객체 단위 읽기는 따로 둔다
    path = text_pdf(tmp_path / "boxes.pdf", [(20, 50, "left box"), (200, 50, "right box")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        assert pb.object_text(page).splitlines() == ["left box", "right box"]


def _char(text, x0, x1, origin_y=60.0):
    return {"text": text, "x0": x0, "x1": x1, "origin_y": origin_y}


def test_ligature_parts_from_one_text_object_are_kept_and_placed_one_after_another():
    # PDFium 은 "ff" 합자를 같은 원점의 f 두 개로 푼다. 둘째 f 를 지우지 않고 첫 f 뒤로 옮긴다("off" 가 "of" 가 되던 문제)
    first = _char("f", 519.1, 522.6)
    second = _char("f", 519.1, 522.6)
    previous = pdf_chars._Previous(index=7, text_obj=1, char=first, origin_x0=first["x0"])

    assert pdf_chars._is_ligature_part(previous, 8, 1, second)
    moved = pdf_chars._after(first, second)
    assert (moved["x0"], moved["x1"]) == (522.6, 526.1)
    assert second["x0"] == 519.1  # 원래 글자는 바꾸지 않는다


def test_same_place_text_from_another_object_or_far_index_is_not_a_ligature():
    first = _char("f", 519.1, 522.6)
    previous = pdf_chars._Previous(index=7, text_obj=1, char=first, origin_x0=first["x0"])

    assert not pdf_chars._is_ligature_part(previous, 8, 2, _char("f", 519.1, 522.6))  # 겹쳐 그린 다른 글자층
    assert not pdf_chars._is_ligature_part(previous, 20, 1, _char("f", 519.1, 522.6))
    assert not pdf_chars._is_ligature_part(previous, 8, 1, _char("(", 519.1, 522.6))


def test_search_ignores_private_use_icon_characters(tmp_path):
    # 아이콘 글꼴 글자(사용자 영역 문자)는 PDFium 이 글로 내지 않으므로 찾는 글에서도 뺀다
    path = text_pdf(tmp_path / "icon.pdf", [(20, 50, "Review result")])

    with pb.PdfFile(path) as pdf, pdf.page(1) as page:
        assert len(pb.search(page, "\U000f02b2 Review result")) == 1


def test_top_left_box_accepts_either_origin():
    assert pb.top_left_box((10, 150, 90, 120), 200) == (10, 50, 90, 80)
    assert pb.top_left_box((10, 50, 90, 80), 200) == (10, 50, 90, 80)


def test_image_file_becomes_one_page_per_frame(tmp_path):
    path = tmp_path / "scan.tiff"
    frames = [Image.new("RGB", (100, 50), "white"), Image.new("RGB", (100, 50), "black")]
    frames[0].save(path, save_all=True, append_images=frames[1:], dpi=(100, 100))

    data = pb.image_to_pdf_bytes(path)

    with pb.PdfFile(data) as pdf:
        count = pdf.page_count()
        with pdf.page(1) as page:
            size = pb.pdf_chars.page_size(page)
    assert count == 2
    assert round(size[0]) == 72 and round(size[1]) == 36
