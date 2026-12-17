"""구조 분석이 쓰는 줄 분류 규칙: 번호·기호 표제 패턴, 목차 줄 찾기, 표·반복 줄 판별, 글자 크기 기반 표제 (structure_blocks.py에서 분리)."""

import re


from app.pipeline.blocks.toc_detection import titled_toc_indices


# 점 번호("1.2 개요")와 붙임표 번호("1-1. 개발 범위")를 함께 받는다. 붙임표 번호는 마디마다 두 자리 이하이고 뒤에 마침표가
# 있을 때만 받는다. 그래야 전화번호(010-1234-5678), 날짜(2026-11-25), 범위("3-4 명")가 제목이 되지 않는다(AIDE 제안서, 2026-11-25)
_HEADING_NUMBERED_RE = re.compile(r"^(\d+(?:\.\d+)*|\d{1,2}(?:-\d{1,2})+(?=\.))[.\)]?\s+\S")
_NUMBER_PARTS_RE = re.compile(r"[.-]")


def _number_depth(number: str) -> int:
    """번호의 마디 수. "1.2"와 "1-2"는 2다."""
    return len(_NUMBER_PARTS_RE.split(number))
_HEADING_KOREAN_RE = re.compile(r"^제\s*\d+\s*[장절조편]")
# 공고문·계획서 hwpx 는 글자 크기 없이 "□ 사업개요" 로 절을 나눈다(한국 공문서 관례).
_HEADING_SQUARE_BULLET_RE = re.compile(r"^□\s*\S")
_LIST_RE = re.compile(r"^([-*•]|\d+[\).])\s+\S")
# 줄 정보의 style_name 가운데 파서가 목록 항목으로 판정한 값(Docling label)
_PARSER_LIST_STYLES = frozenset({"list_item", "list-item"})
# pdf_adapter.py가 표를 만나면 "[표 N]\n{table_text}" 형태로 RawTextBlock을
# 만들고, extraction_blocks.py가 그걸 다른 블록들과 "\n\n"로 이어붙여
# parsed_text를 만든다 — 이 마커 줄이 표의 시작이라는 유일한 신호다. 표의
# 2번째 이후 행("셀1 | 셀2 | ...")은 그 자체로는 표처럼 보이지 않으므로
# _classify로는 구분할 수 없다 — _build_blocks가 첫 줄만 보고 TABLE 누적을
# 시작한 뒤, 뒤따르는 줄은 재분류하지 않고 그대로 이어붙인다.
_TABLE_MARKER_RE = re.compile(r"^\[표\s*\d+\]$")
# 마커의 번호를 뽑아 Document.tables[*]["id"]를 역으로 찾는다(문서 파싱
# 고도화 Phase 3, DocumentNode.source_table_id) — 어댑터가 이 번호를 문서
# 전체에서 순차 부여하므로(pdf_adapter.py의 table_ordinal 주석 참고),
# doc.tables 리스트도 같은 순서로 쌓여 번호-1이 곧 리스트 인덱스가 된다.
_TABLE_MARKER_NUMBER_RE = re.compile(r"^\[표\s*(\d+)\]")
# 목차 항목: "1장 서론 ..... 3" 처럼 점선/공백 리더 뒤에 페이지 번호로 끝나는
# 짧은 줄. 문서 앞부분에서 이런 줄이 연속(_TOC_MIN_RUN개 이상) 나타나면 목차
# 블록으로 본다 — 번호 매김이 붙은 항목("1. 서론 ... 3")은 원래 정규식으로도
# HEADING처럼 보였을 것이므로, 목차로 확정되면 그 판단을 덮어써 문서 구조
# 트리에 가짜 제목이 섞이지 않게 한다.
# 리더는 점(.), 줄임표(…), 가운뎃점(·, ㆍ, ‥), 밑줄과 하이픈, 공백(탭 포함)을 받는다
_TOC_ENTRY_RE = re.compile(r".{2,}[.…·ㆍ‥_\-\s]{3,}\d{1,4}\s*$")
_TOC_MIN_RUN = 3
_TOC_SEARCH_WINDOW = 60
# 정렬 오차 허용 폭 — extraction_layout은 pdfplumber 문자 클러스터링으로,
# parsed_text의 줄 구분은 extract_text() 자체의 줄 나눔으로 각각 독립적으로
# 계산되므로 완전히 1:1로 맞물리지 않을 수 있다. 못 맞춘 줄은 그냥 폰트 신호
# 없이(정규식만으로) 분류되는 것으로 안전하게 성능 저하 없이 넘어간다.
_ALIGN_LOOKAHEAD = 5
# 폰트 신호만으로 제목 승격을 트리거하려면 본문 대표 크기보다 이 정도는 더
# 커야 한다 — 렌더링 지터로 우연히 조금 더 큰 글자가 가짜 제목이 되지 않게.
_HEADING_FONT_DELTA = 2.0
_HEADING_LEVEL1_RATIO = 1.3


