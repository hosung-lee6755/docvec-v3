"""EviCase 연동용 MCP 확장(2026-12-15): 문서 목록, 배치 검색, 청크 종류·절 계층, 서비스 토큰.

기존 도구의 응답 필드와 이름은 그대로이고, 새 필드와 새 도구만 더한다. 권한 판정은 웹과 같은
`access_policy`를 쓰며, 서비스 토큰은 거기에 컬렉션 범위를 한 겹 더 좁힐 뿐이다.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1.endpoints import access_tokens as tokens_api
from app.core.config import settings
from app.db.models.access_token import PersonalAccessToken
from app.db.models.audit_log import AuditLog
from app.db.models.document_chunk import DocumentChunk
from app.db.models.workflow_run import WorkflowRun
from app.db.session import get_db
from app.main import app
from app.mcp import server as mcp_server
from app.mcp import tools as mcp_tools
from app.mcp.chunk_info import section_titles, table_plain_text
from app.services.access_tokens import TokenRejected, authenticate_token
from tests.unit.api_pg_helpers import (  # noqa: F401
    db_session,
    make_collection,
    make_document,
    make_project,
    make_user,
    make_version,
    make_workflow,
)

pytestmark = pytest.mark.asyncio

TABLE_TEXT = "| 구분 | 금액 |\n|---|---|\n| 식대 | 10,000원 |\n| 교통비 | 5,000원 |"


@pytest.fixture(autouse=True)
def _mcp_on(monkeypatch):
    monkeypatch.setattr(settings, "mcp_enabled", True)
    monkeypatch.setattr(mcp_server, "enforce_user_rate_limit", MagicMock())
    monkeypatch.setattr(tokens_api, "enforce_user_rate_limit", MagicMock())
    monkeypatch.setattr(mcp_server, "enforce_rate_limit", MagicMock())


@pytest.fixture
async def world(db_session):  # noqa: F811
    db = db_session
    owner = await make_user(db, "viewer")
    stranger = await make_user(db, "viewer")
    admin = await make_user(db, "admin")
    project = await make_project(db, owner)
    col = await make_collection(db, owner, project, name="규정")
    other_col = await make_collection(db, owner, project, name="다른 컬렉션")
    workflow = await make_workflow(db, owner, None, kind="PREPROCESS", name=f"pre-{uuid4().hex[:6]}")
    version = await make_version(db, workflow, owner)
    await db.commit()
    return SimpleNamespace(db=db, owner=owner, stranger=stranger, admin=admin, project=project,
                           col=col, other_col=other_col, version=version)


async def _doc(world, col, name="a.txt", **over):
    return await make_document(world.db, world.owner, col, filename=name, original_filename=name, **over)


async def _chunk(world, doc, order=0, text="본문", **over):
    run = await world.db.scalar(select(WorkflowRun).where(WorkflowRun.document_id == str(doc.id)))
    if run is None:
        run = WorkflowRun(id=str(uuid4()), version_id=str(world.version.id), document_id=str(doc.id),
                          collection_id=str(doc.collection_id), status="COMPLETED")
        world.db.add(run)
        await world.db.flush()
    chunk = DocumentChunk(id=str(uuid4()), document_id=str(doc.id), run_id=str(run.id), chunk_order=order,
                          chunk_text=text, original_text=f"{text} 원문", **over)
    world.db.add(chunk)
    await world.db.flush()
    return chunk


def _ctx(world, user, token=None):
    return mcp_tools.ToolContext(db=world.db, user=user, token=token or SimpleNamespace(id=uuid4()))


def _hit(chunk, doc, content="발췌"):
    return SimpleNamespace(chunk_id=str(chunk.id), document_id=doc.id, content=content, score=0.5,
                           final_score=0.75, metadata={"filename": doc.original_filename, "page_number": 3})


# -- 순수 함수 -------------------------------------------------------------------

async def test_section_titles_keeps_order_and_drops_blanks():
    assert section_titles(["제1장 총칙", " 제2조 목적 ", "", None]) == ["제1장 총칙", "제2조 목적"]
    assert section_titles(None) == [] and section_titles([]) == []
    assert section_titles("제1장") == ["제1장"]


async def test_table_plain_text_reads_rows_with_their_headers():
    out = table_plain_text(TABLE_TEXT)
    assert out == "구분: 식대 | 금액: 10,000원\n구분: 교통비 | 금액: 5,000원"


async def test_table_plain_text_keeps_leading_caption_and_escaped_pipes():
    text = "표 3. 지급 기준\n| 항목 | 비고 |\n|---|---|\n| a\\|b | 가능 |"
    assert table_plain_text(text) == "표 3. 지급 기준\n항목: a|b | 비고: 가능"


async def test_table_plain_text_is_none_when_not_a_table():
    assert table_plain_text("그냥 문단입니다.") is None
    assert table_plain_text("") is None


# -- 문서 목록 -------------------------------------------------------------------

async def test_list_documents_pages_through_visible_documents(world):
    docs = [await _doc(world, world.col, f"d{i}.txt", title=f"제목{i}", document_type="REGULATION")
            for i in range(5)]
    for d in docs[:2]:
        await _chunk(world, d, 0)
        await _chunk(world, d, 1)
    await world.db.commit()
    ctx = _ctx(world, world.owner)

    first = await mcp_tools.list_documents(ctx, mcp_tools.ListDocumentsArgs(collection_id=world.col.id, limit=2))
    second = await mcp_tools.list_documents(
        ctx, mcp_tools.ListDocumentsArgs(collection_id=world.col.id, limit=2, offset=first["next_offset"]))
    third = await mcp_tools.list_documents(
        ctx, mcp_tools.ListDocumentsArgs(collection_id=world.col.id, limit=2, offset=second["next_offset"]))

    pages = (first, second, third)
    seen = [d["document_id"] for page in pages for d in page["documents"]]
    assert sorted(seen) == sorted(str(d.id) for d in docs) and len(set(seen)) == 5
    assert first["next_offset"] == 2 and third["next_offset"] is None and first["total"] == 5
    by_id = {d["document_id"]: d for page in pages for d in page["documents"]}
    item = by_id[str(docs[0].id)]
    assert {"document_id", "filename", "status", "updated_at", "total_chunks", "title",
            "document_type", "category", "language", "page_count"} <= set(item)
    assert item["total_chunks"] == 2 and by_id[str(docs[4].id)]["total_chunks"] == 0
    assert item["document_type"] == "REGULATION" and item["title"] == "제목0"
    assert first["untrusted_content"] is True


async def test_list_documents_updated_since_filters_older_documents(world):
    old = await _doc(world, world.col, "old.txt")
    new = await _doc(world, world.col, "new.txt")
    old.updated_at = datetime(2026, 1, 1)
    new.updated_at = datetime(2026, 12, 1)
    await world.db.commit()

    out = await mcp_tools.list_documents(_ctx(world, world.owner), mcp_tools.ListDocumentsArgs(
        collection_id=world.col.id, updated_since=datetime(2026, 6, 1)))

    assert [d["document_id"] for d in out["documents"]] == [str(new.id)]


async def test_list_documents_hides_other_collections_inactive_versions_and_foreign_callers(world):
    mine = await _doc(world, world.col, "mine.txt")
    await _doc(world, world.other_col, "elsewhere.txt")
    await _doc(world, world.col, "old-version.txt", lifecycle_state="superseded")
    await _doc(world, world.col, "expired.txt", expires_at=datetime(2020, 1, 1))
    await world.db.commit()

    out = await mcp_tools.list_documents(_ctx(world, world.owner),
                                         mcp_tools.ListDocumentsArgs(collection_id=world.col.id))
    assert [d["document_id"] for d in out["documents"]] == [str(mine.id)]

    with pytest.raises(mcp_tools.ToolError) as exc:
        await mcp_tools.list_documents(_ctx(world, world.stranger),
                                       mcp_tools.ListDocumentsArgs(collection_id=world.col.id))
    assert "볼 권한이 없습니다" in str(exc.value)


async def test_list_documents_limits_page_size():
    with pytest.raises(ValueError):
        mcp_tools.ListDocumentsArgs(collection_id=uuid4(), limit=201)


# -- 청크 종류·절 계층·문서 메타 -----------------------------------------------------

async def test_search_results_carry_chunk_type_plain_text_sections_and_document_meta(world):
    doc = await _doc(world, world.col, "rule.txt", title="여비 규정", document_type="REGULATION", category="인사")
    table = await _chunk(world, doc, 0, text=TABLE_TEXT, chunk_type="TABLE", section_path=["제3장 여비", "제5조 식비"])
    para = await _chunk(world, doc, 1, text="일반 문단", chunk_type="PARAGRAPH", section_path=["제3장 여비"])
    await world.db.commit()
    response = SimpleNamespace(items=[_hit(table, doc, TABLE_TEXT), _hit(para, doc)])

    with patch("app.services.search_service.perform_search", return_value=response):
        out = await mcp_tools.search_documents(
            _ctx(world, world.owner), mcp_tools.SearchArgs(query="식비", collection_id=world.col.id))

    t, p = out["results"]
    # 기존 필드는 값까지 그대로다
    assert t["chunk_id"] == str(table.id) and t["filename"] == "rule.txt" and t["page_number"] == 3
    assert t["score"] == 0.75 and t["excerpt"] == TABLE_TEXT
    assert t["chunk_type"] == "TABLE" and t["plain_text"].startswith("구분: 식대 | 금액: 10,000원")
    assert t["section_titles"] == ["제3장 여비", "제5조 식비"]
    assert t["document_title"] == "여비 규정" and t["document_type"] == "REGULATION"
    assert p["chunk_type"] == "PARAGRAPH" and p["plain_text"] is None


async def test_read_chunk_and_read_document_carry_the_same_extra_fields(world):
    doc = await _doc(world, world.col, "rule.txt", title="여비 규정", document_type="REGULATION")
    table = await _chunk(world, doc, 0, text=TABLE_TEXT, chunk_type="TABLE", section_path=["제3장 여비"])
    ctx = _ctx(world, world.owner)

    chunk = await mcp_tools.read_chunk(ctx, mcp_tools.ReadChunkArgs(chunk_id=table.id))
    document = await mcp_tools.read_document(ctx, mcp_tools.ReadDocumentArgs(document_id=doc.id))

    assert chunk["text"] == TABLE_TEXT and chunk["section_path"] == ["제3장 여비"]
    assert chunk["chunk_type"] == "TABLE" and "식대" in chunk["plain_text"]
    assert chunk["section_titles"] == ["제3장 여비"] and chunk["document_title"] == "여비 규정"
    row = document["chunks"][0]
    assert row["text"] == TABLE_TEXT and row["section_path"] == ["제3장 여비"] and row["page_start"] is None
    assert row["chunk_type"] == "TABLE" and "교통비" in row["plain_text"] and row["section_titles"] == ["제3장 여비"]
    assert document["title"] == "여비 규정" and document["document_type"] == "REGULATION"
    assert "원문" not in str(chunk) + str(document)  # original_text는 내보내지 않는다


async def test_chunk_without_a_row_still_returns_search_results(world):
    doc = await _doc(world, world.col, "old-index.txt")
    ghost = SimpleNamespace(id=uuid4())
    with patch("app.services.search_service.perform_search", return_value=SimpleNamespace(items=[_hit(ghost, doc)])):
        out = await mcp_tools.search_documents(
            _ctx(world, world.owner), mcp_tools.SearchArgs(query="q", collection_id=world.col.id))
    assert out["results"][0]["chunk_type"] is None and out["results"][0]["section_titles"] == []


# -- 배치 검색 -------------------------------------------------------------------

async def test_batch_search_returns_results_per_query_and_isolates_failures(world):
    doc = await _doc(world, world.col)
    chunk = await _chunk(world, doc)
    await world.db.commit()
    calls = []
    # 질의 실패 때 세션이 롤백되어 객체가 만료되므로, 결과는 미리 만들어 둔다
    chunk_id, hit = str(chunk.id), _hit(chunk, doc)

    async def fake_search(db, user, request):
        calls.append(request.query)
        if request.query == "깨지는 질의":
            raise RuntimeError("boom")
        return SimpleNamespace(items=[hit] if request.query != "빈 질의" else [])

    args = mcp_tools.SearchBatchArgs(queries=["식비", "깨지는 질의", "빈 질의"], collection_id=world.col.id, limit=4)
    with patch("app.services.search_service.perform_search", side_effect=fake_search):
        out = await mcp_tools.search_documents_batch(_ctx(world, world.owner), args)

    assert calls == ["식비", "깨지는 질의", "빈 질의"]
    first, failed, empty = out["queries"]
    assert (first["index"], first["query"]) == (0, "식비") and first["results"][0]["chunk_id"] == chunk_id
    assert failed["results"] == [] and "검색하지 못했습니다" in failed["error"] and "boom" not in failed["error"]
    assert empty["results"] == [] and "error" not in empty and out["untrusted_content"] is True
    assert first["results"][0]["chunk_type"] is None  # 단건 검색과 같은 필드


async def test_batch_search_checks_scope_once_and_caps_the_query_count(world):
    with pytest.raises(ValueError):
        mcp_tools.SearchBatchArgs(queries=[])
    with pytest.raises(ValueError):
        mcp_tools.SearchBatchArgs(queries=["q"] * (mcp_tools.MAX_BATCH_QUERIES + 1))
    with pytest.raises(ValueError):
        mcp_tools.SearchBatchArgs(queries=["  "])
    with patch("app.services.search_service.perform_search") as search:
        with pytest.raises(mcp_tools.ToolError):
            await mcp_tools.search_documents_batch(
                _ctx(world, world.stranger),
                mcp_tools.SearchBatchArgs(queries=["q"], collection_id=world.col.id))
    search.assert_not_called()


async def test_batch_call_counts_once_against_the_call_limit_and_has_its_own_budget(world, monkeypatch):
    limiter = MagicMock()
    monkeypatch.setattr(mcp_server, "enforce_user_rate_limit", limiter)
    spec = mcp_tools.TOOLS["search_documents_batch"]

    with patch("app.services.search_service.perform_search", return_value=SimpleNamespace(items=[])):
        result = await mcp_server._call_tool(world.db, world.owner, SimpleNamespace(id=uuid4()), 1, {
            "name": "search_documents_batch",
            "arguments": {"queries": ["a", "b"], "collection_id": str(world.col.id)}})

    assert result["result"]["isError"] is False
    # 배치는 호출 제한을 한 번만 세고, 하루 상한에도 한 번만 센다(질의 개수만큼 세지 않는다)
    assert [c.args[1] for c in limiter.call_args_list] == ["mcp_call", spec.extra_bucket[0], "mcp_call_day"]
    assert limiter.call_args_list[1].kwargs["limit"] == spec.extra_bucket[1]


async def test_rate_limit_message_is_unchanged_for_batch(world, monkeypatch):
    monkeypatch.setattr(mcp_server, "enforce_user_rate_limit",
                        MagicMock(side_effect=[None, HTTPException(status_code=429)]))
    result = await mcp_server._call_tool(world.db, world.owner, SimpleNamespace(id=uuid4()), 1, {
        "name": "search_documents_batch", "arguments": {"queries": ["a"]}})
    assert result["result"]["isError"] is True and "호출이 너무 잦습니다" in str(result["result"]["content"])


# -- 서비스 토큰 -----------------------------------------------------------------

async def _service(world, collections=None, **over):
    body = tokens_api.ServiceTokenCreate(**{
        "name": "EviCase", "collection_ids": [str(c.id) for c in (collections or [world.col])], **over})
    return await tokens_api.create_service_token(body, world.db, world.admin)


async def _service_ctx(world, out):
    user, token = await authenticate_token(world.db, out["token"])
    return _ctx(world, user, token)


async def _admin_world(world):
    """관리자가 컬렉션을 볼 수 있어야 서비스 토큰을 발급한다. 관리자 소유 컬렉션으로 맞춘다."""
    world.col = await make_collection(world.db, world.admin, None, name="관리자 컬렉션")
    await world.db.commit()


async def test_only_admins_issue_service_tokens_and_the_scope_must_be_real(world):
    body = tokens_api.ServiceTokenCreate(name="x", collection_ids=[str(world.col.id)])
    with pytest.raises(HTTPException) as exc:
        await tokens_api.create_service_token(body, world.db, world.stranger)
    assert exc.value.status_code == 403
    with pytest.raises(ValueError):
        tokens_api.ServiceTokenCreate(name="x", collection_ids=[])
    with pytest.raises(ValueError):
        tokens_api.ServiceTokenCreate(name="x", collection_ids=[str(uuid4())],
                                      expires_in_days=settings.mcp_token_max_days + 1)
    with pytest.raises(HTTPException) as exc:
        await tokens_api.create_service_token(
            tokens_api.ServiceTokenCreate(name="x", collection_ids=[str(uuid4())]), world.db, world.admin)
    assert exc.value.status_code == 404


async def test_service_token_is_shown_once_stored_hashed_and_audited(world):
    await _admin_world(world)
    out = await _service(world, expires_in_days=30)

    row = await world.db.get(PersonalAccessToken, out["id"])
    assert out["token"].startswith("dvp_") and row.kind == "service"
    assert row.collection_ids == [str(world.col.id)] and out["kind"] == "service"
    assert row.expires_at.replace(tzinfo=None) < datetime.utcnow() + timedelta(days=31)
    audit = (await world.db.scalars(select(AuditLog).where(
        AuditLog.action == "access_token.create", AuditLog.resource_id == out["id"]))).one()
    assert audit.detail["kind"] == "service" and out["token"] not in str(audit.detail)
    listed = await tokens_api.list_all_tokens(world.db, world.admin)
    item = next(t for t in listed["items"] if t["id"] == out["id"])
    assert item["kind"] == "service" and item["collection_ids"] == [str(world.col.id)]
    assert out["token"] not in str(listed)


async def test_service_tokens_do_not_use_up_the_personal_quota(world, monkeypatch):
    await _admin_world(world)
    monkeypatch.setattr(settings, "mcp_tokens_per_user", 1)
    await _service(world)
    await _service(world)
    personal = await tokens_api.create_my_token(tokens_api.TokenCreate(name="내 것"), world.db, world.admin)
    assert personal["kind"] == "personal"


async def test_service_token_sees_only_its_collections(world):
    await _admin_world(world)
    inside = await _doc(world, world.col, "inside.txt")
    await _chunk(world, inside)
    outside_col = await make_collection(world.db, world.admin, None, name="범위 밖")
    outside = await make_document(world.db, world.admin, outside_col, filename="out.txt", original_filename="out.txt")
    outside_chunk = await _chunk(world, outside)
    await world.db.commit()
    ctx = await _service_ctx(world, await _service(world))

    listed = await mcp_tools.list_collections(ctx, mcp_tools.NoArgs())
    assert [c["collection_id"] for c in listed["collections"]] == [str(world.col.id)]
    docs = await mcp_tools.list_documents(ctx, mcp_tools.ListDocumentsArgs(collection_id=world.col.id))
    assert [d["document_id"] for d in docs["documents"]] == [str(inside.id)]
    for bad in (
        mcp_tools.list_documents(ctx, mcp_tools.ListDocumentsArgs(collection_id=outside_col.id)),
        mcp_tools.read_document(ctx, mcp_tools.ReadDocumentArgs(document_id=outside.id)),
        mcp_tools.read_chunk(ctx, mcp_tools.ReadChunkArgs(chunk_id=outside_chunk.id)),
    ):
        with pytest.raises(mcp_tools.ToolError) as exc:
            await bad
        assert "볼 권한이 없습니다" in str(exc.value)
    read = await mcp_tools.read_document(ctx, mcp_tools.ReadDocumentArgs(document_id=inside.id))
    assert read["document_id"] == str(inside.id)


async def test_service_token_search_must_name_a_collection_in_scope(world):
    await _admin_world(world)
    second = await make_collection(world.db, world.admin, None, name="둘째")
    outside = await make_collection(world.db, world.admin, None, name="범위 밖")
    await world.db.commit()
    single = await _service_ctx(world, await _service(world))
    several = await _service_ctx(world, await _service(world, collections=[world.col, second]))
    seen = []

    async def fake_search(db, user, request):
        seen.append((request.collection_id, request.project_id))
        return SimpleNamespace(items=[])

    with patch("app.services.search_service.perform_search", side_effect=fake_search):
        # 범위가 한 컬렉션뿐이면 생략해도 그 컬렉션으로 좁힌다(전체 검색으로 새지 않는다)
        await mcp_tools.search_documents(single, mcp_tools.SearchArgs(query="q"))
        await mcp_tools.search_documents(several, mcp_tools.SearchArgs(query="q", collection_id=second.id))
        for ctx, args in (
            (several, mcp_tools.SearchArgs(query="q")),
            (single, mcp_tools.SearchArgs(query="q", collection_id=outside.id)),
            (single, mcp_tools.SearchArgs(query="q", project_id=world.project.id)),
        ):
            with pytest.raises(mcp_tools.ToolError):
                await mcp_tools.search_documents(ctx, args)
        with pytest.raises(mcp_tools.ToolError):
            await mcp_tools.search_documents_batch(
                single, mcp_tools.SearchBatchArgs(queries=["q"], collection_id=outside.id))
    assert [str(c) for c, _ in seen] == [str(world.col.id), str(second.id)]


@pytest.fixture
def client_factory(world):
    async def _db():
        yield world.db

    def make():
        app.dependency_overrides[get_db] = _db
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    yield make
    app.dependency_overrides.pop(get_db, None)


async def test_service_token_is_read_only(world, client_factory):
    await _admin_world(world)
    out = await _service(world)
    ctx = await _service_ctx(world, out)

    with pytest.raises(mcp_tools.ToolError) as exc:
        await mcp_tools.ask(ctx, mcp_tools.AskArgs(question="질문"))
    assert "읽기 전용" in str(exc.value)

    async with client_factory() as client:
        headers = {"Authorization": f"Bearer {out['token']}", "Accept": "application/json"}
        listing = (await client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                     headers=headers)).json()
        names = {t["name"] for t in listing["result"]["tools"]}
        assert "ask" not in names and {"list_documents", "search_documents_batch", "search_documents"} <= names
        called = (await client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                         "params": {"name": "ask", "arguments": {"question": "q"}}},
                                    headers=headers)).json()
        assert called["error"]["code"] == -32602


async def test_service_token_revocation_and_expiry_stop_it(world):
    await _admin_world(world)
    out = await _service(world)
    await authenticate_token(world.db, out["token"])
    await tokens_api.revoke_any_token(out["id"], world.db, world.admin)
    with pytest.raises(TokenRejected):
        await authenticate_token(world.db, out["token"])

    short = await _service(world)
    row = await world.db.get(PersonalAccessToken, short["id"])
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    await world.db.commit()
    with pytest.raises(TokenRejected):
        await authenticate_token(world.db, short["token"])


async def test_service_token_calls_are_audited_and_limited_apart_from_the_issuer(world, monkeypatch):
    await _admin_world(world)
    out = await _service(world)
    user, token = await authenticate_token(world.db, out["token"])
    limiter = MagicMock()
    monkeypatch.setattr(mcp_server, "enforce_user_rate_limit", limiter)

    result = await mcp_server._call_tool(world.db, user, token, 1, {"name": "list_collections", "arguments": {}})

    assert result["result"]["isError"] is False
    assert limiter.call_args_list[0].args[0] == f"svc:{token.id}"
    row = (await world.db.scalars(select(AuditLog).where(
        AuditLog.action == "mcp.tool_call", AuditLog.user_id == user.id))).one()
    assert row.detail["token_id"] == out["id"] and row.detail["token_kind"] == "service"
