"""채팅 검색이 쓰는 보조 함수: 접근 범위 계산, 후보 재순위, 증거 붙이기, 표·요약 근거 찾기 (chat.py에서 분리)."""


from app.core.config import settings
from app.services.retrieval_evidence import matched_terms, ocr_evidence, page_confidences_sync


# Over-fetch this many times the requested limit before BM25 reranking, mirroring
# search_service.py::perform_search's hybrid-search candidate pool.
_HYBRID_CANDIDATE_MULTIPLIER = 4
# 검색 화면(search_service._MMR_LAMBDA)과 같은 관련도 대 다양성 비중
_MMR_LAMBDA = 0.7
# 근거 확인에 실패해 넓혀 다시 찾을 때의 근거 수
_BROADEN_LIMIT = 10


def _accessible_collection_ids(db, user_id: str, project_id: str | None = None) -> list[str]:
    """API의 permissions.accessible_collection_ids와 같은 문(access_policy)을 sync 세션으로
    실행한다 — 규칙을 여기서 따로 구현하지 않는다(v2에서는 두 벌이라 어긋날 위험이 있었다)."""
    from app.services.access_policy import accessible_collection_ids_stmt

    stmt = accessible_collection_ids_stmt(str(user_id), str(project_id) if project_id else None)
    return list({str(cid) for cid in db.scalars(stmt).all()})


def _cited_documents_still_visible(db, access_ctx, cached_payload: dict) -> bool:
    """캐시 키의 권한 지문은 사용자 쪽(열람등급·그룹·컬렉션)만 담는다. 문서 쪽 권한(등급·ACL)이
    캐시 이후 바뀌면 같은 키로 낡은 답변·인용이 나가므로, 적중할 때마다 인용 문서를 Postgres로
    다시 판정한다. 심층 검색 답변이면 검색 과정에 적힌 문서(인용되지 않은 검색 결과 포함)도 함께
    판정한다. 하나라도 지금 볼 수 없거나 더는 현재 버전이 아니면(새 버전, 보관, 만료) 캐시를
    버리고 새로 만든다."""
    from app.services.access_policy import load_document_facts_sync, retrievable_document_ids
    from app.services.agentic.deep_search import step_document_ids

    doc_ids = {c.get("document_id") for c in cached_payload.get("citations") or []}
    doc_ids |= step_document_ids(cached_payload.get("agent_steps"))
    doc_ids.discard(None)
    if not doc_ids:
        return True
    facts = load_document_facts_sync(db, doc_ids)
    return doc_ids <= retrievable_document_ids(access_ctx, facts)


def _scope_collection_ids(
    db, user_id: str, collection_id: str | None, project_id: str | None
) -> list[str]:
    """이번 질의의 컬렉션 범위. 단일 컬렉션은 대화 생성 시 접근 확인을 마쳤다(endpoints/chat.py).
    범위 없이 검색하면 물리 Qdrant 컬렉션을 공유하는 다른 사용자의 문서가 나오므로 반드시 좁힌다."""
    if collection_id:
        return [str(collection_id)]
    return _accessible_collection_ids(db, user_id, project_id=project_id)


def _requested_scope_ids(db, collection_id: str | None, project_id: str | None) -> list[str] | None:
    """사용자가 고른 검색 범위. 권한으로 좁힌 목록이 아니라 고른 컬렉션 하나, 또는 고른 프로젝트의 모든
    컬렉션이다. 범위를 고르지 않았으면 None(전체). 권한 사후 필터(B안)에서만 쓴다."""
    if collection_id:
        return [str(collection_id)]
    if project_id:
        from sqlalchemy import select

        from app.db.models.collection import Collection

        return [str(c) for c in db.scalars(select(Collection.id).where(Collection.project_id == str(project_id)))]
    return None