def _detect_toc_line_offsets(text: str) -> set[int]:
    """목차 줄의 시작 오프셋. 두 규칙을 합친다.

    - 문서 앞부분에서 "제목 ..... 3" 꼴이 연속 _TOC_MIN_RUN줄 이상 나타나는 경우
    - "목차"/"차례" 제목 뒤 항목이 본문에 다시 나오는 경우(쪽 번호 없는 목차, toc_detection 참고)
    """
    return _leader_toc_offsets(text) | _titled_toc_offsets(text)


def _titled_toc_offsets(text: str) -> set[int]:
    offsets: list[int] = []
    lines: list[str] = []
    offset = 0
    for line in text.split("\n"):
        if line.strip():
            offsets.append(offset)
            lines.append(line)
        offset += len(line) + 1
    return {offsets[i] for i in titled_toc_indices(lines)}


def _leader_toc_offsets(text: str) -> set[int]:
    """문서 앞부분(첫 _TOC_SEARCH_WINDOW개 비어있지 않은 줄 이내)에서 목차
    패턴이 연속 _TOC_MIN_RUN줄 이상 나타나면 그 줄들의 시작 오프셋 집합을
    반환한다. 못 찾으면 빈 집합(목차 없음으로 안전하게 처리)."""
    offset = 0
    non_empty_seen = 0
    run: list[int] = []
    for line in text.split("\n"):
        line_start = offset
        offset += len(line) + 1
        stripped = line.strip()
        if not stripped:
            if len(run) >= _TOC_MIN_RUN:
                return set(run)
            run = []
            continue
        non_empty_seen += 1
        if non_empty_seen > _TOC_SEARCH_WINDOW:
            break
        if _TOC_ENTRY_RE.match(stripped):
            run.append(line_start)
        else:
            if len(run) >= _TOC_MIN_RUN:
                return set(run)
            run = []
    return set(run) if len(run) >= _TOC_MIN_RUN else set()


def _split_multiline_entries(entries: list[dict]) -> list[dict]:
    """여러 줄을 담은 글꼴 항목을 줄마다 같은 글꼴의 항목으로 나눈다. 본문 텍스트는 줄 단위로 짝을 찾으므로,
    나누지 않으면 그런 항목이 몇 개만 이어져도 짝을 잃고 뒤쪽 줄 전체가 글꼴 정보 없이 분류된다
    (HTML 고도화보고서 실측: 1095개 중 144개만 짝지어져 번호 없는 큰 제목이 모두 문단이 됨, 2026-11-19)."""
    split: list[dict] = []
    for entry in entries:
        lines = [line for line in (entry.get("text") or "").split("\n") if line.strip()]
        if len(lines) <= 1:
            split.append(entry)
            continue
        split.extend({**entry, "text": line} for line in lines)
    return split


class _LineLayoutCursor:
    """text.split("\n")로 훑는 줄과 extraction_layout 항목을 순차 정렬한다
    (완전한 문자 오프셋 대조 대신, 작은 lookahead 창 안에서 텍스트가 일치하는
    다음 항목을 찾는 최선 노력 방식 — 표/헤더/푸터처럼 한쪽에만 있는 줄이
    있어도 깨지지 않는다)."""

    def __init__(self, entries: list[dict]):
        self._entries = _split_multiline_entries(entries)
        self._pos = 0

    def match(self, stripped_line: str) -> dict | None:
        if not stripped_line:
            return None
        limit = max(0, min(_ALIGN_LOOKAHEAD, len(self._entries) - self._pos))
        for i in range(limit):
            idx = self._pos + i
            if self._entries[idx]["text"].strip() == stripped_line:
                self._pos = idx + 1
                return self._entries[idx]
        return None


