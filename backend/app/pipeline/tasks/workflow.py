"""DAG executor for user-defined workflows (app/db/models/workflow.py).

Unlike the fixed document pipeline (tasks/pipeline.py, a static Celery
chain()), a workflow graph can branch (조건분기) and merge (병합), so it is
walked one block at a time: each completed block resolves its own outgoing
WorkflowEdges and enqueues whatever comes next, rather than being composed
into one static chain up front.
"""
import json
import logging
from datetime import datetime
from uuid import uuid4

from app.pipeline.block_timeouts import DEFAULT_TIMEOUT_SECONDS, default_block_timeout_seconds
from app.pipeline.blocks.base import BlockContext, BlockExecutionError
from app.pipeline.blocks.registry import BLOCK_REGISTRY
from app.pipeline.celery_app import celery_app
from app.pipeline.tasks.support.workflow_support import (  # noqa: F401  (옮긴 이름을 다시 내보내 기존 import·patch 경로를 유지한다)
    _ARTIFACT_INLINE_THRESHOLD_BYTES,
    _STATUS_FOR_BLOCK_TYPE,
    _GPU_BLOCK_TYPES,
    step_queue_for_block,
    _evaluate_condition,
    _same_value,
    _serialize,
    _hash_bytes,
    _forget_summary_index,
    _DICTIONARY_BLOCK_TYPES,
    _REVIEW_GATED_BLOCK_TYPES,
    _CACHE_SAFE_BLOCK_TYPES,
    _compute_cache_key,
    _update_document_status,
    _HANGUL_RE,
    _KNOWN_ERROR_PATTERNS,
    _localize_error_message,
    _LIVE_RUN_STATUSES,
    _fail_document,
    STANDARD_ANALYSIS_WORKFLOW_ID,
    _document_analysis_version,
    _resolve_analysis_version,
)

logger = logging.getLogger(__name__)


def _store_step_output(run_id: str, step, output: dict) -> dict:
    """Inlines `output` on `step` when small, or offloads it to the MinIO
    artifacts bucket and stores a reference (통합 설계서 §2.3). Returns the
    fully-resolved output dict (never the reduced summary) so callers can use
    it for edge-condition evaluation without caring which path was taken."""
    from app.core.config import settings
    from app.services.storage import storage_service

    data = _serialize(output)
    step.output_hash = _hash_bytes(data)
    if len(data) <= _ARTIFACT_INLINE_THRESHOLD_BYTES:
        step.output = output
        step.artifact_key = None
    else:
        key = f"runs/{run_id}/{step.id}/output.json"
        storage_service.upload_file(settings.minio_bucket_artifacts, key, data, "application/json")
        step.artifact_key = key
        step.output = {"artifact": key, "output_hash": step.output_hash, "_artifact_only": True}
    return output


def _resolve_output(output: dict | None) -> dict:
    """Loads an `_artifact_only`-marked step output back from MinIO; passes
    through inline outputs unchanged. Blocks never see the reduced form."""
    from app.core.config import settings
    from app.services.storage import storage_service

    if not output:
        return {}
    if output.get("_artifact_only") and output.get("artifact"):
        return json.loads(storage_service.download_file(settings.minio_bucket_artifacts, output["artifact"]))
    return output


def _find_paused_step(db, run_id: str) -> "WorkflowRunStep | None":
    """Finds the step a WAITING_REVIEW run halted at — the run stops
    _advance() the instant a block requests review, so exactly one COMPLETED
    step exists whose taken outgoing edges point at blocks with no step row
    yet (every other completed step already had _advance() run for it,
    which always creates a step row for each taken edge's target).

    Defect 14: 타입 힌트 추가."""
    from app.db.models.workflow import WorkflowEdge
    from app.db.models.workflow_run import WorkflowRunStep

    all_steps = db.query(WorkflowRunStep).filter(WorkflowRunStep.run_id == run_id).all()
    existing_targets = {str(s.block_instance_id) for s in all_steps}
    for step in all_steps:
        if step.status != "COMPLETED":
            continue
        outgoing = db.query(WorkflowEdge).filter(
            WorkflowEdge.from_block_id == step.block_instance_id
        ).all()
        taken = [e for e in outgoing if _evaluate_condition(e.condition, _resolve_output(step.output))]
        if taken and all(str(e.to_block_id) not in existing_targets for e in taken):
            return step
    return None


