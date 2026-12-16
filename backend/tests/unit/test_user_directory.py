"""초대할 사람 찾기와 소속(부서) 테스트 — 실제 Postgres(SAVEPOINT 롤백).

대상: app/services/user_directory.py, users.search_directory, users.update_user 의 소속 수정,
local_accounts 의 소속 입력.
"""
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import users as api
from app.db.models.user import AUTH_SOURCE_LDAP, AUTH_SOURCE_SYSTEM, User
from app.db.models.user_group import UserGroup, UserGroupMember
from app.services import local_accounts as la
from app.services import user_directory as directory
from tests.unit.api_pg_helpers import db_session, make_user  # noqa: F401


async def _person(db, username: str, email: str, department: str | None = None, **extra) -> User:
    user = User(id=str(uuid4()), email=email, username=username, hashed_password="!",
                role="viewer", is_active=extra.pop("is_active", True), department=department, **extra)
    db.add(user)
    await db.flush()
    return user


async def _group(db, name: str, members: list[User], **extra) -> UserGroup:
    group = UserGroup(id=str(uuid4()), name=name, **extra)
    db.add(group)
    await db.flush()
    for member in members:
        db.add(UserGroupMember(group_id=group.id, user_id=member.id))
    await db.flush()
    return group


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(api, "enforce_user_rate_limit", MagicMock())


@pytest.mark.asyncio
async def test_finds_people_by_name_email_or_department(db_session):
    tag = uuid4().hex[:6]
    kim = await _person(db_session, f"김민수{tag}", f"minsu.{tag}@corp.local", f"재무팀{tag}")
    lee = await _person(db_session, f"이영희{tag}", f"younghee.{tag}@corp.local", f"인사팀{tag}")

    by_name = await directory.search_people(db_session, f"민수{tag}")
    by_email = await directory.search_people(db_session, f"YOUNGHEE.{tag}")
    by_department = await directory.search_people(db_session, f"재무팀{tag}")

    assert [p.id for p in by_name] == [str(kim.id)]
    assert [p.id for p in by_email] == [str(lee.id)]
    assert [(p.username, p.department) for p in by_department] == [(kim.username, f"재무팀{tag}")]


@pytest.mark.asyncio
async def test_short_queries_return_nobody(db_session):
    await _person(db_session, "가나다", f"{uuid4().hex}@corp.local")

    assert await directory.search_people(db_session, "가") == []
    assert await directory.search_people(db_session, "   ") == []


@pytest.mark.asyncio
async def test_inactive_and_system_accounts_are_never_listed(db_session):
    tag = uuid4().hex[:6]
    await _person(db_session, f"퇴사자{tag}", f"gone.{tag}@corp.local", is_active=False)
    await _person(db_session, f"원천연결{tag}", f"connector.{tag}@corp.local", auth_source=AUTH_SOURCE_SYSTEM)

    assert await directory.search_people(db_session, tag) == []


@pytest.mark.asyncio
async def test_wildcards_in_the_query_match_literally(db_session):
    tag = uuid4().hex[:6]
    plain = await _person(db_session, f"plain{tag}", f"plain{tag}@corp.local")
    underscored = await _person(db_session, f"under_{tag}", f"under_{tag}@corp.local")

    found = await directory.search_people(db_session, f"_{tag}")

    assert [p.id for p in found] == [str(underscored.id)]
    assert str(plain.id) not in {p.id for p in await directory.search_people(db_session, f"%{tag}")}


@pytest.mark.asyncio
async def test_results_are_capped(db_session):
    tag = uuid4().hex[:6]
    for i in range(directory.MAX_RESULTS + 3):
        await _person(db_session, f"동명{tag}{i:02d}", f"same{i}.{tag}@corp.local")

    found = await directory.search_people(db_session, f"동명{tag}")

    assert len(found) == directory.MAX_RESULTS
    assert [p.username for p in found] == sorted(p.username for p in found)


@pytest.mark.asyncio
async def test_groups_are_shown_without_ad_default_groups(db_session):
    tag = uuid4().hex[:6]
    person = await _person(db_session, f"그룹원{tag}", f"member.{tag}@corp.local")
    await _group(db_session, f"AD기본{tag}", [person], source="ldap",
                 external_dn=f"CN=AD기본{tag},CN=Builtin,DC=corp,DC=local")
    for name in ("가", "나", "다", "라"):
        await _group(db_session, f"{name}팀{tag}", [person])

    [found] = await directory.search_people(db_session, f"그룹원{tag}")

    assert found.groups == (f"가팀{tag}", f"나팀{tag}", f"다팀{tag}")


@pytest.mark.asyncio
async def test_directory_endpoint_returns_only_directory_fields(db_session):
    tag = uuid4().hex[:6]
    viewer = await make_user(db_session, "viewer")
    await _person(db_session, f"찾을사람{tag}", f"find.{tag}@corp.local", "영업팀")

    result = await api.search_directory(f"찾을사람{tag}", db_session, viewer)

    [item] = result["items"]
    assert set(item.model_dump()) == {"id", "username", "email", "department", "groups"}
    assert item.department == "영업팀"


@pytest.mark.asyncio
async def test_directory_endpoint_is_rate_limited_per_user(db_session, monkeypatch):
    viewer = await make_user(db_session, "viewer")
    limiter = MagicMock(side_effect=HTTPException(status_code=429, detail="too many"))
    monkeypatch.setattr(api, "enforce_user_rate_limit", limiter)

    with pytest.raises(HTTPException) as exc:
        await api.search_directory("anything", db_session, viewer)

    assert exc.value.status_code == 429
    assert limiter.call_args.args[:2] == (str(viewer.id), "user_directory_search")


@pytest.mark.asyncio
async def test_admin_sets_and_clears_a_local_users_department(db_session):
    admin = await make_user(db_session, "admin")
    target = await make_user(db_session, "viewer")

    updated = await api.update_user(UUID(str(target.id)), api.UserUpdate(department="  기획팀 "), db_session, admin)
    assert updated.department == "기획팀"

    cleared = await api.update_user(UUID(str(target.id)), api.UserUpdate(department=""), db_session, admin)
    assert cleared.department is None


@pytest.mark.asyncio
async def test_directory_users_department_follows_ad(db_session):
    admin = await make_user(db_session, "admin")
    ad_user = await _person(db_session, "AD사용자", f"{uuid4().hex}@corp.local", "AD부서",
                            auth_source=AUTH_SOURCE_LDAP)

    with pytest.raises(HTTPException) as exc:
        await api.update_user(UUID(str(ad_user.id)), api.UserUpdate(department="다른부서"), db_session, admin)
    assert exc.value.status_code == 409

    unchanged = await api.update_user(UUID(str(ad_user.id)), api.UserUpdate(department="AD부서"), db_session, admin)
    assert unchanged.department == "AD부서"


@pytest.mark.asyncio
async def test_issued_account_keeps_its_department(db_session):
    admin = await make_user(db_session, "admin")

    user, _ = await la.create_local_account(
        db_session, email=f"{uuid4().hex}@corp.local", username="신입", department=" 개발팀 ", actor=admin)

    assert user.department == "개발팀"


def test_csv_import_reads_the_department_column():
    content = "이메일,이름,소속\na@corp.local,가,연구소\nb@corp.local,나,\n".encode("utf-8")

    rows, problems = la.parse_user_csv(content)

    assert problems == []
    assert [r.department for r in rows] == ["연구소", ""]