def _resolve_source_table_id(block_text: str, tables: list[dict] | None) -> str | None:
    """A TABLE node's `block_text` starts with the adapter's "[표 N]" marker
    (N assigned sequentially across the whole document — see pdf_adapter.py's
    `table_ordinal`). `tables` (Document.tables) is built by iterating the
    same pages/tables in the same order, so N-1 is directly that list's
    index. Returns None when there's no marker, no tables, or N is out of
    range (e.g. a document processed before source_table_id existed)."""
    if not tables:
        return None
    match = _TABLE_MARKER_NUMBER_RE.match(block_text)
    if not match:
        return None
    index = int(match.group(1)) - 1
    if not (0 <= index < len(tables)):
        return None
    return tables[index].get("id")


def _body_font_size(entries: list[dict]) -> float | None:
    sizes = [round(e["font_size"], 1) for e in entries if e.get("font_size")]
    if not sizes:
        return None
    return max(set(sizes), key=sizes.count)


# 숫자로 시작한다는 이유만으로 제목이 되던 줄을 거른다(2026-11-16 점검). 스캔 PDF와 HWPX의 그림 OCR에서
# 표의 숫자 행("5.07    5.08 ..."), 쪽 머리말("6  2022 ... 분석보고서"), 참고문헌("02 홍길동. (2020). ...")이
# 번호 제목으로 잡혔다.
_HEADING_MAX_CHARS = 50
_DATE_ONLY_RE = re.compile(
    r"^(?:\d{4}\s*년\s*\d{1,2}\s*월(?:\s*\d{1,2}\s*일)?|\d{4}[.\-/]\s*\d{1,2}(?:[.\-/]\s*\d{1,2})?)\.?$"
)
_HEADING_MAX_LEADING_NUMBER = 99
# 서식 끝의 받는 사람 줄("한국해양수산개발원장 귀하")은 크고 굵어도 제목이 아니다(제안요청서, 2026-11-20 감사)
_ADDRESSEE_RE = re.compile(r"\S\s*귀\s*[하중]$")
_WIDE_GAP_RE = re.compile(r"\S {3,}\S|\s\|\s")
# 참고문헌 항목의 출판 연도 "(2020)."
_CITATION_YEAR_RE = re.compile(r"\((?:19|20)\d{2}\)\.")
# 번호 바로 뒤에 또 숫자가 오면 쪽 번호와 연도("8 2022 ... 분석보고서")다
_NUMBER_THEN_NUMBER_RE = re.compile(r"^[.)]?\s*\d{2,}")
# "1)" 꼴 번호는 문서마다 깊이가 달라 장 제목(레벨 1)으로 두면 트리가 무너진다
_PAREN_NUMBER_LEVEL = 3
_REPEATED_LINE_MIN_COUNT = 3
_REPEATED_LINE_MIN_KEY = 8
_REPEATED_LINE_MAX_CHARS = 80
_BULLET_CHARS = set("•◦▪▫○●■□◆◇ㅇ※-*·")
# 쪽의 처음과 끝에서 몇 줄까지를 머리말·꼬리말 후보로 볼지
_PAGE_EDGE_LINES = 2
# 칸 구분선 "|"가 이만큼 있으면 표 행이다. 머리말에 구분선 하나를 쓰는 경우("보고서 | 2022")는 남긴다
_TABLE_ROW_MIN_PIPES = 2
_NON_KEY_RE = re.compile(r"[\d\s]+")


def _is_letter_spaced(stripped: str) -> bool:
    """"1. 목    적"처럼 번호 뒤의 글자를 한 자씩 띄워 쓴 제목인지. 넓은 간격이 있어도 표의 줄이 아니다."""
    tokens = stripped.split()
    return len(tokens) >= 3 and all(len(token) == 1 for token in tokens[1:])