@celery_app.task(name="tasks.run_workflow_step", queue="normal", bind=True, max_retries=3)
def run_workflow_step(self, run_id: str, block_instance_id: str) -> dict:
    from app.db.models.block_execution_cache import BlockExecutionCache
    from app.db.models.document import Document
    from app.db.models.workflow import WorkflowBlockInstance, WorkflowEdge
    from app.db.models.workflow_run import WorkflowRun, WorkflowRunStep
    from app.db.session import get_sync_db

    db = get_sync_db()
    block = None
    try:
        run = db.get(WorkflowRun, run_id)
        block = db.get(WorkflowBlockInstance, block_instance_id)
        if run is None or block is None:
            return {"status": "NOT_FOUND"}

        # 이미 FAILED/CANCELLED인 run은 더 이상 step을 실행하지 않는다
        # (Defect 4: 단말 상태 확인).
        if run.status in ("FAILED", "CANCELLED"):
            return {"status": "SKIPPED"}

        if run.status == "QUEUED":
            run.status = "RUNNING"
            run.started_at = datetime.utcnow()
            db.commit()

        step = db.query(WorkflowRunStep).filter(
            WorkflowRunStep.run_id == run_id,
            WorkflowRunStep.block_instance_id == block_instance_id,
        ).first()
        if step is None:
            step = WorkflowRunStep(run_id=run_id, block_instance_id=block_instance_id, status="PENDING")
            db.add(step)
            db.commit()
            db.refresh(step)
        elif step.status in ("COMPLETED", "FAILED"):
            # 브로커 재전송(예: 워커 재시작 중 visibility-timeout 재전달)으로
            # 이미 끝난 step에 중복 실행이 들어오면, 아래 step.started_at 갱신이
            # 이미 커밋된 completed_at보다 뒤로 밀려 음수 처리시간을 만든다
            # (처리현황 블록별 평균시간에서 확인, 2026-07-30). 이미 종결된
            # step은 재실행하지 않고 그대로 반환한다.
            #
            # 이 경로는 non-merge fan-in 중복 디스패치의 "늦게 도착한 쪽"이
            # 도달하는 지점이기도 하다 — 그 늦은 쪽이 run 전체를 완료로 확정
            # 짓는 마지막 기회일 수 있으므로(다른 모든 step은 이미 COMPLETED),
            # 여기서도 완료 여부를 재확인한다(2026-08-03 실측 회귀).
            if run is not None:
                _maybe_complete_run(db, run_id)
            return {"status": step.status, "output": _resolve_output(step.output)}

        _update_document_status(db, run, block.block_type)

        incoming_edges = db.query(WorkflowEdge).filter(
            WorkflowEdge.to_block_id == block_instance_id
        ).all()
        upstream_steps = db.query(WorkflowRunStep).filter(
            WorkflowRunStep.run_id == run_id,
            WorkflowRunStep.block_instance_id.in_([e.from_block_id for e in incoming_edges]),
        ).all()
        upstream_outputs = {
            str(s.block_instance_id): _resolve_output(s.output) for s in upstream_steps
        }

        step.status = "RUNNING"
        step.started_at = datetime.utcnow()
        step.input_hash = _hash_bytes(_serialize(upstream_outputs))
        db.commit()

        block_cls = BLOCK_REGISTRY[block.block_type]
        block_instance = block_cls()
        cache_document = db.get(Document, run.document_id) if run.document_id else None
        cache_key = _compute_cache_key(
            str(run.document_id) if run.document_id else None,
            step.input_hash, block.block_type, block_instance.block_version, block.config or {},
            dictionary_version=run.dictionary_version,
            skip_review=bool(run.skip_review),
            file_hash=cache_document.file_hash if cache_document is not None else None,
        )
        cache_entry = (
            db.get(BlockExecutionCache, cache_key)
            if block.block_type in _CACHE_SAFE_BLOCK_TYPES else None
        )

        if cache_entry is not None:
            resolved_output = _resolve_output(cache_entry.output_summary)
            step.output = cache_entry.output_summary
            step.output_hash = _hash_bytes(_serialize(resolved_output))
            step.artifact_key = (cache_entry.output_summary or {}).get("artifact")
            step.cached = True
            step.status = "COMPLETED"
            step.completed_at = datetime.utcnow()
            cache_entry.hit_count = (cache_entry.hit_count or 0) + 1
            cache_entry.last_hit_at = datetime.utcnow()
            db.commit()
            requires_review = cache_entry.requires_review
        else:
            result = block_instance.run(BlockContext(
                run_id=run_id,
                block_instance_id=block_instance_id,
                step_id=str(step.id),
                upstream_outputs=upstream_outputs,
                config=block.config or {},
                skip_review=bool(run.skip_review),
                document_id=str(run.document_id) if run.document_id else None,
                collection_id=str(run.collection_id) if run.collection_id else None,
            ))

            resolved_output = result.output
            step.status = "COMPLETED"
            step.warnings = result.warnings or None
            step.metrics = result.metrics or None
            step.completed_at = datetime.utcnow()
            _store_step_output(run_id, step, result.output)
            db.commit()

            if block.block_type in _CACHE_SAFE_BLOCK_TYPES:
                db.add(BlockExecutionCache(
                    cache_key=cache_key,
                    artifact_key=step.artifact_key or "",
                    output_summary=step.output,
                    created_at=datetime.utcnow(),
                    hit_count=0,
                    requires_review=result.requires_review,
                ))
                db.commit()
            requires_review = result.requires_review

        # cache_entry 경로에서도 반드시 확인해야 한다 — 이전에는 cache-hit일 때
        # requires_review를 전혀 확인하지 않고 무조건 _advance()로 넘어가 검토
        # 게이트를 우회하는 버그가 있었다. 재실행했을 때 rag_store까지 진행되어
        # 미승인 상태로 임베딩될 수 있다.
        if requires_review:
            run.status = "WAITING_REVIEW"
            if run.document_id:
                doc = db.get(Document, run.document_id)
                if doc is not None:
                    doc.status = "WAITING_REVIEW"
                    from app.services.notifications import notify_review_waiting

                    notify_review_waiting(db, doc)
            db.commit()
            return {"status": "WAITING_REVIEW", "output": resolved_output}

        _advance(db, run_id, block, resolved_output)
        return {"status": "COMPLETED", "output": resolved_output}

    except BlockExecutionError as exc:
        # Defect 2: PendingRollbackError 방지를 위해 먼저 rollback 수행
        db.rollback()
        step = db.query(WorkflowRunStep).filter(
            WorkflowRunStep.run_id == run_id,
            WorkflowRunStep.block_instance_id == block_instance_id,
        ).first()
        retry_count = int((block.config or {}).get("retryCount", 2)) if block is not None else 2
        if step is not None:
            step.error_code = exc.error_code
            # Defect 7: retry 중에는 completed_at을 설정하지 않음 — status가 여전히 RUNNING이어야 함
            if exc.permanent or self.request.retries >= retry_count:
                step.completed_at = datetime.utcnow()
        if not exc.permanent and self.request.retries < retry_count:
            db.commit()
            raise self.retry(exc=exc, max_retries=retry_count)
        if step is not None:
            step.status = "FAILED"
            step.error_message = _localize_error_message(exc)[:500]
        run = db.get(WorkflowRun, run_id)
        if run is not None:
            run.status = "FAILED"
            run.error_message = _localize_error_message(exc)[:500]
            run.completed_at = datetime.utcnow()
            _fail_document(db, run, _localize_error_message(exc))
        db.commit()
        raise

    except Exception as exc:
        # Defect 2: PendingRollbackError 방지를 위해 먼저 rollback 수행
        db.rollback()
        step = db.query(WorkflowRunStep).filter(
            WorkflowRunStep.run_id == run_id,
            WorkflowRunStep.block_instance_id == block_instance_id,
        ).first()
        if step is not None:
            step.status = "FAILED"
            step.error_message = _localize_error_message(exc)[:500]
            step.completed_at = datetime.utcnow()
        run = db.get(WorkflowRun, run_id)
        if run is not None:
            run.status = "FAILED"
            run.error_message = _localize_error_message(exc)[:500]
            run.completed_at = datetime.utcnow()
            _fail_document(db, run, _localize_error_message(exc))
        db.commit()
        raise

    finally:
        # Defect 1: 연결 풀 누수 방지 — 모든 경로에서 db 세션 반환
        db.close()


