"""대시보드 통계 엔드포인트 테스트 — 실제 Postgres(SAVEPOINT 롤백).

대상: app/api/v1/endpoints/stats.py (/stats 가시 범위·상태 집계, /stats/processing 24시간 처리 현황).
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.api.v1.endpoints import stats as api
from app.db.models.quality_report import QualityReport
from app.db.models.workflow_run import WorkflowRun, WorkflowRunStep
from tests.unit.api_pg_helpers import (  # noqa: F401
    add_member,
    db_session,
    make_block,
    make_collection,
    make_document,
    make_project,
    make_user,
    make_valid_graph,
    make_version,
    make_workflow,
)

NOW = datetime.utcnow()


@pytest.fixture
async def world(db_session):
    owner = await make_user(db_session, "editor", "owner")
    other = await make_user(db_session, "viewer", "other")
    return dict(db=db_session, owner=owner, other=other)


# ---------- /stats ----------

@pytest.mark.asyncio
async def test_get_stats_counts_owned_and_shared_documents_by_status(world):
    db, owner, other = world["db"], world["owner"], world["other"]
    own_col = await make_collection(db, owner, None, name="own")
    await make_document(db, owner, own_col, status="INDEXED")
    await make_document(db, owner, own_col, status="EMBEDDING")
    await make_document(db, owner, own_col, status="ANALYZING")  # 처리 중으로 집계
    await make_document(db, owner, own_col, status="FAILED")
    await make_document(db, owner, own_col, status="WAITING_REVIEW")  # 검토 대기(옛 REVIEW_PENDING 과 묶음)
    await make_document(db, owner, own_col, status="REVIEW_PENDING")
    # 남의 프로젝트 컬렉션 문서는 프로젝트 멤버일 때만 보인다
    project = await make_project(db, other, "shared")
    await add_member(db, project, owner, "viewer", other)
    shared_col = await make_collection(db, other, project, name="shared-col")
    await make_document(db, other, shared_col, status="INDEXED")
    private_col = await make_collection(db, other, None, name="private")
    await make_document(db, other, private_col, status="INDEXED")

    stats = await api.get_stats(db, owner)

    assert stats == {
        "total_documents": 7, "processing": 2, "indexed": 2, "waiting_review": 2, "failed": 1, "collections": 2,
    }


@pytest.mark.asyncio
async def test_get_stats_for_a_project_counts_only_its_current_documents_like_the_list(world):
    # 프로젝트 문서 화면 요약 띠가 모든 프로젝트와 이전 버전까지 세어 "전체 70" 옆 목록이 26건이었다(2026-11-26)
    db, owner, other = world["db"], world["owner"], world["other"]
    project = await make_project(db, owner, "mine")
    col = await make_collection(db, owner, project, name="in-project")
    await make_document(db, owner, col, status="INDEXED")
    await make_document(db, owner, col, status="PARSING")
    old = await make_document(db, owner, col, status="INDEXED")
    old.lifecycle_state = "superseded"
    elsewhere = await make_collection(db, owner, None, name="elsewhere")
    await make_document(db, owner, elsewhere, status="PARSING")
    await db.flush()

    in_project = await api.get_stats(db, owner, project_id=project.id)
    everywhere = await api.get_stats(db, owner)

    assert (in_project["total_documents"], in_project["processing"], in_project["indexed"]) == (2, 1, 1)
    assert (everywhere["total_documents"], everywhere["processing"]) == (3, 2)


@pytest.mark.asyncio
async def test_get_stats_empty_for_user_without_data(world):
    stats = await api.get_stats(world["db"], world["other"])
    assert stats == {
        "total_documents": 0, "processing": 0, "indexed": 0, "waiting_review": 0, "failed": 0, "collections": 0,
    }


@pytest.mark.asyncio
async def test_get_stats_for_a_collection_counts_only_that_collection(world):
    # 컬렉션에서 들어온 문서 목록의 요약 카드는 그 컬렉션 문서만 센다(프로젝트 전체 수와 달라야 한다)
    db, owner, other = world["db"], world["owner"], world["other"]
    project = await make_project(db, owner, "p")
    cool = await make_collection(db, owner, project, name="cool")
    power = await make_collection(db, owner, project, name="power")
    for _ in range(3):
        await make_document(db, owner, cool, status="INDEXED")
    await make_document(db, owner, power, status="FAILED")
    await db.flush()

    whole = await api.get_stats(db, owner, project_id=project.id)
    in_cool = await api.get_stats(db, owner, collection_id=cool.id)

    assert whole["total_documents"] == 4
    assert (in_cool["total_documents"], in_cool["indexed"], in_cool["failed"]) == (3, 3, 0)


@pytest.mark.asyncio
async def test_get_stats_for_a_collection_requires_access_to_it(world):
    from fastapi import HTTPException

    db, owner, other = world["db"], world["owner"], world["other"]
    private = await make_collection(db, owner, None, name="private")
    await make_document(db, owner, private, status="INDEXED")
    await db.flush()

    with pytest.raises(HTTPException) as exc:
        await api.get_stats(db, other, collection_id=private.id)
    assert exc.value.status_code in (403, 404)


# ---------- /stats/processing ----------

async def _run(db, version, doc, status, trigger="UPLOAD", created=None, **fields) -> WorkflowRun:
    run = WorkflowRun(version_id=str(version.id), document_id=str(doc.id), status=status,
                      trigger=trigger, created_at=created or NOW, **fields)
    db.add(run)
    await db.flush()
    return run


@pytest.mark.asyncio
async def test_processing_stats_empty_state_has_zero_rates(world):
    result = await api.get_processing_stats(world["db"], world["owner"])
    assert result.processed_documents == 0 and result.failure_rate == 0.0 and result.reprocess_rate == 0.0
    assert result.avg_quality is None and result.avg_queue_seconds is None
    assert result.block_stats == [] and result.recent_failures == []


@pytest.mark.asyncio
async def test_processing_stats_aggregates_runs_quality_blocks_and_failures(world):
    db, owner = world["db"], world["owner"]
    wf = await make_workflow(db, owner, None, kind="ANALYSIS")
    version = await make_version(db, wf, owner, published=True)
    source, sink = await make_valid_graph(db, version)
    col = await make_collection(db, owner, None)
    doc_ok = await make_document(db, owner, col, filename="ok.txt")
    doc_bad = await make_document(db, owner, col, filename="bad.txt")
    await make_document(db, owner, col, status="WAITING_REVIEW")

    ok_run = await _run(db, version, doc_ok, "COMPLETED", started_at=NOW + timedelta(seconds=10))
    repro_run = await _run(db, version, doc_ok, "COMPLETED", trigger="REPROCESS")
    bad_run = await _run(db, version, doc_bad, "FAILED", error_message="boom")
    await _run(db, version, doc_bad, "COMPLETED", created=NOW - timedelta(days=3))  # 24시간 밖
    db.add(QualityReport(run_id=str(ok_run.id), document_id=str(doc_ok.id), overall_score=0.8, status="SUCCESS"))
    db.add(QualityReport(run_id=str(repro_run.id), document_id=str(doc_ok.id), overall_score=0.6, status="SUCCESS"))
    db.add(WorkflowRunStep(run_id=ok_run.id, block_instance_id=source.id, status="COMPLETED",
                           started_at=NOW, completed_at=NOW + timedelta(seconds=4)))
    db.add(WorkflowRunStep(run_id=bad_run.id, block_instance_id=source.id, status="FAILED",
                           started_at=NOW, completed_at=NOW - timedelta(seconds=9)))  # 음수 → 평균에서 제외
    db.add(WorkflowRunStep(run_id=bad_run.id, block_instance_id=sink.id, status="COMPLETED"))
    await db.flush()

    result = await api.get_processing_stats(db, owner)

    assert result.processed_documents == 1  # 24시간 내 COMPLETED 문서(중복 제거)
    assert result.failure_rate == pytest.approx(1 / 3)
    assert result.reprocess_rate == pytest.approx(1 / 3)
    assert result.avg_quality == pytest.approx(0.7)
    assert result.waiting_review_count == 1
    assert result.avg_queue_seconds == pytest.approx(10.0)
    blocks = {b.block_type: b for b in result.block_stats}
    assert blocks["input"].execution_count == 2 and blocks["input"].failure_rate == 0.5
    assert blocks["input"].avg_duration_seconds == pytest.approx(4.0)
    assert blocks["output"].avg_duration_seconds is None
    assert [(f.filename, f.error_message) for f in result.recent_failures] == [("bad.txt", "boom")]


@pytest.mark.asyncio
async def test_processing_stats_counts_a_processing_once_not_its_follow_up_analysis_run(world):
    # 처리 한 번은 전처리 실행과 그 뒤 자동 분석 실행(AUTO_ANALYSIS) 둘이다. 실행 수를 분모로 써서 재처리만 한 날도
    # 재처리율이 50%, 실패율과 큐 대기는 절반으로 나왔다(2026-11-27 처리 현황 검증)
    db, owner = world["db"], world["owner"]
    wf = await make_workflow(db, owner, None)
    version = await make_version(db, wf, owner, published=True)
    col = await make_collection(db, owner, None)
    redone = await make_document(db, owner, col)
    broken = await make_document(db, owner, col)
    await _run(db, version, redone, "COMPLETED", trigger="REPROCESS", started_at=NOW + timedelta(seconds=10))
    await _run(db, version, redone, "COMPLETED", trigger="AUTO_ANALYSIS", started_at=NOW)
    await _run(db, version, broken, "COMPLETED", trigger="REPROCESS", started_at=NOW + timedelta(seconds=20))
    await _run(db, version, broken, "FAILED", trigger="AUTO_ANALYSIS", started_at=NOW, error_message="x")

    result = await api.get_processing_stats(db, owner)

    assert result.reprocess_rate == 1.0
    assert result.failure_rate == 0.5
    assert result.avg_queue_seconds == pytest.approx(15.0)


@pytest.mark.asyncio
async def test_processing_stats_cover_the_documents_the_list_shows(world):
    # 본인이 올린 문서만 세어, 관리자는 볼 수 있는 문서 70건 가운데 본인 업로드 37건만 셌고 검토 대기 수가 사이드바
    # 배지(문서 목록의 WAITING_REVIEW 수)와 달랐다(2026-11-27). 문서 목록과 같은 가시성으로 센다
    db, owner, other = world["db"], world["owner"], world["other"]
    wf = await make_workflow(db, other, None)
    version = await make_version(db, wf, other, published=True)
    project = await make_project(db, other, "shared")
    await add_member(db, project, owner, "viewer", other)
    shared_col = await make_collection(db, other, project, name="shared-col")
    shared = await make_document(db, other, shared_col, status="WAITING_REVIEW")
    await _run(db, version, shared, "FAILED", error_message="boom")
    hidden = await make_document(db, other, await make_collection(db, other, None, name="private"), status="WAITING_REVIEW")
    await _run(db, version, hidden, "FAILED", error_message="secret")
    old = await make_document(db, other, shared_col, status="WAITING_REVIEW")
    old.lifecycle_state = "superseded"
    await db.flush()

    result = await api.get_processing_stats(db, owner)

    assert result.waiting_review_count == 1
    assert [f.error_message for f in result.recent_failures] == ["boom"]
    assert result.failure_rate == 1.0


@pytest.mark.asyncio
async def test_processing_stats_scoped_to_current_user(world):
    db, owner, other = world["db"], world["owner"], world["other"]
    wf = await make_workflow(db, owner, None)
    version = await make_version(db, wf, owner, published=True)
    doc = await make_document(db, owner, None)
    await _run(db, version, doc, "FAILED", error_message="x")

    mine = await api.get_processing_stats(db, owner)
    theirs = await api.get_processing_stats(db, other)

    assert mine.failure_rate == 1.0 and len(mine.recent_failures) == 1
    assert theirs.failure_rate == 0.0 and theirs.recent_failures == []
    assert (await db.scalar(select(WorkflowRun.id).limit(1))) is not None
