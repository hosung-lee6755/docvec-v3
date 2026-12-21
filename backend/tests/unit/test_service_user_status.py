"""서비스 토큰으로 계정 활성 상태를 묻는 API(2026-12-21, EviCase 연동).

POST /api/v1/service/users/status. 서비스 토큰에 users:status 권한이 있어야 하고, 개인 토큰과
권한 없는 서비스 토큰은 막는다. 응답에는 계정 id와 active만 담는다.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api.v1.endpoints import access_tokens as tokens_api
from app.api.v1.endpoints import service_users
from app.core.config import settings
from app.db.models.audit_log import AuditLog
from app.db.models.user import AUTH_SOURCE_SYSTEM
from app.db.session import get_db
from app.main import app
from app.services.access_tokens import SCOPE_USERS_STATUS, issue_token
from tests.unit.api_pg_helpers import (  # noqa: F401
    db_session,
    make_collection,
    make_user,
)

pytestmark = pytest.mark.asyncio

STATUS_URL = "/api/v1/service/users/status"


@pytest.fixture(autouse=True)
def _limits_and_mcp_on(monkeypatch):
    monkeypatch.setattr(settings, "mcp_enabled", True)
    monkeypatch.setattr(tokens_api, "enforce_user_rate_limit", MagicMock())
    monkeypatch.setattr(service_users, "enforce_user_rate_limit", MagicMock())


@pytest.fixture
async def world(db_session):  # noqa: F811
    db = db_session
    admin = await make_user(db, "admin")
    col = await make_collection(db, admin, None, name="관리자 컬렉션")
    await db.commit()
    return SimpleNamespace(db=db, admin=admin, col=col)


async def _issue(world, scopes=None):
    body = tokens_api.ServiceTokenCreate(
        name="EviCase", collection_ids=[str(world.col.id)], scopes=scopes or [],
    )
    return await tokens_api.create_service_token(body, world.db, world.admin)


@pytest.fixture
def client_factory(world):
    async def _db():
        yield world.db

    def make():
        app.dependency_overrides[get_db] = _db
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    yield make
    app.dependency_overrides.pop(get_db, None)


def _auth(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


async def _post(client_factory, raw: str | None, ids: list):
    headers = _auth(raw) if raw is not None else {}
    async with client_factory() as client:
        return await client.post(STATUS_URL, json={"ids": ids}, headers=headers)


# -- 발급 쪽 -----------------------------------------------------------------------

async def test_only_known_scopes_can_be_granted_and_duplicates_collapse(world):
    cid = str(world.col.id)
    body = tokens_api.ServiceTokenCreate(name="x", collection_ids=[cid],
                                         scopes=[SCOPE_USERS_STATUS, SCOPE_USERS_STATUS])
    assert body.scopes == [SCOPE_USERS_STATUS]
    with pytest.raises(ValidationError):
        tokens_api.ServiceTokenCreate(name="x", collection_ids=[cid], scopes=["users:write"])


async def test_granted_scope_is_stored_and_returned_on_the_token(world):
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])
    row = await world.db.get(tokens_api.PersonalAccessToken, out["id"])
    assert row.scopes == [SCOPE_USERS_STATUS]
    assert out["scopes"] == [SCOPE_USERS_STATUS]


# -- 인증과 권한 ---------------------------------------------------------------------

async def test_service_token_with_scope_gets_status_of_each_requested_user(world, client_factory):
    db = world.db
    active = await make_user(db, "viewer")
    inactive = await make_user(db, "viewer")
    inactive.is_active = False
    system = await make_user(db, "viewer")
    system.auth_source = AUTH_SOURCE_SYSTEM
    unknown = str(uuid4())
    await db.commit()
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])

    res = await _post(client_factory, out["token"],
                      [str(active.id), str(inactive.id), str(system.id), unknown])

    assert res.status_code == 200
    assert res.json() == {"items": [
        {"id": str(active.id), "active": True},
        {"id": str(inactive.id), "active": False},
        {"id": str(system.id), "active": False},
        {"id": unknown, "active": False},
    ]}


async def test_duplicate_ids_are_answered_once(world, client_factory):
    user = await make_user(world.db, "viewer")
    await world.db.commit()
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])

    res = await _post(client_factory, out["token"], [str(user.id), str(user.id)])

    assert res.status_code == 200
    assert res.json() == {"items": [{"id": str(user.id), "active": True}]}


async def test_service_token_without_scope_gets_403(world, client_factory):
    user = await make_user(world.db, "viewer")
    await world.db.commit()
    out = await _issue(world)

    res = await _post(client_factory, out["token"], [str(user.id)])

    assert res.status_code == 403


async def test_missing_or_unknown_tokens_get_401(world, client_factory):
    user_id = str(uuid4())
    no_header = await _post(client_factory, None, [user_id])
    wrong_form = await _post(client_factory, "evk_0123456789abcdef", [user_id])
    random_dvp = await _post(client_factory, "dvp_not-issued-here", [user_id])

    assert no_header.status_code == 401
    assert wrong_form.status_code == 401
    assert random_dvp.status_code == 401


async def test_personal_token_is_refused_even_though_it_is_valid(world, client_factory):
    user = await make_user(world.db, "viewer")
    _, raw = await issue_token(world.db, world.admin, "개인", 30)
    await world.db.commit()

    res = await _post(client_factory, raw, [str(user.id)])

    assert res.status_code == 403


async def test_revoked_service_token_gets_401(world, client_factory):
    user = await make_user(world.db, "viewer")
    await world.db.commit()
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])
    await tokens_api.revoke_any_token(out["id"], world.db, world.admin)

    res = await _post(client_factory, out["token"], [str(user.id)])

    assert res.status_code == 401


async def test_token_stops_when_the_issuing_admin_is_disabled(world, client_factory):
    user = await make_user(world.db, "viewer")
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])
    world.admin.is_active = False
    await world.db.commit()

    res = await _post(client_factory, out["token"], [str(user.id)])

    assert res.status_code == 401


# -- 입력 검증 ---------------------------------------------------------------------

async def test_non_uuid_id_gets_422(world, client_factory):
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])

    res = await _post(client_factory, out["token"], ["not-a-uuid"])

    assert res.status_code == 422


async def test_more_than_500_ids_gets_422_and_500_is_accepted(world, client_factory):
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])
    too_many = await _post(client_factory, out["token"], [str(uuid4()) for _ in range(501)])
    at_limit = await _post(client_factory, out["token"], [str(uuid4()) for _ in range(500)])

    assert too_many.status_code == 422
    assert at_limit.status_code == 200
    assert len(at_limit.json()["items"]) == 500


# -- 감사 ---------------------------------------------------------------------------

async def test_each_call_is_audited_as_counts_only(world, client_factory):
    active = await make_user(world.db, "viewer")
    gone = str(uuid4())
    await world.db.commit()
    out = await _issue(world, scopes=[SCOPE_USERS_STATUS])

    await _post(client_factory, out["token"], [str(active.id), gone])

    row = await world.db.scalar(
        select(AuditLog).where(
            AuditLog.action == "service_token.users_status",
            AuditLog.resource_id == out["id"],
        )
    )
    assert row is not None
    assert row.detail == {"requested": 2, "active": 1}
    assert str(active.id) not in str(row.detail) and gone not in str(row.detail)
