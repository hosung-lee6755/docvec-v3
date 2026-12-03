"""인용 구절 확인(V1, 2026-12-02).

답변의 [n] 표시는 "이 문장의 근거는 n번 발췌문"이라는 뜻이지만, 실제로 그 발췌문에 그런 내용이 있는지는
확인하지 않았다. 여기서는 [n]이 붙은 문장을 n번 발췌문과 견줘 가장 길게 겹치는 구절을 찾는다.

- 공백과 마크다운 기호(* _ ` # > |)는 무시하고 견준다. 표 칸 구분선이나 줄바꿈 때문에 놓치지 않게 한다.
- 겹친 구절이 MIN_QUOTE_CHARS자 이상이면 확인됨이다. 청크 본문에서 찾으면 그 글자 범위를 남겨 화면이
  원문 자리를 표시할 수 있게 하고, 답변 생성 때 함께 넘긴 앞뒤 문맥(context_text)에서만 찾으면 범위 없이
  "주변 문맥에서 확인"으로 둔다.
- 뜻은 같지만 표현을 바꾼 문장은 "확인 안 됨"이 될 수 있다. 문자열 비교라 결과가 매번 같고 LLM이 필요 없다.

인용마다 확인됨·확인 안 됨만 보여 주고, 답변 전체를 근거 개수로 단계화하거나 색으로 등급을 매기지 않는다
(특허_회피와_기술_최신성_검토 R3).
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

# 이보다 짧게 겹치면 "규정에 따라", "원칙으로 한다" 같은 흔한 말일 수 있어 근거로 보지 않는다(공백 뺀 글자 수)
MIN_QUOTE_CHARS = 8
STATUS_CHUNK, STATUS_CONTEXT, STATUS_UNVERIFIED = "chunk", "context", "unverified"

_MARKER_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?。])\s+|\n+")
_IGNORED = set("*_`#>|")


def _normalized(text: str) -> tuple[str, list[int]]:
    """비교용 글과, 그 글의 각 글자가 원문 몇 번째 글자였는지의 목록."""
    chars: list[str] = []
    positions: list[int] = []
    for i, ch in enumerate(text):
        if ch.isspace() or ch in _IGNORED:
            continue
        chars.append(ch.lower())
        positions.append(i)
    return "".join(chars), positions


def _cited_sentences(answer: str) -> list[tuple[str, set[int]]]:
    """(인용 표시를 뺀 문장, 그 문장이 가리키는 발췌문 번호들). 인용 번호가 붙은 문장마다 바로 앞 문장도
    같은 번호로 함께 낸다. 로컬 모델은 "…40시간입니다. 이 정보는 [1]에서 확인할 수 있습니다."처럼 사실과
    인용 번호를 다른 문장에 쓰기 때문이다(2026-12-02 골든 평가 답변 실측)."""
    sentences = _SENTENCE_END_RE.split(answer or "")
    out = []
    for i, sentence in enumerate(sentences):
        numbers = {int(n) for group in _MARKER_RE.findall(sentence) for n in group.split(",")}
        if not numbers:
            continue
        out.append((_MARKER_RE.sub(" ", sentence), numbers))
        if i > 0:
            out.append((_MARKER_RE.sub(" ", sentences[i - 1]), numbers))
    return out


def _longest_match(sentence: str, text: str) -> tuple[int, int]:
    """(발췌문 쪽 시작, 길이). 둘 다 정규화한 글 기준."""
    match = SequenceMatcher(None, sentence, text, autojunk=False).find_longest_match(0, len(sentence), 0, len(text))
    return match.b, match.size


def _check_one(sentences: list[str], citation: dict) -> dict:
    chunk_text = citation.get("text") or ""
    chunk_norm, chunk_pos = _normalized(chunk_text)
    start, size = max((_longest_match(s, chunk_norm) for s in sentences), key=lambda m: m[1])
    if size >= MIN_QUOTE_CHARS:
        begin, end = chunk_pos[start], chunk_pos[start + size - 1] + 1
        return {"status": STATUS_CHUNK, "quote": chunk_text[begin:end], "start": begin, "end": end}
    context_norm, _ = _normalized(citation.get("context_text") or "")
    if context_norm and any(_longest_match(s, context_norm)[1] >= MIN_QUOTE_CHARS for s in sentences):
        return {"status": STATUS_CONTEXT, "quote": None, "start": None, "end": None}
    return {"status": STATUS_UNVERIFIED, "quote": None, "start": None, "end": None}


def check_citations(answer: str, citations: list[dict]) -> list[dict | None]:
    """발췌문마다 확인 결과. 답변이 한 번도 가리키지 않은 발췌문은 None이다."""
    sentences_by_index: dict[int, list[str]] = {}
    for sentence, numbers in _cited_sentences(answer):
        normalized, _ = _normalized(sentence)
        for n in numbers:
            sentences_by_index.setdefault(n, []).append(normalized)
    return [
        _check_one(sentences_by_index[i], citation) if i in sentences_by_index else None
        for i, citation in enumerate(citations, start=1)
    ]
