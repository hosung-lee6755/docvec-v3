"""Access-control regression coverage for the new admin-only audit-log and
usage endpoints -- a non-admin must never see other users' audit trail or
BYOK cost data."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints.admin import get_usage_summary, list_audit_logs


@pytest.mark.asyncio
async def test_list_audit_logs_rejects_non_admin():
    db = AsyncMock()
    non_admin = MagicMock(role="editor")

    with pytest.raises(HTTPException) as exc_info:
        await list_audit_logs(current_user=non_admin, db=db)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_get_usage_summary_rejects_non_admin():
    db = AsyncMock()
    non_admin = MagicMock(role="viewer")

    with pytest.raises(HTTPException) as exc_info:
        await get_usage_summary(current_user=non_admin, db=db)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_list_audit_logs_allows_admin():
    db = AsyncMock()
    db.scalar.return_value = 0
    db.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))
    admin = MagicMock(role="admin")

    result = await list_audit_logs(limit=50, offset=0, current_user=admin, db=db)

    assert result == {"total": 0, "items": []}


# --- 감사 로그: 노이즈 제외, 행위자 이름, CSV 내려받기 -------------------------------------------------


def _audit_row(**overrides):
    from datetime import datetime, timezone
    from uuid import uuid4

    base = dict(
        id=uuid4(), user_id=None, action="login", resource_type="user", resource_id="abc",
        detail={"status": "ok"}, ip_address="10.0.0.5",
        created_at=datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return MagicMock(**base)


def _admin_db(rows, actors=()):
    db = AsyncMock()
    db.add = MagicMock()
    db.scalar.return_value = len(rows)
    db.scalars.return_value = MagicMock(all=MagicMock(return_value=rows))
    db.execute.return_value = MagicMock(all=MagicMock(return_value=list(actors)))
    return db


@pytest.mark.asyncio
async def test_list_audit_logs_can_hide_noisy_actions():
    db = _admin_db([])

    await list_audit_logs(exclude_action=["connector.sync"], limit=50, offset=0, current_user=MagicMock(role="admin"), db=db)

    assert "audit_logs.action NOT IN" in str(db.scalars.call_args.args[0])


@pytest.mark.asyncio
async def test_list_audit_logs_names_who_did_it():
    from uuid import uuid4

    uid = uuid4()
    db = _admin_db([_audit_row(user_id=uid), _audit_row(user_id=None, action="login_failed")],
                   actors=[(uid, "홍길동", "hong@corp.local")])

    result = await list_audit_logs(limit=50, offset=0, current_user=MagicMock(role="admin"), db=db)

    first, second = result["items"]
    assert (first["username"], first["email"]) == ("홍길동", "hong@corp.local")
    # 로그인 실패처럼 사용자를 알 수 없는 기록도 그대로 나온다
    assert (second["username"], second["email"]) == (None, None)


@pytest.mark.asyncio
async def test_export_audit_logs_rejects_non_admin():
    from app.api.v1.endpoints.admin import export_audit_logs

    with pytest.raises(HTTPException) as exc_info:
        await export_audit_logs(current_user=MagicMock(role="viewer"), db=_admin_db([]))

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_export_audit_logs_returns_csv_and_records_the_export():
    from uuid import uuid4

    from app.api.v1.endpoints.admin import export_audit_logs

    uid = uuid4()
    db = _admin_db([_audit_row(user_id=uid, action="login")], actors=[(uid, "홍길동", "hong@corp.local")])
    admin = MagicMock(role="admin", id=uuid4())

    response = await export_audit_logs(current_user=admin, db=db)

    assert response.media_type.startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = response.body.decode("utf-8-sig").strip().splitlines()
    assert lines[0].startswith("시각,사용자,이메일,액션")
    assert "홍길동" in lines[1] and "hong@corp.local" in lines[1] and "login" in lines[1]
    # 감사 기록을 통째로 내려받는 일도 감사 기록에 남는다
    db.add.assert_called_once()
    assert db.add.call_args.args[0].action == "audit_log.export"
    db.commit.assert_awaited()


def test_csv_cell_defuses_formulas_hidden_behind_leading_whitespace_or_newline():
    from app.api.v1.endpoints.admin import _csv_cell

    # 일부 스프레드시트·가져오기 도구는 앞의 공백을 걷어낸 뒤 수식으로 읽는다
    assert _csv_cell(" =SUM(1,1)").startswith("'")
    assert _csv_cell("\n=1+1").startswith("'")
    assert _csv_cell("정상 값") == "정상 값"


@pytest.mark.asyncio
async def test_export_audit_logs_records_which_slice_was_downloaded():
    from uuid import uuid4

    from app.api.v1.endpoints.admin import export_audit_logs

    db = _admin_db([_audit_row()])

    await export_audit_logs(action="login", exclude_action=["connector.sync"],
                            current_user=MagicMock(role="admin", id=uuid4()), db=db)

    detail = db.add.call_args.args[0].detail
    assert detail["filters"] == {"action": "login", "exclude_action": ["connector.sync"]}
    assert detail["rows"] == 1


@pytest.mark.asyncio
async def test_export_audit_logs_defuses_spreadsheet_formulas():
    from app.api.v1.endpoints.admin import export_audit_logs

    db = _admin_db([_audit_row(resource_id='=HYPERLINK("http://evil")', detail=None)])

    response = await export_audit_logs(current_user=MagicMock(role="admin"), db=db)

    body = response.body.decode("utf-8-sig")
    assert "'=HYPERLINK" in body
    assert ',=HYPERLINK' not in body