def _plausible_numbered_heading(line: str, number: str) -> bool:
    stripped = line.strip()
    has_wide_gap = bool(_WIDE_GAP_RE.search(stripped)) and not _is_letter_spaced(stripped)
    if len(stripped) > _HEADING_MAX_CHARS or has_wide_gap or _CITATION_YEAR_RE.search(stripped):
        return False
    if int(_NUMBER_PARTS_RE.split(number)[0]) > _HEADING_MAX_LEADING_NUMBER:
        return False
    rest = stripped[stripped.find(number) + len(number):]
    if _NUMBER_THEN_NUMBER_RE.match(rest):
        return False
    # 앞 번호를 뺀 나머지에 글자가 숫자보다 많아야 제목이다("1. 서론"은 제목, "5.07 5.08"은 숫자 행)
    letters = sum(ch.isalpha() for ch in rest)
    digits = sum(ch.isdigit() for ch in rest)
    return letters > digits


def _is_table_line(stripped: str) -> bool:
    return (
        stripped.startswith("|")
        or stripped.count("|") >= _TABLE_ROW_MIN_PIPES
        or bool(_TABLE_MARKER_RE.match(stripped))
    )


def _page_edge_line_starts(text: str, page_map: list | None) -> set[int]:
    """각 쪽의 처음과 끝 몇 줄(빈 줄 제외)의 시작 위치. page_map 항목은 [쪽 끝 위치, 쪽 번호]다.

    쪽 끝을 셀 때는 표 줄("[표 N]" 표시, 칸 구분선 "|"가 있는 행, 표시 바로 다음의 표 제목)을 건너뛴다. 스캔 PDF 는
    쪽의 표 글을 OCR 글 뒤에 붙이므로, 표 줄을 세면 꼬리말이 쪽 끝에서 밀려나 본문으로 남는다(서울 데이터 펠로우십
    보고서, 2026-11-20). HWP 표 행은 맨 앞에 "|"가 없어("요구사항 고유번호 |  | MPR-002") 구분선 개수로 가린다.
    쪽 머리는 예전처럼 모든 줄을 센다. 쪽 머리의 표 다음에 오는 본문 소제목이 머리말로 잡히지 않게 하려는 것이다
    (조사료 지침 "《조사료 장거리 유통비 지원》")."""
    if not page_map or len(page_map) < 2:
        return set()
    starts: list[int] = []
    body_starts: list[int] = []
    offset = 0
    after_marker = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped:
            starts.append(offset)
            if not (_is_table_line(stripped) or after_marker):
                body_starts.append(offset)
            after_marker = bool(_TABLE_MARKER_RE.match(stripped))
        offset += len(line) + 1
    edges: set[int] = set()
    page_start = 0
    for entry in page_map:
        page_end = entry[0]
        edges.update([s for s in starts if page_start <= s < page_end][:_PAGE_EDGE_LINES])
        edges.update([s for s in body_starts if page_start <= s < page_end][-_PAGE_EDGE_LINES:])
        page_start = page_end
    return edges


def _running_header_offsets(text: str, page_map: list | None) -> set[int]:
    """쪽 가장자리에 있고, 숫자와 공백을 뺀 내용이 같은 줄이 여러 쪽에 나오면 머리말·꼬리말이다.
    요소 위치 정보가 없는 경로(HWP/HWPX, 스캔 PDF)용이다. 쪽 경계를 모르면 아무것도 표시하지 않는다
    (본문에서 반복되는 "위반 건수 : 2개" 같은 줄을 지우지 않기 위해, 2026-11-16)."""
    edges = _page_edge_line_starts(text, page_map)
    if not edges:
        return set()
    by_key: dict[str, list[int]] = {}
    offset = 0
    for line in text.split("\n"):
        stripped = line.strip()
        # 글머리표 줄("• 위반 건수 : 2개")은 쪽 끝에 와도 본문 목록이다
        is_bullet = stripped[:1] in _BULLET_CHARS or bool(_LIST_RE.match(stripped))
        if offset in edges and stripped and not is_bullet and len(stripped) <= _REPEATED_LINE_MAX_CHARS:
            key = _NON_KEY_RE.sub("", stripped)
            if len(key) >= _REPEATED_LINE_MIN_KEY:
                by_key.setdefault(key, []).append(offset)
        offset += len(line) + 1
    return {o for offsets in by_key.values() if len(offsets) >= _REPEATED_LINE_MIN_COUNT for o in offsets}