def _maybe_trigger_analysis(db, run) -> None:
    """A PREPROCESS run that just completed kicks off an ANALYSIS workflow
    automatically against the same document: the collection's default analysis
    workflow (컬렉션 생성/수정 시 지정한 기본 분석 워크플로우), or the system
    standard analysis workflow when none is set (_resolve_analysis_version). Guarded to only fire off a
    PREPROCESS run's completion so an ANALYSIS run's own completion can never
    recursively trigger another analysis run."""
    from app.db.models.document import Document
    from app.db.models.workflow import WorkflowDefinition, WorkflowVersion

    if not run.document_id:
        return
    version = db.get(WorkflowVersion, run.version_id)
    workflow = db.get(WorkflowDefinition, version.workflow_id) if version else None
    if workflow is None or workflow.kind != "PREPROCESS":
        return

    document = db.get(Document, run.document_id)
    if document is None:
        return
    start_auto_analysis(db, document, dictionary_version=run.dictionary_version)


def start_auto_analysis(db, document, dictionary_version=None) -> None:
    """문서를 컬렉션의 기본 분석 워크플로우(없으면 시스템 표준 분석 워크플로우)로 분석하는 AUTO_ANALYSIS 실행을
    만들고 시작한다. 전처리 실행이 끝났을 때(_maybe_trigger_analysis)와, 워크플로우 밖의 레거시 처리
    (process.continue_processing: 컬렉션의 청크와 임베딩만 다시 만들기, 검토 대기 문서 진행, 버전 복원)가
    끝났을 때 함께 쓴다. 예전에는 레거시 처리가 요약, 메타데이터 작업을 직접 보내 사용자 워크플로우를
    따르지 않았다(2026-11-20)."""
    from app.db.models.collection import Collection
    from app.db.models.workflow import WorkflowBlockInstance, WorkflowEdge
    from app.db.models.workflow_run import WorkflowRun
    from app.pipeline.analysis_outputs import SUMMARY, analysis_outputs, clear_unproduced_fields

    collection = db.get(Collection, document.collection_id) if document.collection_id else None
    analysis_version = _resolve_analysis_version(db, collection, document)
    if analysis_version is None:
        return

    analysis_run = WorkflowRun(
        id=uuid4(),
        version_id=analysis_version.id, document_id=document.id,
        collection_id=collection.id if collection is not None else None,
        status="QUEUED", trigger="AUTO_ANALYSIS", dictionary_version=dictionary_version,
    )
    db.add(analysis_run)
    blocks = db.query(WorkflowBlockInstance).filter(
        WorkflowBlockInstance.version_id == analysis_version.id
    ).all()
    # 사용자 워크플로우를 그대로 따른다(2026-11-20). 만들지 않는 요약, 태그, 분류는 예전 실행이 남긴 값을 비운다
    cleared = clear_unproduced_fields(document, analysis_outputs((b.block_type, b.config) for b in blocks))
    # documents.active_run_id ↔ workflow_runs.document_id 는 외래키가 순환이라, run을
    # 먼저 DB에 내보내지 않으면 작업 단위가 documents UPDATE를 workflow_runs INSERT보다
    # 앞세워 fk_documents_active_run_id 위반이 난다(컬렉션에 기본 분석 워크플로우를
    # 지정한 업로드 15건 중 12건이 이 경로로 FAILED). reprocess_service와 같은 순서.
    db.flush()
    # Analysis block types (classify/extract_entities/.../summarize) aren't in
    # _STATUS_FOR_BLOCK_TYPE, so nothing else would move the document off its
    # stale "INDEXED" label for the run's whole duration. The run's
    # own completion path (_advance's terminal-block branch, above) already
    # sets doc.status back to "INDEXED" unconditionally when it finishes.
    document.status = "ANALYZING"
    # doc.active_run_id는 항상 "이 문서의 최신 run"을 가리켜야 한다
    # (reprocess_service.start_partial_reprocess도 동일 불변식을 명시적으로
    # 유지함). 이걸 빼먹으면 active_run_id가 이미 COMPLETED된 이전 PREPROCESS
    # run을 계속 가리켜, 이 analysis run이 멈추거나 실패해도 재처리/정체감지가
    # 전부 엉뚱한(이미 끝난) run을 보게 된다(2026-08-03 실측 — 문서
    # 17c08458.../92f34f36.../3bf3c8d4... 전부 이 경로로 확인).
    document.active_run_id = analysis_run.id
    db.commit()
    db.refresh(analysis_run)
    if SUMMARY in cleared:
        _forget_summary_index(str(document.id))

    edges = db.query(WorkflowEdge).filter(WorkflowEdge.version_id == analysis_version.id).all()
    has_incoming = {e.to_block_id for e in edges}
    entry_blocks = [b for b in blocks if b.id not in has_incoming]
    for block in entry_blocks:
        # 300s 기본값은 Docling+cloud-VLM-OCR 에스컬레이션(2026-07-29 도입) 이후
        # 표/이미지 밀도가 높은 PDF의 text_extract에서 반복적으로 초과됐다.
        # celery의 hard time_limit 초과는 SIGKILL이라 step.status="RUNNING"
        # 커밋 이후 어떤 예외 핸들러도 못 돌고 그대로 영구 정지한다(2026-07-29
        # 배치 24건 중 24건이 이 경로로 멈춘 것을 로그로 확인).
        timeout_seconds = (block.config or {}).get("timeoutSeconds", default_block_timeout_seconds(block.block_type))
        run_workflow_step.apply_async(
            args=[str(analysis_run.id), str(block.id)], time_limit=timeout_seconds,
            queue=step_queue_for_block(block),
        )