def _postfiltered_hits(vector, lexical, with_vectors: bool, wanted: int, scope_ids, allowed_only) -> list[dict]:
    """권한 사후 필터(B안, 2026-12-02). 벡터 DB에는 고른 범위와 문서 상태만 넣어 넉넉히 가져오고,
    권한은 allowed_only(Postgres 판정)로만 거른다. 볼 수 있는 후보가 wanted보다 적고 아직 더 있으면
    가져오는 수를 두 배씩 늘려 다시 묻는다. 걸러 낸 후보는 어디에도 남기지 않는다."""
    from app.services.access_policy import qdrant_scope_filter
    from app.services.qdrant_service import qdrant_service

    fetch = wanted * settings.acl_postfilter_fetch_factor
    allowed: list[dict] = []
    for _ in range(settings.acl_postfilter_max_rounds):
        found = qdrant_service.search(
            collection=settings.qdrant_collection_name,
            vector=vector,
            limit=fetch,
            with_vectors=with_vectors,
            query_filter=qdrant_scope_filter(scope_ids),
            lexical=lexical,
            lexical_scope=scope_ids,
        )
        allowed = allowed_only(found)
        vector_found = sum(1 for h in found if not h.get("lexical_only"))
        if len(allowed) >= wanted or vector_found < fetch:
            break
        fetch *= 2
    # 사전 필터와 같은 수의 벡터 후보만 넘긴다(재순위 비용을 같게). 키워드로만 찾은 후보는 그대로 붙인다
    vector_hits = [h for h in allowed if not h.get("lexical_only")][:wanted]
    return vector_hits + [h for h in allowed if h.get("lexical_only")]


# 교차 인코더가 읽는 글. 검색 화면(services/search_service.py)도 같은 글을 읽힌다
RERANK_TEXT_FIELD = "bm25_text"


def _rank_candidates(query, search_query, candidates, search, limit, bm25_rerank, cross_encoder_rerank) -> list[dict]:
    """1단계(재현율): 하이브리드면 벡터와 BM25 점수를 섞고, 벡터 방식이면 벡터 점수 순서다.
    MMR을 켜면 비슷한 발췌문을 덜 뽑는다. 2단계(정밀도): 재순위를 켜면 교차 인코더가 (질문, 본문)을
    함께 읽어 최종 근거를 고른다. 모델이 없으면 1단계 순서를 쓴다.
    재순위는 문서 제목과 절 경로를 붙인 bm25_text 를 원래 질문과 비교한다(2026-11-27). 본문만 읽히면
    "청원경찰 근무 시간"에 제3조(근무시간)보다 근무시간이라는 낱말이 나오는 제5조를 앞세웠다. 골든 쿼리에서
    문서 1위 적중이 화성도시공사 0.91에서 1.00, 사실 1위 적중이 0.88에서 1.00 으로 올랐다.
    인용과 답변에 쓰는 글은 그대로 본문(text)이다."""
    from app.services.mmr_service import mmr_rerank

    if search.mode == "hybrid":
        weight = search.vector_weight
        ranked = bm25_rerank(search_query, candidates, text_field="bm25_text",
                             alpha_vector=weight, alpha_bm25=round(1 - weight, 4))
        relevance = "final_score"
    else:
        ranked = sorted(candidates, key=lambda c: c["score"], reverse=True)
        relevance = "score"
    pool_size = limit * 2 if search.rerank else limit
    if search.diversify and all(c.get("vector") for c in ranked):
        pool = mmr_rerank(ranked, k=pool_size, relevance_field=relevance, lambda_param=_MMR_LAMBDA)
    else:
        pool = ranked[:pool_size]
    if search.rerank:
        return cross_encoder_rerank(query, pool, text_field=RERANK_TEXT_FIELD, top_k=limit)
    return pool[:limit]


def _attach_evidence(db, search_query: str, hits: list[dict]) -> None:
    """근거마다 질문과 겹친 낱말과 그 쪽의 OCR 신뢰도를 덧붙인다(v3 마일스톤 6)."""
    terms = matched_terms(search_query, [h["payload"].get("text", "") for h in hits])
    confidences = page_confidences_sync(db, {h["payload"].get("document_id") for h in hits})
    for h, matched in zip(hits, terms):
        h["evidence"].update(
            {"matched_terms": matched,
             **ocr_evidence(confidences, h["payload"].get("document_id"), h["payload"].get("page_number"))}
        )


