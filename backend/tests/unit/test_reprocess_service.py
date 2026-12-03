"""Unit coverage for the stuck-run watchdog and reprocess guard relaxation
added to recover a WorkflowRun/WorkflowRunStep that Celery's hard time limit
SIGKILLed mid-execution (billiard kills the worker fork process directly, so
no application code ever runs to mark the run FAILED — see
app/services/reprocess_service.py::reconcile_stuck_run)."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.reprocess_service import (
    ReprocessError,
    ReprocessImpact,
    compute_reprocess_impact,
    reconcile_stuck_run,
    start_partial_reprocess,
)


def _doc(active_run_id=None):
    doc = MagicMock()
    doc.id = uuid4()
    doc.active_run_id = active_run_id
    doc.status = "PARSING"
    doc.error_message = None
    return doc


def _run(status="RUNNING", timeout_overrides=None):
    run = MagicMock()
    run.id = uuid4()
    run.status = status
    run.error_message = None
    run.completed_at = None
    run.timeout_overrides = timeout_overrides
    return run


def _step(started_at, status="RUNNING"):
    step = MagicMock()
    step.status = status
    step.started_at = started_at
    step.error_code = None
    step.error_message = None
    step.completed_at = None
    step.block_instance_id = uuid4()
    return step


def _block(block_type, config=None):
    block = MagicMock()
    block.block_type = block_type
    block.config = config or {}
    return block


@pytest.mark.asyncio
async def test_reconcile_stuck_run_returns_false_when_no_active_run():
    doc = _doc(active_run_id=None)
    db = AsyncMock()

    assert await reconcile_stuck_run(db, doc) is False
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_stuck_run_returns_false_when_run_not_running():
    run = _run(status="COMPLETED")
    doc = _doc(active_run_id=run.id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=run)

    assert await reconcile_stuck_run(db, doc) is False
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_stuck_run_returns_false_when_no_running_step():
    run = _run(status="RUNNING")
    doc = _doc(active_run_id=run.id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=run)
    db.scalar = AsyncMock(return_value=None)

    assert await reconcile_stuck_run(db, doc) is False
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_stuck_run_returns_false_within_timeout_grace():
    run = _run(status="RUNNING")
    doc = _doc(active_run_id=run.id)
    step = _step(started_at=datetime.utcnow() - timedelta(seconds=100))
    block = _block("text_extract", config={"timeoutSeconds": 300})

    db = AsyncMock()
    db.get = AsyncMock(side_effect=[run, block])
    db.scalar = AsyncMock(return_value=step)

    assert await reconcile_stuck_run(db, doc) is False
    assert step.status == "RUNNING"
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_stuck_run_marks_failed_when_timeout_and_grace_exceeded():
    run = _run(status="RUNNING")
    doc = _doc(active_run_id=run.id)
    step = _step(started_at=datetime.utcnow() - timedelta(seconds=400))
    block = _block("text_extract", config={"timeoutSeconds": 300})

    db = AsyncMock()
    db.get = AsyncMock(side_effect=[run, block])
    db.scalar = AsyncMock(return_value=step)

    result = await reconcile_stuck_run(db, doc)

    assert result is True
    assert step.status == "FAILED"
    assert step.error_code == "TIMEOUT_EXCEEDED"
    assert "300" in step.error_message
    assert run.status == "FAILED"
    assert run.error_message == step.error_message
    assert doc.status == "FAILED"
    assert doc.error_message == step.error_message
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconcile_stuck_run_prefers_run_timeout_override_over_block_config():
    run = _run(status="RUNNING", timeout_overrides={"text_extract": 1200})
    doc = _doc(active_run_id=run.id)
    # 1000s elapsed: exceeds the block's own default (300s) but stays within
    # this run's 1200s override + grace — must NOT be marked failed.
    step = _step(started_at=datetime.utcnow() - timedelta(seconds=1000))
    block = _block("text_extract", config={"timeoutSeconds": 300})

    db = AsyncMock()
    db.get = AsyncMock(side_effect=[run, block])
    db.scalar = AsyncMock(return_value=step)

    assert await reconcile_stuck_run(db, doc) is False
    db.commit.assert_not_called()


def _impact_db(parent_run):
    """compute_reprocess_impact's calls beyond the status guard, wired to an
    empty graph (no upstream blocks) so only the guard itself is exercised."""
    db = AsyncMock()
    db.get = AsyncMock(return_value=parent_run)
    empty_result = MagicMock()
    empty_result.all.return_value = []
    db.scalars = AsyncMock(return_value=empty_result)
    db.scalar = AsyncMock(return_value=0)
    return db


@pytest.mark.asyncio
async def test_compute_reprocess_impact_allows_failed_parent_run():
    run = _run(status="FAILED")
    doc = _doc(active_run_id=run.id)
    start_block = _block("text_extract")
    start_block.id = uuid4()
    db = _impact_db(run)

    impact = await compute_reprocess_impact(db, doc, start_block)

    assert impact.parent_run is run


@pytest.mark.asyncio
async def test_compute_reprocess_impact_allows_completed_parent_run():
    run = _run(status="COMPLETED")
    doc = _doc(active_run_id=run.id)
    start_block = _block("text_extract")
    start_block.id = uuid4()
    db = _impact_db(run)

    impact = await compute_reprocess_impact(db, doc, start_block)

    assert impact.parent_run is run


@pytest.mark.asyncio
async def test_compute_reprocess_impact_still_blocks_running_parent_run():
    run = _run(status="RUNNING")
    doc = _doc(active_run_id=run.id)
    start_block = _block("text_extract")
    start_block.id = uuid4()
    db = _impact_db(run)

    with pytest.raises(ReprocessError):
        await compute_reprocess_impact(db, doc, start_block)


@pytest.mark.asyncio
async def test_compute_reprocess_impact_accepts_a_paused_parent_only_when_asked():
    run = _run(status="WAITING_REVIEW")
    doc = _doc(active_run_id=run.id)
    start_block = _block("pii_detect")
    start_block.id = uuid4()

    with pytest.raises(ReprocessError):
        await compute_reprocess_impact(_impact_db(run), doc, start_block)
    impact = await compute_reprocess_impact(_impact_db(run), doc, start_block, allow_paused=True)

    assert impact.parent_run is run


@pytest.mark.asyncio
async def test_superseding_a_paused_run_cancels_it_and_starts_from_the_block():
    """민감정보 결정 반영(services/pii_decision.py): 검토 대기에 멈춘 실행을 대신할 새 실행을 만들고,
    멈춘 실행은 이어 가지 않으므로 취소로 닫는다."""
    paused = _run(status="WAITING_REVIEW")
    paused.skip_review = False
    paused.collection_id = uuid4()
    doc = _doc(active_run_id=paused.id)
    start_block = _block("pii_detect")
    start_block.id = uuid4()
    impact = ReprocessImpact(parent_run=paused, upstream_blocks=[], parent_steps_by_block={}, impact={})
    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=paused)

    with patch("app.services.reprocess_service.compute_reprocess_impact", AsyncMock(return_value=impact)) as compute, \
         patch("app.services.reprocess_service._workflow_misfit", AsyncMock(return_value=None)), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=1)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step") as step:
        new_run = await start_partial_reprocess(db, doc, start_block, "반영", supersede_review=True)

    assert compute.await_args.kwargs["allow_paused"] is True
    assert paused.status == "CANCELLED" and paused.completed_at is not None
    assert doc.active_run_id == new_run.id and doc.status == "MASKING"
    step.apply_async.assert_called_once()


@pytest.mark.asyncio
async def test_start_partial_reprocess_carries_over_parent_skip_review():
    """새 run이 WorkflowRun.skip_review 컬럼 기본값(False)으로 조용히 되돌아가면
    "검토 없이 자동 진행"으로 업로드된 문서가 재처리할 때마다 예상 밖으로
    WAITING_REVIEW에 멈춘다 — 2026-07-27 test_data 15건 E2E 검증 중 실제로
    재현되어 발견한 회귀."""
    run = _run(status="COMPLETED")
    run.skip_review = True
    run.collection_id = uuid4()
    doc = _doc(active_run_id=run.id)
    start_block = _block("text_extract")
    start_block.id = uuid4()

    impact = ReprocessImpact(
        parent_run=run, upstream_blocks=[], parent_steps_by_block={}, impact={},
    )
    db = AsyncMock()
    db.add = MagicMock()

    with patch(
        "app.services.reprocess_service.compute_reprocess_impact",
        AsyncMock(return_value=impact),
    ), patch(
        "app.services.reprocess_service.current_dictionary_version",
        AsyncMock(return_value=1),
    ):
        await start_partial_reprocess(db, doc, start_block, reason=None)

    new_run = db.add.call_args[0][0]
    assert new_run.skip_review is True


@pytest.mark.asyncio
async def test_start_partial_reprocess_sets_analyzing_status_for_unmapped_block_type():
    # run_workflow_step's _update_document_status only moves doc.status for
    # block types listed in _STATUS_FOR_BLOCK_TYPE — analysis-tier blocks
    # (classify/extract_entities/extract_keywords/summarize) aren't in that
    # map, so without this, doc.status would stay on whatever terminal value
    # (FAILED/INDEXED) it had before the reprocess for the block's entire
    # run, hiding it from any "처리중" count keyed off status (동일 부류의
    # 버그를 대시보드 처리중 집계에서 이미 한 번 발견함, 2026-08-03 실측 —
    # classify로 재시작한 문서가 처리 중에도 FAILED로 보임).
    run = _run(status="FAILED")
    doc = _doc(active_run_id=run.id)
    doc.status = "FAILED"
    start_block = _block("classify")
    start_block.id = uuid4()

    impact = ReprocessImpact(
        parent_run=run, upstream_blocks=[], parent_steps_by_block={}, impact={},
    )
    db = AsyncMock()
    db.add = MagicMock()

    with patch(
        "app.services.reprocess_service.compute_reprocess_impact",
        AsyncMock(return_value=impact),
    ), patch(
        "app.services.reprocess_service.current_dictionary_version",
        AsyncMock(return_value=1),
    ):
        await start_partial_reprocess(db, doc, start_block, reason=None)

    assert doc.status == "ANALYZING"


@pytest.mark.asyncio
async def test_start_partial_reprocess_uses_mapped_status_for_preprocess_block_type():
    run = _run(status="FAILED")
    doc = _doc(active_run_id=run.id)
    doc.status = "FAILED"
    start_block = _block("text_extract")
    start_block.id = uuid4()

    impact = ReprocessImpact(
        parent_run=run, upstream_blocks=[], parent_steps_by_block={}, impact={},
    )
    db = AsyncMock()
    db.add = MagicMock()

    with patch(
        "app.services.reprocess_service.compute_reprocess_impact",
        AsyncMock(return_value=impact),
    ), patch(
        "app.services.reprocess_service.current_dictionary_version",
        AsyncMock(return_value=1),
    ):
        await start_partial_reprocess(db, doc, start_block, reason=None)

    assert doc.status == "PARSING"


# ── 최신 게시 버전으로 재처리 ────────────────────────────────────────────────
# 부분 재처리는 parent_run.version_id 를 그대로 물려받아, 워크플로우를 새로 게시해도
# 재처리에는 반영되지 않는다(2026-10-12 text_extract.engine=docling 게시 후 재처리해도
# 레거시로 처리됨). 이 경로는 문서의 워크플로우 최신 게시 버전으로 처음부터 새로 실행한다.
from app.services.reprocess_service import start_reprocess_on_latest_version  # noqa: E402


def _version(version_id=None):
    version = MagicMock()
    version.id = version_id or uuid4()
    return version


def _entry_db(entry_blocks):
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.all.return_value = entry_blocks
    db.scalars = AsyncMock(side_effect=[result, MagicMock(all=MagicMock(return_value=[]))])
    return db


@pytest.mark.asyncio
async def test_latest_version_reprocess_creates_run_on_new_version_not_parent_version():
    parent = _run(status="COMPLETED")
    parent.version_id = uuid4()
    parent.skip_review = True
    parent.collection_id = uuid4()
    doc = _doc(active_run_id=parent.id)
    new_version = _version()
    entry = _block("file_validate")
    entry.id = uuid4()
    db = _entry_db([entry])

    with patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=None)), \
         patch("app.services.reprocess_service.resolve_latest_version", AsyncMock(return_value=new_version)), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=3)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step") as step:
        db.get = AsyncMock(return_value=parent)
        run = await start_reprocess_on_latest_version(db, doc, reason="엔진 변경")

    assert run.version_id == new_version.id
    assert run.version_id != parent.version_id
    assert run.trigger == "REPROCESS"
    assert run.parent_run_id == parent.id
    assert run.skip_review is True
    assert doc.active_run_id == run.id
    assert run.impact["changeType"] == "VERSION_UPGRADE"
    assert run.impact["fullReprocessingRequired"] is True
    step.apply_async.assert_called_once()


@pytest.mark.asyncio
async def test_latest_version_reprocess_blocks_while_parent_run_is_running():
    parent = _run(status="RUNNING")
    doc = _doc(active_run_id=parent.id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=parent)

    with pytest.raises(ReprocessError):
        await start_reprocess_on_latest_version(db, doc, reason=None)


@pytest.mark.asyncio
async def test_latest_version_reprocess_is_allowed_after_a_cancelled_run():
    # 취소한 실행이 문서의 최신 실행으로 남으면 예전에는 다시 처리할 방법이 없었다(2026-11-13).
    # 처음부터 새로 처리하는 경로는 이전 단계를 복사하지 않으므로 취소된 실행도 끝난 것으로 본다.
    parent = _run(status="CANCELLED")
    parent.version_id = uuid4()
    parent.skip_review = False
    parent.collection_id = uuid4()
    doc = _doc(active_run_id=parent.id)
    entry = _block("file_validate")
    entry.id = uuid4()
    db = _entry_db([entry])

    with patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=None)), \
         patch("app.services.reprocess_service.resolve_latest_version", AsyncMock(return_value=_version())), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=3)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step") as step:
        db.get = AsyncMock(return_value=parent)
        run = await start_reprocess_on_latest_version(db, doc, reason=None)

    assert run.parent_run_id == parent.id
    step.apply_async.assert_called_once()


@pytest.mark.asyncio
async def test_latest_version_reprocess_requires_a_previous_run():
    with pytest.raises(ReprocessError):
        await start_reprocess_on_latest_version(AsyncMock(), _doc(active_run_id=None), reason=None)


@pytest.mark.asyncio
async def test_latest_version_reprocess_sets_status_of_entry_block():
    parent = _run(status="FAILED")
    parent.version_id = uuid4()
    parent.skip_review = False
    parent.collection_id = None
    doc = _doc(active_run_id=parent.id)
    doc.status = "FAILED"
    entry = _block("file_validate")
    entry.id = uuid4()
    db = _entry_db([entry])
    db.get = AsyncMock(return_value=parent)

    with patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=None)), \
         patch("app.services.reprocess_service.resolve_latest_version", AsyncMock(return_value=_version())), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=1)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step"):
        await start_reprocess_on_latest_version(db, doc, reason=None)

    assert doc.status != "FAILED"


@pytest.mark.asyncio
async def test_latest_version_reprocess_resolves_workflow_from_preprocess_run_not_analysis_run():
    """컬렉션에 기본 분석 워크플로우가 있으면 문서의 active run 은 AUTO_ANALYSIS run 이다.
    그 run 의 워크플로우로 최신 버전을 찾으면 전처리가 아니라 분석 워크플로우가 재실행된다."""
    analysis_run = _run(status="COMPLETED")
    analysis_run.version_id = uuid4()
    analysis_run.skip_review = False
    analysis_run.collection_id = None
    preprocess_run = _run(status="COMPLETED")
    preprocess_run.version_id = uuid4()
    doc = _doc(active_run_id=analysis_run.id)
    entry = _block("file_validate")
    entry.id = uuid4()
    db = _entry_db([entry])
    db.get = AsyncMock(return_value=analysis_run)
    resolve = AsyncMock(return_value=_version())

    with patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=preprocess_run)), \
         patch("app.services.reprocess_service.resolve_latest_version", resolve), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=1)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step"):
        await start_reprocess_on_latest_version(db, doc, reason=None)

    resolve.assert_awaited_once_with(db, preprocess_run)


@pytest.mark.asyncio
async def test_latest_version_reprocess_keeps_skip_review_of_the_preprocess_run():
    """분석 run(skip_review 기본값 False)이 active 여도 '검토 없이 진행'은 전처리 run 에서 물려받는다.
    예전에는 분석 run 의 값을 물려받아 재처리한 문서가 검토 대기로 멈췄다(NS-AM, 2026-11-20)."""
    analysis_run = _run(status="COMPLETED")
    analysis_run.version_id = uuid4()
    analysis_run.skip_review = False
    analysis_run.collection_id = None
    preprocess_run = _run(status="COMPLETED")
    preprocess_run.version_id = uuid4()
    preprocess_run.skip_review = True
    doc = _doc(active_run_id=analysis_run.id)
    entry = _block("file_validate")
    entry.id = uuid4()
    db = _entry_db([entry])
    db.get = AsyncMock(return_value=analysis_run)

    with patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=preprocess_run)), \
         patch("app.services.reprocess_service.resolve_latest_version", AsyncMock(return_value=_version())), \
         patch("app.services.reprocess_service.current_dictionary_version", AsyncMock(return_value=1)), \
         patch("app.pipeline.tasks.workflow.run_workflow_step"):
        run = await start_reprocess_on_latest_version(db, doc, reason=None)

    assert run.skip_review is True


# ── 분석 run 이 active 인 문서에서 전처리 블록부터 재처리 ──────────────────────────
# 컬렉션에 기본 분석 워크플로우가 있으면 active run 은 AUTO_ANALYSIS run 이라, 전처리 블록
# (file_validate, quality_check 등)은 그 run 의 워크플로우에 없어 재처리가 409 로 막혔다.
from app.services.reprocess_service import resolve_reprocess_parent  # noqa: E402


@pytest.mark.asyncio
async def test_resolve_reprocess_parent_uses_active_run_when_block_is_in_its_workflow():
    active = _run(status="COMPLETED")
    active.version_id = uuid4()
    doc = _doc(active_run_id=active.id)
    block = _block("classify")
    db = AsyncMock()
    db.get = AsyncMock(return_value=active)

    with patch("app.services.reprocess_service.resolve_start_block", AsyncMock(return_value=block)) as resolve, \
         patch("app.services.reprocess_service.find_preprocess_run", AsyncMock()) as find:
        parent, start_block = await resolve_reprocess_parent(db, doc, "classify", None)

    assert parent is active and start_block is block
    find.assert_not_awaited()
    resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_reprocess_parent_falls_back_to_preprocess_run_for_preprocess_blocks():
    active = _run(status="COMPLETED")
    active.version_id = uuid4()
    preprocess = _run(status="COMPLETED")
    preprocess.version_id = uuid4()
    doc = _doc(active_run_id=active.id)
    block = _block("quality_check")
    db = AsyncMock()
    db.get = AsyncMock(return_value=active)

    async def fake_resolve(_db, version_id, block_type, instance_id):
        if version_id == active.version_id:
            raise ReprocessError("'quality_check' 타입의 블록이 이 워크플로우에 없습니다.")
        return block

    with patch("app.services.reprocess_service.resolve_start_block", side_effect=fake_resolve), \
         patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=preprocess)):
        parent, start_block = await resolve_reprocess_parent(db, doc, "quality_check", None)

    assert parent is preprocess and start_block is block


@pytest.mark.asyncio
async def test_resolve_reprocess_parent_raises_original_error_when_block_is_nowhere():
    active = _run(status="COMPLETED")
    active.version_id = uuid4()
    doc = _doc(active_run_id=active.id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=active)

    with patch("app.services.reprocess_service.resolve_start_block",
               AsyncMock(side_effect=ReprocessError("없는 블록"))), \
         patch("app.services.reprocess_service.find_preprocess_run", AsyncMock(return_value=None)):
        with pytest.raises(ReprocessError, match="없는 블록"):
            await resolve_reprocess_parent(db, doc, "nope", None)


@pytest.mark.asyncio
async def test_partial_reprocess_with_explicit_parent_blocks_while_active_run_is_still_running():
    active = _run(status="RUNNING")  # 분석 run 이 아직 도는 중
    preprocess = _run(status="COMPLETED")
    doc = _doc(active_run_id=active.id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=active)
    block = _block("quality_check")
    block.id = uuid4()

    with pytest.raises(ReprocessError):
        await compute_reprocess_impact(db, doc, block, parent_run=preprocess)