def _advance(
    db, run_id: str, block: "WorkflowBlockInstance | None", output: dict,
    only_targets: "set | None" = None,
) -> None:
    """Resolve `block`'s outgoing edges and enqueue whatever should run next,
    or complete the run if `block` was terminal.

    `only_targets`: 주어지면 그 대상 블록으로 가는 엣지만 처리한다. sweeper 의 재디스패치가
    유실된 가지만 다시 낼 때 쓴다 — 이미 처리된 엣지까지 다시 훑으면 merge 카운터가 중복
    증가해 merge 가 업스트림이 끝나기 전에 실행된다.

    Defect 14: 타입 힌트 추가."""
    from app.db.models.workflow import WorkflowBlockInstance, WorkflowEdge
    from app.db.models.workflow_run import WorkflowRun, WorkflowRunStep

    if block is None:
        return

    run = db.get(WorkflowRun, run_id)

    # Defect 4: 단말 상태인 run은 더 진행하지 않음
    if run is not None and run.status in ("FAILED", "CANCELLED"):
        return

    timeout_overrides = (run.timeout_overrides or {}) if run else {}

    outgoing = db.query(WorkflowEdge).filter(WorkflowEdge.from_block_id == block.id).all()
    taken_edges = [
        e for e in outgoing
        if _evaluate_condition(e.condition, output)
        and (only_targets is None or e.to_block_id in only_targets)
    ]

    for edge in taken_edges:
        target = db.get(WorkflowBlockInstance, edge.to_block_id)
        # Defect 4: target이 None이 아닌지 확인 (타입 힌트로도 보강 필요)
        if target is None:
            continue
        timeout_seconds = timeout_overrides.get(target.block_type) or (target.config or {}).get("timeoutSeconds", default_block_timeout_seconds(target.block_type))
        if target.block_type == "merge":
            incoming_to_target = db.query(WorkflowEdge).filter(
                WorkflowEdge.to_block_id == target.id
            ).count()
            # Defect 5: 두 업스트림이 동시에 도착해도 step 행은 (run_id,
            # block_instance_id) 유니크 제약 + ON CONFLICT DO NOTHING으로 한 번만
            # 만들어지고, 카운터는 원자적 UPDATE ... RETURNING으로 정확히 한 번씩
            # 증가한다. 마지막 업스트림만 incoming_to_target에 도달해 dispatch한다.
            from sqlalchemy import update
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            db.execute(
                pg_insert(WorkflowRunStep)
                .values(
                    id=uuid4(), run_id=run_id, block_instance_id=target.id,
                    status="PENDING", completed_incoming_edges=0,
                    created_at=datetime.utcnow(),
                )
                .on_conflict_do_nothing(
                    constraint="uq_workflow_run_steps_run_id_block_instance_id"
                )
            )
            updated_count = db.execute(
                update(WorkflowRunStep)
                .where(
                    WorkflowRunStep.run_id == run_id,
                    WorkflowRunStep.block_instance_id == target.id,
                )
                .values(completed_incoming_edges=WorkflowRunStep.completed_incoming_edges + 1)
                .returning(WorkflowRunStep.completed_incoming_edges)
            ).scalar()
            db.commit()

            # 업데이트된 값을 확인해서 dispatch 결정
            if updated_count is not None and updated_count >= incoming_to_target:
                run_workflow_step.apply_async(
                    args=[run_id, str(target.id)], time_limit=timeout_seconds,
                    queue=step_queue_for_block(target),
                )
        else:
            run_workflow_step.apply_async(
                args=[run_id, str(target.id)], time_limit=timeout_seconds,
                queue=step_queue_for_block(target),
            )

    if not taken_edges:
        # Terminal block for this branch — check whether the whole run is done.
        _maybe_complete_run(db, run_id)


