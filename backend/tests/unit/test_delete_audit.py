"""컬렉션·프로젝트 삭제가 감사 기록을 남기는지 확인한다(문서 삭제와 같은 방식). 실제 Postgres, 외부 저장소는 가짜."""
import pytest
from sqlalchemy import select

from app.api.v1.endpoints import collections as collections_api
from app.api.v1.endpoints import projects as projects_api
from app.db.models.audit_log import AuditLog
from tests.unit.api_pg_helpers import (  # noqa: F401
    db_session,
    make_collection,
    make_document,
    make_project,
    make_user,
)


class _NoopQdrant:
    def delete_by_document(self, collection: str, document_id: str) -> None:
        return None


class _NoopStorage:
    def delete_file(self, bucket: str, key: str) -> None:
        return None


@pytest.fixture
def externals(monkeypatch):
    monkeypatch.setattr("app.services.qdrant_service.qdrant_service", _NoopQdrant())
    monkeypatch.setattr("app.services.storage.storage_service", _NoopStorage())
    monkeypatch.setattr("app.services.summary_index.delete_document_summary", lambda document_id: None)


async def _audits(db, action: str, resource_id: str) -> list[AuditLog]:
    return (await db.scalars(
        select(AuditLog).where(AuditLog.action == action, AuditLog.resource_id == resource_id)
    )).all()


@pytest.mark.asyncio
async def test_delete_collection_writes_audit_with_name_and_document_count(db_session, externals):
    owner = await make_user(db_session, "editor", "owner")
    project = await make_project(db_session, owner, "P")
    col = await make_collection(db_session, owner, project, name="냉방")
    await make_document(db_session, owner, col, status="INDEXED")
    await make_document(db_session, owner, col, status="INDEXED")
    await db_session.flush()

    await collections_api.delete_collection(col.id, db_session, owner)

    audits = await _audits(db_session, "collection.delete", str(col.id))
    assert len(audits) == 1
    assert audits[0].detail["name"] == "냉방"
    assert audits[0].detail["document_count"] == 2


@pytest.mark.asyncio
async def test_delete_project_writes_audit(db_session, externals):
    owner = await make_user(db_session, "editor", "owner")
    project = await make_project(db_session, owner, "Gone")
    await db_session.flush()

    await projects_api.delete_project(project.id, db_session, owner)

    audits = await _audits(db_session, "project.delete", str(project.id))
    assert len(audits) == 1
    assert audits[0].detail["name"] == "Gone"
