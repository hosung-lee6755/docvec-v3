"""사람 찾기: 프로젝트나 컬렉션에 초대할 사람을 이름, 이메일, 소속으로 찾는다(2026-12-03).

이메일을 직접 치면 오타나 다른 사람을 초대해도 알 수 없었다. 찾은 사람의 이름, 소속, 그룹을 보고 골라 넣게 한다.
로그인한 사용자는 누구나 찾을 수 있으므로 사내 주소록 수준의 정보만 돌려준다. 역할, 열람등급, 계정 출처는
싣지 않고, 사용 중지된 계정과 원천 연결용 내부 계정은 빼며, 한 번에 몇 명만 돌려준다.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.user import AUTH_SOURCE_SYSTEM, User
from app.db.models.user_group import UserGroup, UserGroupMember

MIN_QUERY_LENGTH = 2
MAX_QUERY_LENGTH = 100
MAX_RESULTS = 10
# 소속을 가늠하는 데는 몇 개면 충분하다. 권한용 그룹이 많은 사람도 한 줄에 보이게 한다
MAX_GROUPS_SHOWN = 3
SYSTEM_USER_ID = "00000000-0000-0000-0000-000000000001"

# AD 가 도메인을 만들 때 CN=Users 에 넣는 기본 그룹. CN=Builtin 의 그룹은 DN 으로 가린다
AD_DEFAULT_USERS_GROUPS = frozenset({
    "Allowed RODC Password Replication Group", "Cert Publishers", "Cloneable Domain Controllers",
    "Denied RODC Password Replication Group", "DnsAdmins", "DnsUpdateProxy", "Domain Admins", "Domain Computers",
    "Domain Controllers", "Domain Guests", "Domain Users", "Enterprise Admins", "Enterprise Key Admins",
    "Enterprise Read-only Domain Controllers", "Group Policy Creator Owners", "Key Admins", "Protected Users",
    "RAS and IAS Servers", "Read-only Domain Controllers", "Schema Admins",
})


def is_ad_system_group(group: UserGroup) -> bool:
    """AD 가 스스로 만드는 기본 그룹인지. 선택 목록과 사람 찾기에서 숨기는 데 쓴다(지우지는 않는다)."""
    if (group.source or "local") != "ldap":
        return False
    dn = (group.external_dn or "").upper()
    return ",CN=BUILTIN," in dn or group.name in AD_DEFAULT_USERS_GROUPS


@dataclass(frozen=True)
class Person:
    id: str
    username: str
    email: str
    department: str | None
    groups: tuple[str, ...]


def _like_pattern(query: str) -> str:
    """사용자가 친 %와 _가 와일드카드로 읽히지 않게 막는다."""
    escaped = query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def _groups_by_user(db: AsyncSession, user_ids: list) -> dict[str, list[str]]:
    rows = await db.execute(
        select(UserGroupMember.user_id, UserGroup)
        .join(UserGroup, UserGroup.id == UserGroupMember.group_id)
        .where(UserGroupMember.user_id.in_(user_ids))
        .order_by(UserGroup.name)
    )
    groups: dict[str, list[str]] = {}
    for user_id, group in rows.all():
        if not is_ad_system_group(group):
            groups.setdefault(str(user_id), []).append(group.name)
    return groups


async def search_people(db: AsyncSession, query: str, *, limit: int = MAX_RESULTS) -> list[Person]:
    """이름, 이메일, 소속 가운데 하나에 검색어가 든 사용 중인 사람을 이름 순으로 돌려준다.
    검색어가 너무 짧으면 빈 목록을 돌려준다(한 글자로 전체 명단을 훑지 못하게)."""
    text = (query or "").strip()[:MAX_QUERY_LENGTH]
    if len(text) < MIN_QUERY_LENGTH:
        return []
    pattern = _like_pattern(text)
    users = (await db.scalars(
        select(User)
        .where(
            User.is_active.is_(True),
            User.auth_source != AUTH_SOURCE_SYSTEM,
            User.id != SYSTEM_USER_ID,
            or_(
                func.lower(User.username).like(pattern, escape="\\"),
                func.lower(User.email).like(pattern, escape="\\"),
                func.lower(func.coalesce(User.department, "")).like(pattern, escape="\\"),
            ),
        )
        .order_by(User.username, User.email)
        .limit(max(1, min(limit, MAX_RESULTS)))
    )).all()
    if not users:
        return []
    groups = await _groups_by_user(db, [u.id for u in users])
    return [
        Person(
            id=str(u.id), username=u.username, email=u.email, department=u.department,
            groups=tuple(groups.get(str(u.id), [])[:MAX_GROUPS_SHOWN]),
        )
        for u in users
    ]