def _maybe_complete_run(db, run_id: str) -> None:
    """If no step in the run is still PENDING/RUNNING, marks the run COMPLETED.

    A block with multiple incoming edges that isn't a "merge" block type gets
    dispatched once per completed upstream edge (no fan-in dedup), so it can
    run twice concurrently. Both duplicate runs call _advance() on
    completion; whichever finishes LAST is the only one guaranteed to see
    every other step as done. But that last one may itself resolve to an
    already-COMPLETED downstream step (run_workflow_step's dedup early
    return, above) and never reach this check at all — leaving every step
    COMPLETED yet the run stuck in RUNNING forever (실측: 2026-08-03,
    documents 17c08458.../92f34f36..., AUTO_ANALYSIS runs whose summarize
    block fan-in duplicated). So this check must also run from that dedup
    early-return path, not just from a fresh _advance() call — see its call
    site in run_workflow_step."""
    from app.db.models.document import Document
    from app.db.models.workflow_run import WorkflowRun, WorkflowRunStep

    unfinished = db.query(WorkflowRunStep).filter(
        WorkflowRunStep.run_id == run_id,
        WorkflowRunStep.status.in_(["PENDING", "RUNNING"]),
    ).count()
    if unfinished != 0:
        return

    run = db.get(WorkflowRun, run_id)
    if run is None or run.status != "RUNNING":
        return

    # 조건부 UPDATE: 중복 디스패치된 스텝을 처리한 두 워커가 모두 RUNNING 으로 읽어도 상태 전이는
    # 한 번만 성공한다. 단순 대입이면 둘 다 _maybe_trigger_analysis 를 불러 AUTO_ANALYSIS run 이
    # 둘 생기고 나중 것이 active_run_id 를 덮어쓴다.
    from sqlalchemy import update

    completed_at = datetime.utcnow()
    claimed = db.execute(
        update(WorkflowRun)
        .where(WorkflowRun.id == run_id, WorkflowRun.status == "RUNNING")
        .values(status="COMPLETED", completed_at=completed_at)
    )
    if claimed.rowcount == 0:
        db.rollback()
        return
    # 선점한 행과 메모리 객체를 같은 값으로 맞춘다(아래 문서 갱신·분석 트리거가 이 객체를 쓴다).
    run.status = "COMPLETED"
    run.completed_at = completed_at
    if run.document_id:
        # rag_store normally sets Document.status="INDEXED" itself, but that
        # side effect is skipped whenever rag_store is served from
        # block_execution_cache instead of actually running (e.g. reprocessing
        # a document whose input is unchanged) — mirrors _fail_document's
        # unconditional terminal-status write on the failure side, so a run
        # that genuinely finishes always leaves the document in a consistent
        # terminal state regardless of which blocks were cache hits.
        #
        # The guard here must be "is this still the document's active run",
        # NOT "doc.status != FAILED" — a reprocess kicked off on a FAILED
        # document (batch-reprocess, partial reprocess) leaves doc.status
        # literally "FAILED" for the whole run if nothing else updates it in
        # the meantime (e.g. an analysis-tier start block with no
        # _STATUS_FOR_BLOCK_TYPE mapping). The old check treated that as "some
        # other path already marked this FAILED, don't overwrite it" and
        # refused to flip a genuinely successful reprocess back to INDEXED —
        # the document stayed stuck showing FAILED forever despite every step
        # completing (실측: 2026-08-03, documents 3bf3c8d4.../16e00066...).
        # Checking active_run_id instead only skips the flip for a truly
        # stale/superseded run finishing late after a newer one took over.
        doc = db.get(Document, run.document_id)
        if doc is not None and str(doc.active_run_id) == str(run.id):
            doc.status = "INDEXED"
            # 실패 후 재처리가 성공한 경우 이전 실패 사유가 INDEXED 문서에 남지 않게 지운다.
            doc.error_message = None
            doc.updated_at = datetime.utcnow()
    db.commit()
    if run.document_id and doc is not None and doc.status == "INDEXED":
        # rag_store가 캐시로 건너뛰어 승격을 못 한 경우를 여기서 맞춘다(멱등)
        from app.services.document_lifecycle import promote_on_indexed_sync

        promote_on_indexed_sync(db, doc)
    _maybe_trigger_analysis(db, run)


