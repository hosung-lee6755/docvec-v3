"""민감정보 조치 결정(적용 / 적용 안 함)을 문서에 바로 반영한다(2026-12-03 사용자 결정).

결정은 PiiDetection.rejected 로 남고, 글을 실제로 가리는 일은 pii_detect 블록이 처리할 때 한다.
그래서 결정이 가림 여부를 바꾸면 그 문서를 pii_detect 블록부터 다시 처리한다(부분 재처리).
pii_detect 는 직전 실행의 결정을 이어받으므로(pii_blocks._previous_decisions) 새 결정대로 가리고,
그 뒤 청크와 임베딩도 새 글로 다시 만든다.

- 결정은 값 단위다. 같은 값(유형과 원문)이 여러 곳에서 잡혔으면 한 곳을 바꿀 때 함께 바뀐다.
- 이미 가린 값을 '적용'으로 확정하는 것처럼 가림 여부가 그대로면 다시 처리하지 않는다.
- 검토 대기(WAITING_REVIEW)에 멈춘 실행은 그 실행을 대신하는 새 실행을 시작한다. 결정이 끝났으면
  민감정보 검토 게이트는 다시 멈추지 않는다.
- 반영 중(실행이 QUEUED/RUNNING)에는 결정을 바꿀 수 없다. 반영이 끝난 탐지 목록을 보고 다시 결정해야 한다.
"""
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.permissions import check_document_access
from app.db.models.document import Document
from app.db.models.workflow_run import WorkflowRun

REFLECT_REASON = "민감정보 조치 결정 반영"
REFLECTING_DETAIL = "앞서 바꾼 민감정보 결정을 문서에 반영하는 중입니다. 반영이 끝난 뒤 다시 결정하세요."
_IN_FLIGHT_STATUSES = ("QUEUED", "RUNNING")


def with_same_values(detections: list, targets: list) -> list:
    """targets 와 유형과 원문이 같은 탐지까지 넣어 돌려준다(순서는 detections 순서).

    다시 처리할 때 결정은 위치가 아니라 (유형, 원문) 값으로 이어지고, 같은 값에 적용과 적용 안 함이
    섞이면 가리는 쪽을 따른다(pii_blocks._previous_decisions). 그래서 같은 이름이 세 곳에서 잡힌 문서에서
    한 곳만 적용 안 함으로 바꾸면 다시 가려졌다(2026-12-03 실측). 결정을 값 단위로 맞춰 화면과 처리를 일치시킨다."""
    from app.core import crypto

    def key(detection):
        try:
            return detection.entity_type, crypto.decrypt_secret(detection.original_encrypted)
        except Exception:  # noqa: BLE001 — 원문을 못 읽는 탐지는 그 탐지 하나만 바꾼다
            return detection.entity_type, f"id:{detection.id}"

    wanted = {key(t) for t in targets}
    target_ids = {str(t.id) for t in targets}
    return [d for d in detections if str(d.id) in target_ids or key(d) in wanted]


async def is_reflecting(db: AsyncSession, doc: Document) -> bool:
    """문서의 최신 실행이 아직 도는 중인지. 검토 대기는 결정을 기다리는 상태라 여기에 넣지 않는다."""
    if not doc.active_run_id:
        return False
    run = await db.get(WorkflowRun, doc.active_run_id)
    return run is not None and run.status in _IN_FLIGHT_STATUSES


async def ensure_not_reflecting(db: AsyncSession, doc: Document) -> None:
    if await is_reflecting(db, doc):
        raise HTTPException(status_code=409, detail=REFLECTING_DETAIL)


async def can_decide(db: AsyncSession, doc: Document, user) -> bool:
    """결정 단추를 보여 줄지. 결정 API 와 같은 기준(문서 편집 권한)을 쓴다."""
    try:
        await check_document_access(db, doc, user, min_role="editor")
    except HTTPException:
        return False
    return True


async def reflect_decisions(db: AsyncSession, doc: Document) -> tuple[str | None, str | None]:
    """pii_detect 블록부터 다시 처리한다. (새 실행 id, 시작하지 못한 이유) 가운데 하나를 돌려준다.
    결정은 이미 저장했으므로, 반영을 시작하지 못해도 오류로 올리지 않고 이유만 알려 준다."""
    from app.services.reprocess_service import (
        ReprocessError,
        resolve_reprocess_parent,
        start_partial_reprocess,
    )

    try:
        base_run, start_block = await resolve_reprocess_parent(db, doc, "pii_detect", None)
        new_run = await start_partial_reprocess(
            db, doc, start_block, REFLECT_REASON, parent_run=base_run, supersede_review=True,
        )
    except ReprocessError as exc:
        # ReprocessError 는 새 실행을 만들기 전에만 난다. 저장한 결정은 그대로 둔다
        return None, str(exc)
    return str(new_run.id), None