def _accessible_documents(db, user_id: str, collection_id: str | None, project_id: str | None = None) -> list:
    """Same collection-scoping rule as _retrieve_chunks/_accessible_collection_ids,
    but returns Document rows instead of Qdrant hits — used by the table/summary
    retrieval paths, which read structured fields on Document rather than
    embedded chunk text."""
    from app.db.models.document import Document
    from app.services.access_policy import (
        build_access_context_sync,
        document_retrievable_clause,
        document_visibility_clause,
    )

    collection_ids = _scope_collection_ids(db, user_id, collection_id, project_id)
    if not collection_ids:
        return []

    ctx = build_access_context_sync(db, user_id)
    return (
        db.query(Document)
        .filter(
            Document.collection_id.in_(collection_ids),
            Document.status == "INDEXED",
            document_visibility_clause(ctx),
            # 표와 요약도 현재 버전에서만 찾는다(v3 마일스톤 7)
            document_retrievable_clause(),
        )
        .all()
    )


def _attach_collection_names(db, candidates: list[dict]) -> list[dict]:
    from app.db.models.collection import Collection

    ids = {c.get("collection_id") for c in candidates}
    ids.discard(None)
    names: dict[str, str] = {}
    if ids:
        rows = db.query(Collection.id, Collection.name).filter(Collection.id.in_(ids)).all()
        names = {str(row[0]): row[1] for row in rows}
    return [{**c, "collection_name": names.get(c.get("collection_id"))} for c in candidates]


def _retrieve_table_chunks(
    db,
    user_id: str,
    query: str,
    collection_id: str | None,
    project_id: str | None = None,
    limit: int = 5,
) -> list[dict]:
    """표 데이터 질의 intent: search structured table rows (Document.tables) instead
    of embedded text chunks. There is no vector index over tables, so ranking is
    BM25-only (bm25_rerank falls back to keyword score when "score" is absent)."""
    from app.services.bm25_service import bm25_rerank

    docs = _accessible_documents(db, user_id, collection_id, project_id=project_id)
    candidates = []
    for doc in docs:
        for table in doc.tables or []:
            rows = table.get("rows") or []
            if not rows:
                continue
            text = "\n".join(" | ".join(str(cell) for cell in row) for row in rows)
            candidates.append({
                "document_id": str(doc.id),
                "collection_id": str(doc.collection_id) if doc.collection_id else None,
                "filename": doc.original_filename,
                "page_number": table.get("page_number"),
                "text": text,
                "source_kind": "table",
            })

    if not candidates:
        return []

    ranked = bm25_rerank(query, candidates, text_field="text")[:limit]
    return _attach_collection_names(db, ranked)


def _retrieve_summary_chunks(
    db,
    user_id: str,
    query: str,
    collection_id: str | None,
    project_id: str | None = None,
    limit: int = 5,
) -> list[dict]:
    """요약 조회 intent: answer from each accessible document's stored summary
    (Document.summary) instead of retrieving individual chunks — appropriate when
    the user is asking for an overview rather than a specific fact/passage."""
    from app.services.bm25_service import bm25_rerank

    docs = _accessible_documents(db, user_id, collection_id, project_id=project_id)
    candidates = [
        {
            "document_id": str(doc.id),
            "collection_id": str(doc.collection_id) if doc.collection_id else None,
            "filename": doc.original_filename,
            "page_number": None,
            "text": doc.summary,
            "source_kind": "summary",
        }
        for doc in docs
        if doc.summary_status == "DONE" and doc.summary
    ]

    if not candidates:
        return []

    # A handful of documents in scope: their summaries are short enough to all be
    # relevant context rather than something to rank away, unlike table rows/chunks
    # which can number in the hundreds. Still cap at limit for prompt-size safety.
    if len(candidates) <= limit:
        return _attach_collection_names(db, candidates)

    ranked = bm25_rerank(query, candidates, text_field="text")[:limit]
    return _attach_collection_names(db, ranked)