def _restore_review_status(db, run) -> None:
    """승인 API가 문서를 처리 대기(QUEUED)로 바꿔 둔 뒤 이어 갈 블록을 못 찾으면 검토 대기로 되돌린다."""
    from app.db.models.document import Document

    if not run.document_id:
        return
    doc = db.get(Document, run.document_id)
    if doc is not None and doc.status == "QUEUED":
        doc.status = "WAITING_REVIEW"
        db.commit()


@celery_app.task(name="tasks.resume_workflow_run", queue="normal", bind=True)
def resume_workflow_run(self, run_id: str) -> dict:
    """Resumes a WAITING_REVIEW run from the block it paused at (통합 설계서
    §7.4, case a/b — 승인/수정 후 승인). The API endpoint only validates
    permissions/state and enqueues this task; all DAG-walking happens here,
    in the same sync-session context `_advance`/`run_workflow_step` use."""
    from app.db.models.workflow import WorkflowBlockInstance
    from app.db.models.workflow_run import WorkflowRun
    from app.db.session import get_sync_db

    db = get_sync_db()
    try:
        run = db.get(WorkflowRun, run_id)
        if run is None or run.status != "WAITING_REVIEW":
            return {"status": "SKIPPED"}
        step = _find_paused_step(db, run_id)
        if step is None:
            _restore_review_status(db, run)
            return {"status": "NOT_FOUND"}
        block = db.get(WorkflowBlockInstance, step.block_instance_id)
        run.status = "RUNNING"
        db.commit()
        _advance(db, run_id, block, _resolve_output(step.output))
        return {"status": "RESUMED"}
    finally:
        db.close()


# 마지막 스텝 활동 이후 이 시간이 지나도 진행 중인 스텝이 없으면 다음 스텝 메시지가
# 유실된 것으로 본다. embed 큐는 concurrency=1이라 대기열이 수 분 쌓일 수 있어, 정상적인
# 대기를 유실로 오판하지 않도록 넉넉히 잡는다.
_ORPHAN_RUN_GRACE_SECONDS = 600


