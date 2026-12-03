"""BM25 Okapi 점수(services/bm25_service.okapi_scores, 2026-12-02 rank-bm25 대체).

rank-bm25(2022년 이후 릴리스 없음)를 직접 구현으로 바꿨다. 순위가 바뀌지 않도록 rank-bm25가 설치된 동안
무작위 말뭉치로 점수가 같은지 견줬다. 설치되어 있지 않으면 그 비교는 건너뛰고, rank-bm25 0.2.2로 미리 계산해 둔
고정 기준값과만 견준다."""
import random

import pytest

from app.services.bm25_service import okapi_scores

VOCAB = [f"w{i}" for i in range(30)]


def _corpus(rng, n_docs):
    return [[rng.choice(VOCAB) for _ in range(rng.randint(0, 25))] for _ in range(n_docs)]


def test_scores_match_rank_bm25_on_random_corpora():
    rank_bm25 = pytest.importorskip("rank_bm25")
    rng = random.Random(20261202)
    for _ in range(300):
        corpus = _corpus(rng, rng.randint(1, 40))
        if not any(corpus):
            continue
        query = [rng.choice(VOCAB) for _ in range(rng.randint(1, 6))] + ["없는낱말"]
        expected = list(rank_bm25.BM25Okapi(corpus).get_scores(query))
        assert okapi_scores(corpus, query) == pytest.approx(expected, rel=1e-12, abs=1e-12)


# rank-bm25 0.2.2 BM25Okapi(CORPUS).get_scores(query)로 계산한 값(2026-12-02)
CORPUS = [["계약", "기간", "연장"], ["계약", "해지", "통보", "기간"], ["예산", "집행"], ["계약"], ["보안", "점검", "기간", "기간"]]
PINNED = [
    (["계약", "기간"], [0.37771157887, 0.326822294292, 0.0, 0.274267955511, 0.244750328012]),
    (["기간", "없는낱말"], [0.188855789435, 0.163411147146, 0.0, 0.0, 0.244750328012]),
    (["예산"], [0.0, 0.0, 1.26070262634, 0.0, 0.0]),
]


@pytest.mark.parametrize("query, expected", PINNED)
def test_scores_match_values_pinned_from_rank_bm25(query, expected):
    assert okapi_scores(CORPUS, query) == pytest.approx(expected, abs=1e-11)


def test_negative_idf_is_replaced_by_a_quarter_of_the_average_idf():
    import math

    corpus = [["a", "b"], ["a"], ["a", "c"]]
    idf_a = math.log(0.5) - math.log(3.5)
    idf_bc = math.log(2.5) - math.log(1.5)
    floor = 0.25 * (idf_a + 2 * idf_bc) / 3
    avgdl = 5 / 3

    scores = okapi_scores(corpus, ["a"])

    expected = [floor * (2.5 / (1 + 1.5 * (0.25 + 0.75 * n / avgdl))) for n in (2, 1, 2)]
    assert scores == pytest.approx(expected)


def test_empty_corpus_or_all_empty_documents_score_zero():
    assert okapi_scores([], ["a"]) == []
    assert okapi_scores([[], []], ["a"]) == [0.0, 0.0]