def _classify(
    line: str, layout: dict | None, body_font_size: float | None,
) -> tuple[str, int | None]:
    if _TABLE_MARKER_RE.match(line):
        return "TABLE", None
    # 각주 role은 extraction_blocks._detect_header_footer_footnote_lines가
    # 페이지 하단 위치 + 각주 마커 패턴이라는, 여기 정규식보다 더 구체적인
    # 신호로 이미 판정해 둔 결과다 — "1) ..." 같은 각주 표기는 번호매김
    # 정규식(_HEADING_NUMBERED_RE)과도 우연히 일치할 수 있으므로, 각주로
    # 태깅된 줄은 일반 정규식 분류보다 먼저 확정한다.
    if layout and layout.get("role") == "footnote":
        return "FOOTNOTE", None
    # 파서(Docling)가 목록 항목으로 읽은 줄은 번호가 붙어도 제목이 아니다. 목록 기호를 되살린 뒤(2026-11-26)
    # "1. 데이터 파이프라인" 같은 짧은 번호 항목이 아래 번호 제목 규칙에 걸리지 않게 먼저 정한다
    if layout and layout.get("style_name") in _PARSER_LIST_STYLES:
        return "LIST_ITEM", None
    m = _HEADING_NUMBERED_RE.match(line)
    if m and _plausible_numbered_heading(line, m.group(1)):
        if line[len(m.group(1)):].startswith(")"):
            return "HEADING", _PAREN_NUMBER_LEVEL
        level = _number_depth(m.group(1))
        return "HEADING", level
    if _HEADING_KOREAN_RE.match(line):
        return "HEADING", 1
    if _HEADING_SQUARE_BULLET_RE.match(line):
        # 보도자료·지침은 본문 문장도 □ 로 시작한다. 제목 길이를 넘으면 문단이다(d1 보도자료, 2026-11-24)
        if len(line.strip()) <= _HEADING_MAX_CHARS:
            return "HEADING", 1
        return "PARAGRAPH", None
    if _LIST_RE.match(line):
        return "LIST_ITEM", None
    # 문서가 스스로 "개요 N" 스타일로 표시한 문단은 그 수준의 제목이다(HWPX, 전체 점검 2-12).
    # 번호 패턴이 있으면 위에서 이미 정해졌고, 여기는 번호 없이 스타일만 쓴 제목을 받는다.
    # 한글에서는 개요 스타일로 본문 문장을 쓰기도 하므로 제목 길이를 넘는 문단은 제외한다.
    if layout and layout.get("heading_level") and len(line.strip()) <= _HEADING_MAX_CHARS:
        return "HEADING", int(layout["heading_level"])
    # 정규식이 아무것도 못 찾았을 때만 폰트 신호로 폴백 승격한다(문서 파싱
    # 고도화 Phase 2) — 번호/장절조 패턴 없이 굵고 큰 글씨로만 된 제목을
    # 놓치지 않기 위함. 정규식이 뭔가를 판단했다면 항상 그 판단이 우선.
    # 표지의 날짜("2025년 12월", "2025.12.21")는 굵고 크게 쓰여도 제목이 아니다(HWPX 실측, 2026-11-16)
    if _DATE_ONLY_RE.match(line.strip()) or _ADDRESSEE_RE.search(line.strip()):
        return "PARAGRAPH", None
    if layout and layout.get("is_bold") and body_font_size and layout.get("font_size"):
        if layout["font_size"] >= body_font_size + _HEADING_FONT_DELTA:
            level = 1 if layout["font_size"] >= body_font_size * _HEADING_LEVEL1_RATIO else 2
            return "HEADING", level
    return "PARAGRAPH", None


def _is_font_only_heading(line: str, layout: dict | None) -> bool:
    """번호·장절·제목 표시 없이 글자 크기와 굵기만으로 제목이 된 줄인지. _classify 의 판정 순서를 따른다."""
    numbered = _HEADING_NUMBERED_RE.match(line)
    if numbered and _plausible_numbered_heading(line, numbered.group(1)):
        return False
    if _HEADING_KOREAN_RE.match(line) or _HEADING_SQUARE_BULLET_RE.match(line):
        return False
    return not (layout and layout.get("heading_level"))