def _redispatch_orphaned_run(db, run) -> bool:
    """워커가 재시작/크래시하면 방금 끝난 스텝의 다음 스텝 메시지가 브로커에서 유실될 수
    있다(실측: worker-embed 재시작 후 요약만 끝난 분석 run 4건과 임베딩 중이던 문서가
    RUNNING에 영구히 멈춤). 이 경우 RUNNING 스텝이 없어 타임아웃 판정에 걸리지 않으므로,
    진행 중인 스텝이 없고 마지막 활동이 오래된 run은 완료된 스텝에서 다음 스텝을 다시 낸다.

    다음 스텝의 PENDING 행을 먼저 만들어 두므로(생성 시각이 곧 마지막 디스패치 시각이다) 같은
    run이 매 sweep마다 다시 디스패치되지 않는다. 재디스패치한 메시지까지 유실돼 PENDING만
    남은 경우(merge가 아닌 스텝)에도 그 시각이 유예시간을 넘기면 같은 스텝을 다시 낸다.
    RUNNING 스텝이 있으면 타임아웃 판정이 맡으므로 이 함수는 건너뛴다."""
    from app.db.models.workflow import WorkflowBlockInstance, WorkflowEdge
    from app.db.models.workflow_run import WorkflowRunStep
    from app.services.reprocess_service import _seconds_since
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    steps = db.query(WorkflowRunStep).filter(WorkflowRunStep.run_id == run.id).all()
    if not steps or any(s.status == "RUNNING" for s in steps):
        return False
    idle_seconds = min(
        _seconds_since(moment)
        for s in steps
        for moment in (s.completed_at, s.started_at, s.created_at)
        if moment is not None
    )
    if idle_seconds <= _ORPHAN_RUN_GRACE_SECONDS:
        return False

    stale_pending = []
    for step in steps:
        if step.status != "PENDING":
            continue
        block = db.get(WorkflowBlockInstance, step.block_instance_id)
        # merge의 PENDING은 다른 업스트림을 기다리는 정상 상태라 단독으로 다시 내지 않는다.
        if block is not None and block.block_type != "merge":
            stale_pending.append((step, block))

    existing_block_ids = {s.block_instance_id for s in steps}
    to_advance = []
    for step in steps:
        if step.status != "COMPLETED":
            continue
        block = db.get(WorkflowBlockInstance, step.block_instance_id)
        if block is None:
            continue
        output = _resolve_output(step.output)
        edges = db.query(WorkflowEdge).filter(WorkflowEdge.from_block_id == block.id).all()
        missing_targets = [
            e.to_block_id for e in edges
            if _evaluate_condition(e.condition, output) and e.to_block_id not in existing_block_ids
        ]
        if missing_targets:
            to_advance.append((block, output, missing_targets))
    if not to_advance and not stale_pending:
        # 이을 다음 스텝도, 다시 낼 스텝도 없다. 모든 스텝이 끝났는데 마지막 스텝 직후 워커가 죽어
        # 완료 처리(_maybe_complete_run)만 유실된 경우라면 run 을 완료로 닫는다. 진행 중인 스텝이
        # 남아 있으면 _maybe_complete_run 이 아무것도 하지 않는다.
        _maybe_complete_run(db, str(run.id))
        db.refresh(run)
        return run.status == "COMPLETED"

    for _block, _output, missing_targets in to_advance:
        for target_id in missing_targets:
            db.execute(
                pg_insert(WorkflowRunStep)
                .values(
                    id=uuid4(), run_id=run.id, block_instance_id=target_id,
                    status="PENDING", completed_incoming_edges=0, created_at=datetime.utcnow(),
                )
                .on_conflict_do_nothing(constraint="uq_workflow_run_steps_run_id_block_instance_id")
            )
    # PENDING 행의 created_at이 곧 마지막 디스패치 시각이다 — 다시 내기 전에 갱신해 두어야
    # 다음 sweep이 같은 스텝을 또 내지 않는다.
    for step, _block in stale_pending:
        step.created_at = datetime.utcnow()
    db.commit()

    for block, output, missing_targets in to_advance:
        _advance(db, str(run.id), block, output, only_targets=set(missing_targets))
    timeout_overrides = run.timeout_overrides or {}
    for _step, block in stale_pending:
        timeout_seconds = timeout_overrides.get(block.block_type) or (block.config or {}).get("timeoutSeconds", default_block_timeout_seconds(block.block_type))
        run_workflow_step.apply_async(
            args=[str(run.id), str(block.id)], time_limit=timeout_seconds,
            queue=step_queue_for_block(block),
        )
    return True


