"""골든쿼리 평가(v3 마일스톤 7, .claude/plans/m7-data-lifecycle.plan.md).

평가는 채팅과 같은 검색 경로(pipeline.tasks.chat._retrieve_chunks)로 워커에서 돈다. 컬렉션 검색 설정,
재순위, 사전 확장, 권한 필터, 현재 버전 조건이 모두 같다. 실행자의 권한으로 검색하므로 결과에
실행자가 볼 수 없는 문서는 나오지 않는다. 자동 재평가는 컬렉션 소유자의 권한으로 돈다.

기대 문서가 없는 질의는 "답 없음" 질의다(2026-12-02). 문서에 근거가 없는 질문에 답을 지어내지 않고 거절하는지
보려고 둔다. 검색 지표 평균에서는 빼고, 답변까지 평가하면 거절했는지(abstained)를 따로 센다.

일치 판정은 문서 계보(lineage) 단위다. 기대 문서가 새 버전으로 바뀌어도 같은 문서로 본다.
질의마다 정밀도, 재현율, 적중 여부(hit@k), 역순위(첫 정답의 1/순위)를 내고 평균을 낸다.

회귀: 컬렉션의 기준 실행(is_baseline)과 비교해 적중률, 재현율, MRR 가운데 하나라도
settings.golden_regression_tolerance보다 크게 떨어지면 회귀다. 기준에서 맞혔는데 이번에 놓친 질의도
기록한다. 기준이 없으면 그 실행이 기준이 된다.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, select

from app.core.config import settings
from app.db.models.collection import Collection
from app.db.models.document import Document
from app.db.models.golden_eval_run import GoldenEvalRun
from app.db.models.golden_query import GoldenQuery

logger = logging.getLogger(__name__)

RUN_QUEUED, RUN_RUNNING, RUN_DONE, RUN_FAILED = "QUEUED", "RUNNING", "DONE", "FAILED"
TRIGGER_MANUAL = "manual"
# 평가가 만든 대화의 채널. 사용자 대화 목록(web)과 MCP 동시 실행 제한(mcp)에 섞이지 않는다
EVAL_CHANNEL = "eval"
AUTO_TRIGGERS = ("search_settings", "dictionary", "new_version", "lifecycle", "document_deleted")
REGRESSION_METRICS = ("mean_hit_rate", "mean_recall", "mean_mrr")
# 허용치와 똑같이 떨어진 경우를 부동소수 오차(0.95 - 1.0 = -0.0500…04)로 회귀라 하지 않게 둔다
_FLOAT_SLACK = 1e-9
_ERROR_MAX_LEN = 500
# 이보다 오래 대기·실행 중인 평가는 워커가 죽었거나 메시지를 잃은 것으로 보고 실패로 정리한다
STALE_RUN_MINUTES = 30
# 회귀 지표와 질의별 값의 대응
_PER_QUERY_KEY = {"mean_hit_rate": "hit", "mean_recall": "recall", "mean_mrr": "reciprocal_rank"}


# ---------------------------------------------------------------------------
# 지표(순수 함수)
# ---------------------------------------------------------------------------

def _ordered_unique(values: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for v in values:
        if v and v not in seen:
            seen.append(v)
    return seen


def score_query(expected_ids: list, retrieved_ids: list[str], lineage_of: dict[str, str]) -> dict:
    """retrieved_ids는 순위 순서의 문서 id다. 같은 계보는 한 번만 센다.
    기대 문서가 없으면 답 없음 질의라 검색 점수를 매기지 않는다."""
    if not expected_ids:
        return {
            "unanswerable": True, "precision": None, "recall": None, "hit": None,
            "reciprocal_rank": None, "first_hit_rank": None,
        }
    expected = _ordered_unique(lineage_of.get(str(e), str(e)) for e in expected_ids)
    retrieved = _ordered_unique(lineage_of.get(str(r), str(r)) for r in retrieved_ids)
    expected_set = set(expected)
    overlap = expected_set & set(retrieved)
    rank = next((i + 1 for i, lineage in enumerate(retrieved) if lineage in expected_set), 0)
    return {
        "precision": len(overlap) / len(retrieved) if retrieved else 0.0,
        "recall": len(overlap) / len(expected) if expected else 0.0,
        "hit": rank > 0,
        "reciprocal_rank": 1.0 / rank if rank else 0.0,
        "first_hit_rank": rank or None,
    }


_ANSWER_MAX_LEN = 4000


def _fact_key(text: str) -> str:
    """띄어쓰기와 대소문자, 천 단위 쉼표 차이로 놓치지 않게 맞춘 비교용 문자열."""
    return "".join(text.split()).replace(",", "").lower()


def score_facts(expected_facts: list[str], answer: str | None) -> dict:
    """답에 기대 사실이 몇 개 들어 있는지 센다. 문자열 포함 여부만 보므로 결과가 매번 같다.
    표현을 바꿔 쓴 답은 놓칠 수 있으니, 사실은 숫자나 이름처럼 그대로 나와야 하는 짧은 문구로 적는다."""
    facts = [f for f in expected_facts if f and f.strip()]
    haystack = _fact_key(answer or "")
    found = [f for f in facts if _fact_key(f) in haystack]
    return {
        "expected_facts": facts,
        "facts_found": found,
        "fact_recall": len(found) / len(facts) if facts else None,
    }


_NUMBER_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_LIST_NUMBER_RE = re.compile(r"(?m)^\s*\d+[.)]\s")
_CITATION_STRIP_RE = re.compile(r"\[\d+\]")


def _numbers_in(text: str) -> list[str]:
    return [n.replace(",", "") for n in _NUMBER_RE.findall(text)]


def score_faithfulness(answer: str | None, source_texts: list[str]) -> dict:
    """답에 나온 수치가 인용한 근거 본문에도 있는지 센다(근거에 없는 수치 검사).
    규칙으로만 세므로 같은 입력에는 항상 같은 값이 나온다. 수치만 보므로 말을 바꿔 틀리게 쓴 문장은
    못 잡는다. 판정할 수 없으면(답이나 근거가 없거나 답에 수치가 없음) faithfulness는 None이다.
    인용 표시 [1]과 줄머리 번호(1.)는 수치로 세지 않는다."""
    if not answer or not source_texts:
        return {"faithfulness": None, "unsupported_numbers": []}
    cleaned = _LIST_NUMBER_RE.sub("", _CITATION_STRIP_RE.sub("", answer))
    numbers = _ordered_unique(_numbers_in(cleaned))
    if not numbers:
        return {"faithfulness": None, "unsupported_numbers": []}
    source_numbers = {n for text in source_texts for n in _numbers_in(text)}
    unsupported = [n for n in numbers if n not in source_numbers]
    return {"faithfulness": 1 - len(unsupported) / len(numbers), "unsupported_numbers": unsupported}


def mean_faithfulness(results: list[dict]) -> float | None:
    values = [r["faithfulness"] for r in results if r.get("faithfulness") is not None]
    return sum(values) / len(values) if values else None


# 답에 [1] 같은 인용 표시가 하나도 없으면 근거를 대지 않은 답, 곧 거절로 본다. 채팅 프롬프트는 근거가 있는
# 문장마다 인용 번호를 달게 하고, 근거가 약해 거절한 답(chat._NO_EVIDENCE_ANSWER)에는 인용이 없다
_CITATION_MARK_RE = re.compile(r"\[\d+\]")


def score_abstention(answer: str | None) -> dict:
    if answer is None:
        return {"abstained": None}
    return {"abstained": not _CITATION_MARK_RE.search(answer)}


def mean_abstain_rate(results: list[dict]) -> float | None:
    """답 없음 질의 가운데 거절한 비율. 답을 만들지 않은 실행이면 None."""
    values = [r["abstained"] for r in results if r.get("unanswerable") and r.get("abstained") is not None]
    return sum(1 for v in values if v) / len(values) if values else None


def _answerable(results: list[dict]) -> list[dict]:
    return [r for r in results if not r.get("unanswerable")]


def mean_fact_recall(results: list[dict]) -> float | None:
    values = [r["fact_recall"] for r in results if r.get("fact_recall") is not None]
    return sum(values) / len(values) if values else None


def summarize(results: list[dict]) -> dict:
    results = _answerable(results)
    n = len(results)
    if not n:
        return {"mean_precision": 0.0, "mean_recall": 0.0, "mean_hit_rate": 0.0, "mean_mrr": 0.0}
    return {
        "mean_precision": sum(r["precision"] for r in results) / n,
        "mean_recall": sum(r["recall"] for r in results) / n,
        "mean_hit_rate": sum(1 for r in results if r["hit"]) / n,
        "mean_mrr": sum(r["reciprocal_rank"] for r in results) / n,
    }


def _mean_of(rows: list[dict], key: str) -> float | None:
    values = [r.get(key) for r in rows]
    if not values or any(v is None for v in values):
        return None
    return sum(float(v) for v in values) / len(values)


def compare_with_baseline(baseline: GoldenEvalRun, means: dict, results: list[dict], tolerance: float) -> dict:
    """기준 실행과 비교한다. 두 실행에 모두 있는 질의만 비교해, 질의를 추가·삭제·수정한 것이 회귀로
    보이지 않게 한다. 기준에 질의별 값이 없는 지표(마일스톤 7 이전 실행의 적중률, MRR)는 건너뛴다."""
    base_rows = {str(r.get("golden_query_id")): r for r in _answerable(baseline.results or [])}
    common = [r for r in _answerable(results) if str(r["golden_query_id"]) in base_rows]
    base_common = [base_rows[str(r["golden_query_id"])] for r in common]
    metrics: dict[str, dict] = {}
    regressed: list[str] = []
    for name in REGRESSION_METRICS:
        key = _PER_QUERY_KEY[name]
        base = _mean_of(base_common, key)
        current = _mean_of(common, key)
        if base is None or current is None:
            continue
        delta = current - base
        metrics[name] = {"baseline": base, "current": current, "delta": delta}
        if -delta > tolerance + _FLOAT_SLACK:
            regressed.append(name)
    baseline_hits = {str(r.get("golden_query_id")) for r in baseline.results or [] if r.get("hit")}
    lost = [
        {"golden_query_id": r["golden_query_id"], "query": r["query"]}
        for r in _answerable(results)
        if not r["hit"] and str(r["golden_query_id"]) in baseline_hits
    ]
    return {
        "is_regression": bool(regressed),
        "detail": {
            "baseline_run_id": str(baseline.id),
            "tolerance": tolerance,
            "metrics": metrics,
            "regressed_metrics": regressed,
            "lost_queries": lost,
            "compared_queries": len(common),
        },
    }


# ---------------------------------------------------------------------------
# 실행(워커, sync 세션)
# ---------------------------------------------------------------------------

def _lineage_map(db, document_ids: set[str]) -> dict[str, str]:
    if not document_ids:
        return {}
    rows = db.execute(
        select(Document.id, Document.lineage_id).where(Document.id.in_(sorted(document_ids)))
    ).all()
    return {str(doc_id): str(lineage) for doc_id, lineage in rows}


def _retrieved_document_ids(chunks: list[dict]) -> list[str]:
    return _ordered_unique(str(c.get("document_id")) for c in chunks if c.get("document_id"))


def _answer_result(db, run: GoldenEvalRun, gq: GoldenQuery) -> dict:
    """채팅과 똑같은 경로(generate_answer)로 답을 만들어 기대 사실과 대조한다.
    평가용 대화는 channel="eval"이라 사용자의 대화 목록에 나오지 않고, 답변 캐시도 쓰지 않는다.
    답 하나가 실패해도 평가 전체는 계속한다."""
    from app.db.models.chat_conversation import ChatConversation
    from app.db.models.chat_message import ChatMessage
    from app.pipeline.tasks.chat import generate_answer

    conversation = ChatConversation(
        user_id=str(run.created_by), collection_id=str(run.collection_id), model_key=settings.mcp_answer_model,
        title=f"[평가] {gq.query.strip()[:50]}", channel=EVAL_CHANNEL,
    )
    db.add(conversation)
    db.flush()
    message = ChatMessage(conversation_id=conversation.id, query=gq.query, status="PENDING", mode="standard")
    db.add(message)
    db.commit()
    message_id = str(message.id)
    try:
        generate_answer.apply(args=[message_id])
    except Exception:  # noqa: BLE001
        logger.exception("golden eval answer failed: run=%s query=%s", run.id, gq.id)
    db.expire_all()
    message = db.get(ChatMessage, message_id)
    done = message is not None and message.status == "DONE"
    answer = (message.answer or "") if done else ""
    return {
        **score_facts(list(gq.expected_facts or []), answer),
        **(score_faithfulness(answer, [c.get("text") or "" for c in message.citations or []]) if done else {}),
        **(score_abstention(answer if done else None) if not gq.expected_document_ids else {}),
        "answer_status": "DONE" if done else "FAILED",
        "answer": answer[:_ANSWER_MAX_LEN] or None,
        "citation_count": len(message.citations or []) if done else 0,
    }


def _wants_answer(gq: GoldenQuery) -> bool:
    """답을 만들어 볼 질의: 기대 사실이 있는 질의와 답 없음 질의(거절하는지 본다)."""
    return bool(gq.expected_facts) or not gq.expected_document_ids


def evaluate_run_sync(db, run_id: str) -> GoldenEvalRun | None:
    """대기 중인 실행 하나를 끝까지 돌린다. 실패하면 FAILED와 사유를 남긴다."""
    from app.pipeline.tasks.chat import _retrieve_chunks
    from app.services.agentic.deep_search import top_rerank_score
    from app.services.search_settings import collection_search_settings_sync

    run = db.get(GoldenEvalRun, run_id)
    if run is None or run.status != RUN_QUEUED:
        return run
    run.status = RUN_RUNNING
    db.commit()
    collection_id = str(run.collection_id)
    try:
        search = collection_search_settings_sync(db, collection_id)
        queries = db.scalars(select(GoldenQuery).where(GoldenQuery.collection_id == collection_id)).all()
        retrieved_by_query: dict[str, list[str]] = {}
        top_score_by_query: dict[str, float | None] = {}
        for gq in queries:
            chunks = _retrieve_chunks(
                db, str(run.created_by), gq.query, collection_id, limit=run.top_k, record_stats=False,
            )
            retrieved_by_query[str(gq.id)] = _retrieved_document_ids(chunks)
            # 거절 기준(검색 설정 min_rerank_score)을 정할 때 답 있는 질의와 답 없는 질의의 점수 분포를 본다
            top_score_by_query[str(gq.id)] = top_rerank_score(chunks)
        all_ids = {str(d) for gq in queries for d in gq.expected_document_ids}
        all_ids |= {d for ids in retrieved_by_query.values() for d in ids}
        lineage_of = _lineage_map(db, all_ids)
        results = [
            {
                "golden_query_id": str(gq.id),
                "query": gq.query,
                "expected_document_ids": [str(d) for d in gq.expected_document_ids],
                "retrieved_document_ids": retrieved_by_query[str(gq.id)],
                "top_rerank_score": top_score_by_query[str(gq.id)],
                **score_query(gq.expected_document_ids, retrieved_by_query[str(gq.id)], lineage_of),
                **(_answer_result(db, run, gq) if run.with_answers and _wants_answer(gq) else {}),
            }
            for gq in queries
        ]
        _finish(db, run, results, summarize(results), search.model_dump())
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.exception("golden eval failed: run=%s", run_id)
        run = db.get(GoldenEvalRun, run_id)
        run.status = RUN_FAILED
        run.error_message = f"{type(exc).__name__}: {exc}"[:_ERROR_MAX_LEN]
        run.completed_at = datetime.now(timezone.utc)
        db.commit()
    return run


def _finish(db, run: GoldenEvalRun, results: list[dict], means: dict, search_settings: dict) -> None:
    run.results = results
    run.mean_precision = means["mean_precision"]
    run.mean_recall = means["mean_recall"]
    run.mean_hit_rate = means["mean_hit_rate"]
    run.mean_mrr = means["mean_mrr"]
    run.mean_fact_recall = mean_fact_recall(results)
    run.mean_faithfulness = mean_faithfulness(results)
    run.mean_abstain_rate = mean_abstain_rate(results)
    run.search_settings = search_settings
    baseline = db.scalar(
        select(GoldenEvalRun).where(
            GoldenEvalRun.collection_id == run.collection_id,
            GoldenEvalRun.is_baseline.is_(True),
            GoldenEvalRun.id != run.id,
        )
    )
    if baseline is None:
        run.is_baseline = True
        run.is_regression = None
        run.regression = None
    else:
        comparison = compare_with_baseline(baseline, means, results, settings.golden_regression_tolerance)
        run.is_regression = comparison["is_regression"]
        run.regression = comparison["detail"]
    run.status = RUN_DONE
    run.completed_at = datetime.now(timezone.utc)
    db.commit()


# ---------------------------------------------------------------------------
# 예약 — 골든쿼리가 있는 컬렉션만, 이미 대기 중인 자동 실행이 있으면 새로 만들지 않는다
# ---------------------------------------------------------------------------

def _has_queries_stmt(collection_id: str):
    return select(exists().where(GoldenQuery.collection_id == collection_id))


def _stale_cutoff() -> datetime:
    return (datetime.now(timezone.utc) - timedelta(minutes=STALE_RUN_MINUTES)).replace(tzinfo=None)


def _pending_auto_stmt(collection_id: str):
    # 오래된 대기 실행은 잃어버린 것으로 보고 새 예약을 막지 않는다
    return select(
        exists().where(
            GoldenEvalRun.collection_id == collection_id,
            GoldenEvalRun.status == RUN_QUEUED,
            GoldenEvalRun.trigger != TRIGGER_MANUAL,
            GoldenEvalRun.created_at > _stale_cutoff(),
        )
    )


def fail_stale_runs_sync(db) -> int:
    """오래 대기하거나 실행 중인 평가를 실패로 정리한다. 화면의 진행 표시(폴링)도 여기서 끝난다."""
    stale = db.scalars(
        select(GoldenEvalRun).where(
            GoldenEvalRun.status.in_([RUN_QUEUED, RUN_RUNNING]),
            GoldenEvalRun.created_at < _stale_cutoff(),
        )
    ).all()
    for run in stale:
        run.status = RUN_FAILED
        run.error_message = f"{STALE_RUN_MINUTES}분 안에 끝나지 않아 중단된 것으로 처리했습니다"
        run.completed_at = datetime.now(timezone.utc)
    if stale:
        db.commit()
    return len(stale)


def enqueue_run(run_id: str, countdown: int = 0) -> None:
    from app.pipeline.tasks.golden_eval import run_golden_eval

    run_golden_eval.apply_async(args=[run_id], countdown=countdown)


def new_run(
    collection_id: str, created_by: str, top_k: int, trigger: str, with_answers: bool = False,
) -> GoldenEvalRun:
    return GoldenEvalRun(
        collection_id=collection_id, created_by=created_by, top_k=top_k, status=RUN_QUEUED, trigger=trigger,
        with_answers=with_answers,
    )


def schedule_golden_eval_sync(db, collection_id: str, trigger: str) -> str | None:
    from app.services.search_settings import collection_search_settings_sync

    if not db.scalar(_has_queries_stmt(collection_id)) or db.scalar(_pending_auto_stmt(collection_id)):
        return None
    owner = db.scalar(select(Collection.created_by).where(Collection.id == collection_id))
    if owner is None:
        return None
    run = new_run(collection_id, str(owner), collection_search_settings_sync(db, collection_id).top_k, trigger)
    db.add(run)
    db.commit()
    enqueue_run(str(run.id), settings.golden_auto_eval_delay_seconds)
    return str(run.id)


async def schedule_golden_eval(db, collection_id: str, trigger: str) -> str | None:
    from app.services.search_settings import DEFAULT_SEARCH_SETTINGS, stored_collection_search_settings

    if not await db.scalar(_has_queries_stmt(collection_id)) or await db.scalar(_pending_auto_stmt(collection_id)):
        return None
    owner = await db.scalar(select(Collection.created_by).where(Collection.id == collection_id))
    if owner is None:
        return None
    stored = await stored_collection_search_settings(db, collection_id)
    run = new_run(collection_id, str(owner), (stored or DEFAULT_SEARCH_SETTINGS).top_k, trigger)
    db.add(run)
    await db.commit()
    enqueue_run(str(run.id), settings.golden_auto_eval_delay_seconds)
    return str(run.id)


async def schedule_for_all_collections(db, trigger: str) -> list[str]:
    """사전처럼 모든 컬렉션에 영향을 주는 변경용. 골든쿼리가 있는 컬렉션만 예약한다."""
    collection_ids = (await db.scalars(select(GoldenQuery.collection_id).distinct())).all()
    scheduled = []
    for cid in collection_ids:
        run_id = await schedule_golden_eval(db, str(cid), trigger)
        if run_id:
            scheduled.append(run_id)
    return scheduled
