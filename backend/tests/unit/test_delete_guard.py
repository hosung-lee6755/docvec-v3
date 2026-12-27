"""삭제 공통 장치 테스트 — 잠금 대기 초과는 409, 외부 정리 지연은 상한에서 끊는다."""
import time

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from app.services.delete_guard import delete_transaction, run_external_cleanup


class FakeSession:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.rolled_back = False

    async def execute(self, stmt) -> None:
        self.statements.append(str(stmt))

    async def rollback(self) -> None:
        self.rolled_back = True


@pytest.mark.asyncio
async def test_lock_timeout_during_delete_becomes_409_and_rolls_back():
    db = FakeSession()

    with pytest.raises(HTTPException) as exc:
        async with delete_transaction(db):
            raise OperationalError("DELETE FROM documents", {}, Exception("canceling statement due to lock timeout"))

    assert exc.value.status_code == 409
    assert db.rolled_back
    assert any("lock_timeout" in s for s in db.statements)


@pytest.mark.asyncio
async def test_other_database_errors_are_not_hidden_as_409():
    db = FakeSession()

    with pytest.raises(OperationalError):
        async with delete_transaction(db):
            raise OperationalError("DELETE", {}, Exception("connection reset"))


@pytest.mark.asyncio
async def test_external_cleanup_gives_up_at_the_time_limit():
    started = time.monotonic()

    ok = await run_external_cleanup("qdrant", time.sleep, 2.0, timeout=0.1)

    assert ok is False
    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_external_cleanup_failure_is_reported_as_false_not_raised():
    def boom() -> None:
        raise RuntimeError("qdrant down")

    assert await run_external_cleanup("qdrant", boom) is False
