"""문서·컬렉션·프로젝트 삭제가 DB 잠금이나 외부 저장소 지연 때문에 응답 없이 멈추지 않게 하는 공통 장치.

- 삭제 트랜잭션에는 잠금 대기 상한(lock_timeout)을 건다. 다른 작업이 행을 붙잡고 있으면 무한정 기다리지 않고 409로 끝낸다.
- 외부 저장소(Qdrant, 요약 색인, 객체 저장소) 정리는 시간 상한을 두고, 실패와 시간 초과는 기록만 남긴다.
"""
import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

DELETE_LOCK_TIMEOUT = "5s"
EXTERNAL_CLEANUP_TIMEOUT_SECONDS = 20.0
LOCK_BUSY_DETAIL = "다른 작업이 이 항목을 사용 중이라 지우지 못했습니다. 처리가 끝난 뒤 다시 시도하세요."
_LOCK_TIMEOUT_MARKERS = ("lock timeout", "55p03")


def is_lock_timeout(exc: OperationalError) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in _LOCK_TIMEOUT_MARKERS)


@asynccontextmanager
async def delete_transaction(db: Any) -> AsyncIterator[None]:
    """삭제 트랜잭션 안에서 잠금 대기 상한을 건다. 상한을 넘기면 롤백하고 409로 바꾼다."""
    await db.execute(text(f"SET LOCAL lock_timeout = '{DELETE_LOCK_TIMEOUT}'"))
    try:
        yield
    except OperationalError as exc:
        await db.rollback()
        if is_lock_timeout(exc):
            raise HTTPException(status_code=409, detail=LOCK_BUSY_DETAIL) from exc
        raise


async def run_external_cleanup(
    label: str,
    func: Callable[..., Any],
    *args: Any,
    timeout: float = EXTERNAL_CLEANUP_TIMEOUT_SECONDS,
) -> bool:
    """외부 저장소 정리를 시간 상한과 함께 실행한다. 성공하면 True, 실패나 시간 초과면 기록만 남기고 False."""
    try:
        await asyncio.wait_for(asyncio.to_thread(func, *args), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        logger.warning("외부 정리 시간 초과: %s (%.0f초)", label, timeout)
    except Exception:  # noqa: BLE001 - 외부 정리 실패가 삭제 응답을 깨면 안 된다
        logger.warning("외부 정리 실패: %s", label, exc_info=True)
    return False