def _try_redispatch(db, run) -> bool:
    """run 하나의 재디스패치 실패(artifact 읽기 실패, 브로커 장애 등)가 같은 sweep 의 나머지 run
    정리를 막지 않도록 격리한다. 실패한 run 은 롤백하고 기록만 남겨, 다음 sweep 에서 다시 시도한다."""
    try:
        return _redispatch_orphaned_run(db, run)
    except Exception:  # noqa: BLE001 — 한 run 의 실패가 전체 sweep 을 중단시키면 안 된다
        db.rollback()
        logger.exception("고아 run 재디스패치 실패: run_id=%s", run.id)
        return False


@celery_app.task(name="tasks.sweep_stuck_workflow_runs", queue="normal")
def sweep_stuck_workflow_runs() -> dict:
    """Celery beat이 주기적으로 호출해, 아무도 문서 상세 페이지를 열어보지
    않아도 RUNNING에 멈춘 run을 스스로 정리한다.

    Celery hard time_limit 초과는 billiard가 워커 fork 프로세스를 SIGKILL로
    직접 죽여서 애플리케이션 코드가 절대 잡을 수 없다 — run/step이 RUNNING으로
    영구히 남는다. 이전에는 `reprocess_service.reconcile_stuck_run()`이
    GET /documents/{id} 호출 시점에만 지연을 감지했는데, 그 문서를 아무도
    열어보지 않으면 정리가 영영 일어나지 않는 문제가 있었다. 판정 로직은
    reconcile_stuck_run과 동일 — 그쪽은 API 요청 컨텍스트의 AsyncSession을
    쓰고 이쪽은 셀러리 워커의 동기 세션을 쓰기 때문에 별도 구현이지만,
    `_TIMEOUT_GRACE_SECONDS`(유예시간)는 reprocess_service에서 그대로
    가져와 두 경로의 판정 기준이 어긋나지 않게 한다."""
    from app.db.models.workflow import WorkflowBlockInstance
    from app.db.models.workflow_run import WorkflowRun, WorkflowRunStep
    from app.db.session import get_sync_db
    from app.services.reprocess_service import _TIMEOUT_GRACE_SECONDS, _seconds_since
    from sqlalchemy import update

    db = get_sync_db()
    swept_run_ids = []
    redispatched_run_ids = []
    try:
        running_runs = db.query(WorkflowRun).filter(WorkflowRun.status == "RUNNING").all()
        for run in running_runs:
            stuck_step = db.query(WorkflowRunStep).filter(
                WorkflowRunStep.run_id == run.id,
                WorkflowRunStep.status == "RUNNING",
                WorkflowRunStep.started_at.isnot(None),
            ).first()
            if stuck_step is None:
                if _try_redispatch(db, run):
                    redispatched_run_ids.append(str(run.id))
                continue

            block = db.get(WorkflowBlockInstance, stuck_step.block_instance_id)
            block_type = block.block_type if block else None
            timeout_seconds = (run.timeout_overrides or {}).get(block_type) or (
                (block.config or {}).get("timeoutSeconds", default_block_timeout_seconds(block.block_type)) if block else DEFAULT_TIMEOUT_SECONDS
            )
            elapsed = _seconds_since(stuck_step.started_at)
            if elapsed <= timeout_seconds + _TIMEOUT_GRACE_SECONDS:
                continue

            message = (
                f"'{block_type or stuck_step.block_instance_id}' 처리 시간 제한({timeout_seconds}초)을 "
                "초과하여 작업이 중단되었습니다. 필요 시 시간 제한을 늘려 재처리할 수 있습니다."
            )

            # Defect 6: 조건부 UPDATE 사용 — 동시에 진행 중인 step을 덮어쓰지 않음.
            # 스텝이 이미 완료되거나 RUNNING을 벗어났다면 sweeper가 상태를 변경하지 않음.
            result = db.execute(
                update(WorkflowRunStep)
                .where(
                    WorkflowRunStep.id == stuck_step.id,
                    WorkflowRunStep.status == "RUNNING",  # Only update if still RUNNING
                )
                .values(
                    status="FAILED",
                    error_code="TIMEOUT_EXCEEDED",
                    error_message=message,
                    completed_at=datetime.utcnow(),
                )
            )

            # Step 업데이트가 실제로 일어났는지 확인
            if result.rowcount > 0:
                # Run도 조건부로 업데이트
                db.execute(
                    update(WorkflowRun)
                    .where(WorkflowRun.id == run.id, WorkflowRun.status == "RUNNING")
                    .values(
                        status="FAILED",
                        error_message=message,
                        completed_at=datetime.utcnow(),
                    )
                )
                # Document 상태 갱신
                _fail_document(db, run, message)
                db.commit()
                swept_run_ids.append(str(run.id))
        return {"swept_run_ids": swept_run_ids, "redispatched_run_ids": redispatched_run_ids}
    finally:
        db.close()