class _FontHeadingNester:
    """글꼴로만 잡힌 제목의 수준을 앞선 제목과의 글자 크기 비교로 정한다. 자기보다 글자가 큰 가장 가까운
    앞선 제목의 한 단계 아래에 두고, 최대 수준을 넘으면 최대 수준에 맞춘다(문단으로 떨어뜨리지 않음).
    번호 제목은 번호가 정한 수준을 그대로 쓰고 기준점으로만 쌓는다(HTML h2~h5 실측, 2026-11-19)."""

    def __init__(self, numbered_sizes: dict[float, int] | None = None, sizes_follow_markup: bool = False) -> None:
        self._stack: list[tuple[int, float | None]] = []
        # 글자 크기가 제목 태그에서 온 형식(HTML, 마크다운)만 크기로 번호 제목의 수준을 고친다. HWPX·PDF 의
        # 글자 크기는 단계를 그대로 반영하지 않는다(UIUX 보고서 "2. 과업 내용"이 절로 내려가는 오판, 2026-11-19)
        self._sizes_follow_markup = sizes_follow_markup
        # 장 번호 제목의 글자 크기 → 수준 1. 번호 없는 같은 크기 제목도 장 수준으로 둔다
        self._numbered_sizes = numbered_sizes or {}

    def place(self, level: int | None, layout: dict | None, font_only: bool, max_level: int | None) -> int | None:
        size = layout.get("font_size") if layout else None
        chapter_sizes = [s for s, chapter_level in self._numbered_sizes.items() if chapter_level == 1]
        if self._sizes_follow_markup and level == 1 and size is not None and chapter_sizes and size < min(chapter_sizes):
            # 번호 규칙상 수준 1("1. … 알림")이어도 장 제목보다 글자가 작으면 절 안의 목록형 번호다
            font_only = True
        if font_only and size is not None and level is not None:
            level = self._numbered_sizes.get(size) or self._level_below_larger(size)
            if max_level is not None:
                level = min(level, max_level)
        if level is None:
            return level
        return self._push(level, size)

    def _level_below_larger(self, size: float) -> int:
        """같은 크기의 가장 가까운 앞선 제목이 있으면 그 형제, 더 큰 제목이 먼저 나오면 그 한 단계 아래."""
        for stacked_level, stacked_size in reversed(self._stack):
            if stacked_size is None:
                # 글꼴 정보를 못 짝지은 번호 제목은 크기를 비교할 수 없어 기준으로 쓰지 않는다
                continue
            if stacked_size > size:
                return stacked_level + 1
            if stacked_size == size:
                return stacked_level
        return 1

    def _push(self, level: int, size: float | None) -> int:
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()
        self._stack.append((level, size))
        return level


def _numbered_heading_sizes(text: str, layout_entries: list[dict] | None) -> dict[float, int]:
    """장 번호 제목("1 사업 개요")이 쓰는 글자 크기를 수준 1로 고정한다. 같은 크기의 번호 없는 제목("완료 결과
    요약")이 문서 제목(h1) 뒤에 먼저 나와도 장과 같은 수준을 주려고 본문 전체를 먼저 훑는다. 더 작은 크기의
    "1. …"은 절 안의 목록형 번호일 수 있어 기준으로 쓰지 않는다(고도화보고서 7.3절 알림 목록 실측)."""
    levels_by_size: dict[float, set[int]] = {}
    cursor = _LineLayoutCursor(layout_entries or [])
    for line in text.split("\n"):
        stripped = line.strip()
        layout = cursor.match(stripped) if stripped else None
        if not (layout and layout.get("is_bold") and layout.get("font_size")):
            continue
        numbered = _HEADING_NUMBERED_RE.match(stripped)
        if not numbered or not _plausible_numbered_heading(stripped, numbered.group(1)):
            continue
        if stripped[len(numbered.group(1)):].startswith(")"):
            continue
        levels_by_size.setdefault(layout["font_size"], set()).add(_number_depth(numbered.group(1)))
    if not levels_by_size:
        return {}
    # 장 번호("1 사업 개요")가 쓰는 가장 큰 크기만 기준으로 쓴다. 더 작은 크기의 "1. …"은 절 안의 목록형 번호일 수 있다
    chapter_size = max(levels_by_size)
    return {chapter_size: 1} if levels_by_size[chapter_size] == {1} else {}


_MARKUP_HEADING_SUFFIXES = (".html", ".htm", ".md", ".markdown")


def _uses_markup_headings(filename: str | None) -> bool:
    return (filename or "").lower().endswith(_MARKUP_HEADING_SUFFIXES)
