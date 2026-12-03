"""검색 후보 재정렬용 BM25.

BM25 Okapi 점수는 직접 계산한다(2026-12-02). 예전에는 rank-bm25를 썼는데 2022년 이후 릴리스가 없다.
공식과 상수(k1 1.5, b 0.75, 음수 IDF는 평균 IDF의 0.25배)는 rank-bm25의 BM25Okapi와 같고,
무작위 말뭉치로 점수가 같은지 시험했다(tests/unit/test_bm25_okapi.py). 후보가 수십 개뿐이라 큰 색인용
라이브러리(bm25s)는 쓰지 않는다. 컬렉션 전체 키워드 검색은 Qdrant 희소 벡터 색인이 맡는다(lexical_index).
"""
import math
from collections import Counter

from app.services.dictionary_service import tokenize_batch

_K1 = 1.5
_B = 0.75
_EPSILON = 0.25


def okapi_scores(corpus: list[list[str]], query: list[str]) -> list[float]:
    """문서(낱말 목록)마다 질의의 BM25 Okapi 점수."""
    if not corpus:
        return []
    doc_freqs = [Counter(doc) for doc in corpus]
    doc_lens = [len(doc) for doc in corpus]
    n_docs = len(corpus)
    containing = Counter(word for freqs in doc_freqs for word in freqs)
    if not containing:
        return [0.0] * n_docs
    avgdl = sum(doc_lens) / n_docs
    idf = {word: math.log(n_docs - n + 0.5) - math.log(n + 0.5) for word, n in containing.items()}
    floor = _EPSILON * (sum(idf.values()) / len(idf))
    idf = {word: (floor if value < 0 else value) for word, value in idf.items()}
    scores = [0.0] * n_docs
    for term in query:
        weight = idf.get(term) or 0
        for i, freqs in enumerate(doc_freqs):
            tf = freqs.get(term) or 0
            scores[i] += weight * (tf * (_K1 + 1) / (tf + _K1 * (1 - _B + _B * doc_lens[i] / avgdl)))
    return scores


def bm25_rerank(
    query: str,
    candidates: list[dict],
    text_field: str = "text",
    alpha_vector: float = 0.6,
    alpha_bm25: float = 0.4,
) -> list[dict]:
    """Rerank candidates by combining vector score with BM25 keyword score.

    candidates: list of dicts with at least {text_field: str, "score": float}
    Returns candidates sorted by final_score descending, with "final_score" added.
    """
    if not candidates:
        return []

    # Batched in one kiwipiepy call (corpus + query together) — tokenizing
    # texts one at a time is ~5x slower than batching them.
    tokenized = tokenize_batch([c[text_field] for c in candidates] + [query])
    corpus, tokenized_query = tokenized[:-1], tokenized[-1]

    raw_scores = okapi_scores(corpus, tokenized_query)

    max_bm25 = max(raw_scores) if max(raw_scores) > 0 else 1.0
    normalized = [s / max_bm25 for s in raw_scores]

    results = []
    for i, candidate in enumerate(candidates):
        vector_score = candidate.get("score", 0.0)
        final = alpha_vector * vector_score + alpha_bm25 * normalized[i]
        results.append({**candidate, "bm25_score": normalized[i], "final_score": final})

    results.sort(key=lambda x: x["final_score"], reverse=True)
    return results
