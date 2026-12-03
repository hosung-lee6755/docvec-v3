"""인용 구절 확인(V1, services/citation_quote.py).

답변에서 [n]이 붙은 문장을 n번 발췌문과 견줘, 공백을 무시하고 가장 길게 겹치는 구절을 찾는다.
충분히 길게 겹치면 확인됨이고, 청크 본문 안 글자 범위를 남긴다."""
from app.services.citation_quote import MIN_QUOTE_CHARS, check_citations

CHUNK = "제15조(근무시간) ① 직원의 1주간의 근무시간은 휴게시간을 제외하고 40시간으로 하며, 토요일은 휴무함을 원칙으로 한다."


def test_sentence_that_copies_a_phrase_is_verified_with_the_range_in_the_chunk():
    answer = "직원의 주간 근무시간은 휴게시간을 제외하고 40시간으로 합니다[1]."

    out = check_citations(answer, [{"text": CHUNK}])

    check = out[0]
    assert check["status"] == "chunk"
    assert CHUNK[check["start"]:check["end"]] == check["quote"]
    assert "휴게시간을 제외하고 40시간으로" in check["quote"]


def test_spacing_differences_do_not_break_the_match():
    answer = "근무시간은 휴게 시간을제외하고 40 시간으로 정해져 있습니다[1]."

    assert check_citations(answer, [{"text": CHUNK}])[0]["status"] == "chunk"


def test_paraphrase_without_a_shared_phrase_is_unverified():
    answer = "일주일 노동은 마흔 시간이 기본입니다[1]."

    check = check_citations(answer, [{"text": CHUNK}])[0]
    assert check["status"] == "unverified" and check["start"] is None


def test_phrase_found_only_in_the_parent_context_is_marked_context():
    parent = "제14조(휴가) 연차는 15일을 준다. " + CHUNK
    answer = "연차는 15일을 준다고 정해져 있습니다[1]."

    check = check_citations(answer, [{"text": CHUNK, "context_text": parent}])[0]
    assert check["status"] == "context" and check["start"] is None


def test_uncited_excerpt_has_no_check_and_each_marker_maps_to_its_excerpt():
    other = "제20조(출장) 출장비는 실비로 지급한다."
    answer = "출장비는 실비로 지급한다고 되어 있습니다[2]."

    out = check_citations(answer, [{"text": CHUNK}, {"text": other}])

    assert out[0] is None
    assert out[1]["status"] == "chunk"


def test_grouped_markers_and_out_of_range_numbers_are_handled():
    answer = "휴게시간을 제외하고 40시간으로 합니다[1, 3][7]."

    out = check_citations(answer, [{"text": CHUNK}, {"text": "무관"}, {"text": "휴게시간을 제외하고 40시간으로"}])

    assert out[0]["status"] == "chunk" and out[2]["status"] == "chunk" and out[1] is None


def test_short_common_words_are_not_enough():
    assert MIN_QUOTE_CHARS >= 8
    answer = "원칙으로 한다[1]."  # 겹치는 글이 짧아 근거로 보지 않는다

    assert check_citations(answer, [{"text": CHUNK}])[0]["status"] == "unverified"


def test_fact_in_the_previous_sentence_counts_when_the_marker_sentence_only_points_to_the_source():
    # 로컬 모델은 "…40시간입니다. 이 정보는 [1]에서 확인할 수 있습니다."처럼 사실과 인용 번호를 나눠 쓴다
    answer = "직원의 근무시간은 휴게시간을 제외하고 40시간입니다. 이 정보는 [1]에서 확인할 수 있습니다."

    assert check_citations(answer, [{"text": CHUNK}])[0]["status"] == "chunk"


def test_wrong_number_in_the_previous_sentence_stays_unverified():
    chunk = "| 언로딩 시간 | 3h | 8.7h | 22h |"
    answer = "언로딩 시간의 평균은 3시간입니다. 이는 [1] 표에서 확인할 수 있습니다."

    assert check_citations(answer, [{"text": chunk}])[0]["status"] == "unverified"
