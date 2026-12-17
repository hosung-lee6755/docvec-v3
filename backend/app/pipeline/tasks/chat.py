import json
import logging
import time

from app.core.config import settings
from app.pipeline.celery_app import celery_app
from app.services.retrieval_evidence import score_evidence
from app.pipeline.tasks.support.chat_retrieval import (  # noqa: F401  (옮긴 이름을 다시 내보내 기존 import·patch 경로를 유지한다)
    _HYBRID_CANDIDATE_MULTIPLIER,
    _MMR_LAMBDA,
    _BROADEN_LIMIT,
    _accessible_collection_ids,
    _cited_documents_still_visible,
    _scope_collection_ids,
    _requested_scope_ids,
    _postfiltered_hits,
    RERANK_TEXT_FIELD,
    _rank_candidates,
    _attach_evidence,
    _accessible_documents,
    _attach_collection_names,
    _retrieve_table_chunks,
    _retrieve_summary_chunks,
)
from app.pipeline.tasks.support.chat_support import (  # noqa: F401  (옮긴 이름을 다시 내보내 기존 import·patch 경로를 유지한다)
    _ANSWER_CACHE_TTL_SECONDS,
    _ANSWER_CACHE_VERSION,
    _answer_cache_key,
    _retrieval_variant,
    _SYSTEM_PROMPT,
    EXCERPTS_OPEN,
    EXCERPTS_CLOSE,
    EXCERPT_GUARD,
    _BARE_CITATION_RE,
    _is_degenerate_answer,
    _NO_EVIDENCE_ANSWER,
    _evidence_too_weak,
    _REFLECTION_SYSTEM_PROMPT,
    _INTENT_SYSTEM_PROMPT,
    _SUMMARY_CUE_RE,
    _classify_intent,
    _with_parent_context,
    _chunk_locations,
    _without_delimiters,
    _build_context,
    _select_system_prompt,
    with_excerpt_guard,
    _verifier_model_key,
    _expanded_terms,
    _elapsed_ms,
)

logger = logging.getLogger(__name__)


def _find_api_key(db, conversation, backend: str) -> str | None:
    """A project-scoped BYOK key takes priority over the requester's personal
    key, matching the priority order used when resolving the key for
    generation itself."""
    from app.core.crypto import decrypt_secret
    from app.db.models.project_api_key import ProjectApiKey
    from app.db.models.user_api_key import UserApiKey

    key_row = None
    if conversation.project_id:
        key_row = (
            db.query(ProjectApiKey)
            .filter_by(project_id=conversation.project_id, provider=backend)
            .first()
        )
    if not key_row:
        key_row = (
            db.query(UserApiKey)
            .filter_by(user_id=conversation.user_id, provider=backend)
            .first()
        )
    return decrypt_secret(key_row.encrypted_key) if key_row else None


# Preferred (backend, model_key) pairs for the self-reflection verification
# hop specifically — cheap/fast cloud models, tried in order. Generation stays
# on whatever model_key the conversation picked (often local); only the
# grounding check is delegated to the cloud when a BYOK key makes it available.
_VERIFICATION_MODEL_PRIORITY = [("openai", "gpt-4o-mini"), ("anthropic", "claude-3-5-haiku")]


def _get_verifier_provider(db, conversation, generation_provider, generation_backend: str, chunks=None):
    if generation_backend in ("openai", "anthropic"):
        # Generation is already on a cloud model — reuse it rather than paying
        # for a second provider instantiation and a second BYOK key lookup.
        return generation_provider
    from app.services.external_model_policy import blocked_document_ids

    # 로컬 모델로 답했더라도 검증을 클라우드에 맡기면 근거가 밖으로 나간다. 등급이 높은 근거가 있으면
    # 답변을 만든 로컬 모델로 검증한다(전체 점검 2-11)
    if blocked_document_ids(db, [c.get("document_id") for c in chunks or []]):
        return generation_provider
    for backend, model_key in _VERIFICATION_MODEL_PRIORITY:
        key = _find_api_key(db, conversation, backend)
        if not key:
            continue
        try:
            from app.services.llm import get_llm_provider

            return get_llm_provider(model_key, api_key=key)
        except Exception:
            logger.exception("generate_answer: failed to init cloud verifier %s", model_key)
    return generation_provider


def _is_answer_grounded(provider, query: str, context: str, answer: str) -> bool:
    verdict = provider.generate(
        _REFLECTION_SYSTEM_PROMPT,
        [{
            "role": "user",
            "content": f"질문: {query}\n\n발췌문:\n{context}\n\n답변: {answer}\n\n평가:",
        }],
    )
    return "INSUFFICIENT" not in verdict.strip().upper()


# Number of prior Q&A pairs from the same conversation included as chat history —
# capped to bound prompt length/latency for local (CPU/GPU-bound) inference.
_MAX_HISTORY_TURNS = 3
_PROGRESS_TTL_SECONDS = 600


def _progress_writer(redis_client, chat_message_id: str):
    """심층 검색 진행 단계를 Redis에 적는 함수. 채팅 화면이 메시지를 읽을 때 함께 내려준다."""
    key = f"chat_progress:{chat_message_id}"

    def write(state: dict) -> None:
        try:
            redis_client.setex(key, _PROGRESS_TTL_SECONDS, json.dumps(state, ensure_ascii=False))
        except Exception:
            logger.warning("generate_answer: failed to write deep search progress", exc_info=True)

    return write


def _retrieve_chunks(
    db,
    user_id: str,
    query: str,
    collection_id: str | None,
    project_id: str | None = None,
    limit: int | None = None,
    record_stats: bool = True,
) -> list[dict]:
    """권한 범위 안에서 질문에 맞는 청크를 찾는다. 범위가 컬렉션 하나면 그 컬렉션의 검색 설정
    (방식, 근거 수, MMR, 재순위, 벡터 비중)을 따른다(v3 마일스톤 6). limit을 넘기면 근거 수만 바꾼다.
    record_stats=False는 골든 평가처럼 사용자 질의가 아닌 검색에서 청크 조회 통계를 남기지 않는다."""
    from app.db.models.collection import Collection
    from app.services.bm25_service import bm25_rerank
    from app.services.dictionary_service import ensure_dictionary_cache_sync, expand_query
    from app.services.embedding import get_embedding_provider
    from app.services.lexical_index import hybrid_query_vector
    from app.services.qdrant_service import qdrant_service
    from app.services.search_settings import collection_search_settings_sync

    from app.services.access_policy import (
        build_access_context_sync,
        load_document_facts_sync,
        qdrant_access_filter,
        retrievable_document_ids,
    )

    scope = _scope_collection_ids(db, user_id, collection_id, project_id)
    if not scope:
        return []

    # v3 권한: 검색 단계에서 보안등급·ACL로 거르고, 리랭킹·LLM에 넣기 전에 Postgres
    # 기준으로 다시 확인한다(페이로드 동기화가 늦어도 근거·인용으로 새지 않게 — fail-closed).
    ctx = build_access_context_sync(db, user_id)
    search = collection_search_settings_sync(db, collection_id)
    limit = limit or search.top_k
    # 사전의 검색어 확장(SEARCH_EXPAND)을 검색 화면과 똑같이 쓴다. 재순위는 원래 질문으로 판단한다.
    # 사전을 읽지 못해도 검색은 원래 질문으로 계속한다(마일스톤 6 이전에는 사전 없이 찾았다)
    try:
        ensure_dictionary_cache_sync(db)
        search_query, _added = expand_query(query)
    except Exception:  # noqa: BLE001
        logger.exception("query expansion failed; searching with the original query")
        search_query = query
    provider = get_embedding_provider()
    vector = provider.embed([search_query])[0]
    # 키워드 색인 후보를 더한다(전체 점검 1-1). 벡터 후보에 못 든 품번·조항 번호를 찾기 위해서다
    lexical = hybrid_query_vector(search_query, search.mode)
    wanted = limit * _HYBRID_CANDIDATE_MULTIPLIER

    def allowed_only(found: list[dict]) -> list[dict]:
        if not found:
            return found
        facts = load_document_facts_sync(db, {h["payload"].get("document_id") for h in found})
        allowed = retrievable_document_ids(ctx, facts)
        return [h for h in found if h["payload"].get("document_id") in allowed]

    if settings.acl_filter_mode == "postfilter":
        hits = _postfiltered_hits(
            vector, lexical, search.diversify, wanted, _requested_scope_ids(db, collection_id, project_id), allowed_only,
        )
    else:
        hits = allowed_only(qdrant_service.search(
            collection=settings.qdrant_collection_name,
            vector=vector,
            limit=wanted,
            with_vectors=search.diversify,
            query_filter=qdrant_access_filter(ctx, scope),
            lexical=lexical,
            lexical_scope=scope,
        ))

    if hits:
        from app.services.chunk_stats import record_hits
        from app.services.reranker import cross_encoder_rerank

        candidates = [
            {
                "id": h["id"],
                "text": h["payload"].get("text", ""),
                # Contextual BM25 — falls back to plain text for points indexed
                # before this field existed (see rag_store's storage_blocks.py).
                "bm25_text": h["payload"].get("index_text") or h["payload"].get("text", ""),
                "score": h["score"],
                "vector": h.get("vector"),
                "payload": h["payload"],
            }
            for h in hits
        ]
        ranked = _rank_candidates(query, search_query, candidates, search, limit, bm25_rerank, cross_encoder_rerank)
        hits = [
            {
                "id": c["id"],
                "score": c.get("rerank_score", c.get("final_score", c["score"])),
                "payload": c["payload"],
                "evidence": {"scores": score_evidence(c)},
            }
            for c in ranked
        ]
        if record_stats:
            record_hits([h["id"] for h in hits])
        _attach_evidence(db, search_query, hits)

    hit_collection_ids = {h["payload"].get("collection_id") for h in hits}
    hit_collection_ids.discard(None)
    collection_names: dict[str, str] = {}
    if hit_collection_ids:
        rows = db.query(Collection.id, Collection.name).filter(
            Collection.id.in_(hit_collection_ids)
        ).all()
        collection_names = {str(row[0]): row[1] for row in rows}

    return [
        {
            "document_id": h["payload"].get("document_id"),
            "collection_id": h["payload"].get("collection_id"),
            "collection_name": collection_names.get(h["payload"].get("collection_id")),
            "filename": h["payload"].get("filename"),
            "page_number": h["payload"].get("page_number"),
            "text": h["payload"].get("text", ""),
            "source_kind": "chunk",
            "chunk_ref": str(h["id"]),
            "score": h["score"],
            "evidence": h.get("evidence"),
        }
        for h in hits
    ]


@celery_app.task(name="tasks.generate_answer", queue="llm", bind=True, max_retries=2)
def generate_answer(self, chat_message_id: str) -> dict:
    from app.db.models.answer_trace import (
        GROUNDING_FAILED,
        GROUNDING_PASSED,
        GROUNDING_REFUSED,
        GROUNDING_SKIPPED,
    )
    from app.db.models.chat_conversation import ChatConversation
    from app.db.models.chat_message import ChatMessage
    from app.db.models.project import Project
    from app.db.models.user import User
    from app.db.session import get_sync_db
    from app.services.answer_trace import record_answer_trace
    from app.services.llm import LLM_MODEL_REGISTRY, get_llm_provider
    from app.services.external_model_policy import blocked_document_ids, ensure_external_allowed, is_external_backend

    started = time.monotonic()
    db = get_sync_db()
    # 답변 추적 기록(v3 마일스톤 2)에 넣을 사실을 단계마다 모은다. 실패 경로에서도
    # 그때까지 알게 된 사실로 기록을 남기기 위해서다.
    trace: dict = {}
    try:
        msg = db.get(ChatMessage, chat_message_id)
        if msg is None:
            return {"chat_message_id": chat_message_id, "status": "NOT_FOUND"}

        conversation = db.get(ChatConversation, msg.conversation_id)
        if conversation is None:
            raise ValueError(f"Conversation not found: {msg.conversation_id}")

        msg.status = "GENERATING"
        db.commit()

        import redis

        from app.services.access_policy import build_access_context_sync

        collection_id_str = str(conversation.collection_id) if conversation.collection_id else None
        project_id_str = str(conversation.project_id) if conversation.project_id else None
        requester = db.get(User, conversation.user_id)
        trace.update(
            query=msg.query,
            chat_message_id=chat_message_id,
            conversation_id=str(conversation.id),
            user=requester,
            scope_collection_id=collection_id_str,
            scope_project_id=project_id_str,
            model_key=conversation.model_key,
            channel=conversation.channel or "web",
            access_token_id=str(conversation.access_token_id) if conversation.access_token_id else None,
            mode=msg.mode or "standard",
        )
        is_deep = trace["mode"] == "deep"

        redis_client = redis.from_url(settings.redis_url)
        access_ctx = build_access_context_sync(db, str(conversation.user_id))
        trace["access_ctx"] = access_ctx
        cache_key = _answer_cache_key(
            msg.query,
            collection_id_str,
            project_id_str,
            conversation.model_key,
            access_ctx.fingerprint(),
            mode=trace["mode"],
            variant=_retrieval_variant(db, collection_id_str),
        )
        # 평가(channel="eval")는 지금 색인 상태로 만든 답을 재야 하므로 캐시를 읽지도 쓰지도 않는다
        use_cache = (conversation.channel or "web") != "eval"
        cached = redis_client.get(cache_key) if use_cache else None
        cached_payload = json.loads(cached) if cached else None
        if cached_payload and not _cited_documents_still_visible(db, access_ctx, cached_payload):
            # 캐시 이후 인용 문서의 등급·ACL이 바뀌었다 — 낡은 답변을 버리고 새로 만든다.
            redis_client.delete(cache_key)
            cached_payload = None
        if cached_payload:
            msg.answer = cached_payload["answer"]
            msg.citations = cached_payload["citations"]
            msg.agent_steps = cached_payload.get("agent_steps")
            msg.expanded_terms = cached_payload.get("expanded_terms")
            trace["agent_steps"] = msg.agent_steps
            msg.status = "DONE"
            record_answer_trace(
                db, **trace, status="DONE", answer=msg.answer, chunks=msg.citations or [],
                cache_hit=True, latency_ms=_elapsed_ms(started),
            )
            db.commit()
            return {"chat_message_id": chat_message_id, "status": "DONE", "cached": True}

        spec = LLM_MODEL_REGISTRY.get(conversation.model_key)
        if spec is None:
            raise ValueError(f"Unknown model: {conversation.model_key}")
        trace["provider"] = spec["backend"]

        api_key = None
        if spec["backend"] in ("openai", "anthropic"):
            api_key = _find_api_key(db, conversation, spec["backend"])
            if not api_key:
                raise ValueError(f"{spec['backend']} API 키가 등록되어 있지 않습니다")

        provider = get_llm_provider(conversation.model_key, api_key=api_key)

        # Route to one of three retrieval strategies based on what the query is
        # actually asking for — see _classify_intent's docstring/prompt for the
        # 3-way split (문서 검색 / 표 데이터 질의 / 요약 조회).
        subquestions: list[str] = [msg.query]
        agent_steps: dict | None = None
        progress = _progress_writer(redis_client, chat_message_id)
        if is_deep:
            # 심층 검색(v3 마일스톤 5): 의도 분류 대신 질문을 나눠 하위 질문마다 찾는다.
            # 모든 검색은 권한 필터가 걸린 _retrieve_chunks를 지난다.
            from app.services.agentic.deep_search import run_deep_search

            trace["intent"] = "deep"
            retrieval_fn = _retrieve_chunks
            deep = run_deep_search(
                provider, msg.query,
                lambda q, limit: _retrieve_chunks(
                    db, str(conversation.user_id), q, collection_id_str, project_id=project_id_str, limit=limit,
                ),
                progress,
            )
            chunks, subquestions, agent_steps = deep.chunks, deep.subquestions, dict(deep.steps)
            # 종합이나 확인 단계에서 실패해도 어디까지 찾았는지 추적에 남도록 바로 붙인다
            trace["agent_steps"] = agent_steps
            progress({"phase": "answering", "subquestions": subquestions})
        else:
            intent = _classify_intent(provider, msg.query)
            trace["intent"] = intent
            # 표 질문도 청크 검색을 먼저 쓴다. 표는 표 청크로도 색인되어 있어서 하이브리드 검색과 재순위를
            # 거쳐 찾을 수 있다. 예전에는 표 목록을 키워드 점수만으로 골라, 분류기가 사실 질문을 표 질문으로
            # 잘못 고르면 엉뚱한 표가 근거가 됐고 인용에 청크 id가 없어 원문 위치도 보여 줄 수 없었다
            # (2026-11-17 실측: 7B 분류기는 골든 질의 7개를 모두 표 질문으로 골랐다).
            retrieval_fn = _retrieve_summary_chunks if intent == "summary_lookup" else _retrieve_chunks
            fallback_fn = _retrieve_table_chunks if intent == "table_query" else _retrieve_chunks

            chunks = retrieval_fn(
                db, str(conversation.user_id), msg.query, collection_id_str, project_id=project_id_str
            )
            if not chunks and fallback_fn is not retrieval_fn:
                # 요약이 없는 문서에서 근거 0건으로 답을 지어내지 않도록 일반 검색으로 다시 찾는다. 분류기가
                # 사실 질문을 요약 조회로 잘못 고를 때도 이 길로 구제된다. 표 질문은 청크 검색이 비었을 때
                # 표 목록에서 한 번 더 찾는다.
                logger.info(
                    "generate_answer: intent retrieval found nothing, trying the fallback retrieval",
                    extra={"chat_message_id": chat_message_id, "intent": intent},
                )
                retrieval_fn = fallback_fn
                chunks = retrieval_fn(
                    db, str(conversation.user_id), msg.query, collection_id_str, project_id=project_id_str
                )
            # 상위 몇 건을 무조건 근거로 넣으면 질문과 무관한 문서가 섞여 답에 엉뚱한 내용이 붙는다
            # (2026-11-12 "연차 정보 알려줘"에 영업 실적이 붙던 문제). 심층 검색과 같은 기준으로 뺀다
            from app.services.agentic.deep_search import prune_unrelated

            chunks = prune_unrelated(chunks)
        if _evidence_too_weak(db, collection_id_str, chunks):
            # 근거가 약하면 LLM을 부르지 않는다. 지어낸 답을 막는다(R4). 캐시에 남기지 않아 기준을 바꾸면 바로 답한다
            msg.answer, msg.citations, msg.agent_steps = _NO_EVIDENCE_ANSWER, [], agent_steps
            msg.status = "DONE"
            trace["agent_steps"] = agent_steps
            record_answer_trace(
                db, **trace, status="DONE", answer=msg.answer, chunks=chunks, grounding=GROUNDING_REFUSED,
                latency_ms=_elapsed_ms(started),
            )
            db.commit()
            try:
                redis_client.delete(f"chat_partial:{chat_message_id}", f"chat_progress:{chat_message_id}")
            except Exception:
                pass
            return {"chat_message_id": chat_message_id, "status": "DONE", "refused": True}
        chunks = _with_parent_context(db, chunks, collection_id_str)
        if is_external_backend(spec["backend"]):
            ensure_external_allowed(db, chunks)
        msg.expanded_terms = _expanded_terms(db, msg.query)
        answer_started = time.monotonic()
        context = _build_context(chunks)

        prior_messages = (
            db.query(ChatMessage)
            .filter(
                ChatMessage.conversation_id == conversation.id,
                ChatMessage.id != msg.id,
                ChatMessage.status == "DONE",
            )
            .order_by(ChatMessage.created_at)
            .all()
        )[-_MAX_HISTORY_TURNS:]

        history_messages: list[dict[str, str]] = []
        for h in prior_messages:
            history_messages.append({"role": "user", "content": h.query})
            history_messages.append({"role": "assistant", "content": h.answer or ""})

        project = db.get(Project, conversation.project_id) if conversation.project_id else None
        prompt_source, system_prompt = _select_system_prompt(project, requester)
        trace.update(system_prompt_source=prompt_source, system_prompt=system_prompt)

        # Polling-based streaming: the worker mirrors partial output into Redis
        # and the message API surfaces it while status is GENERATING, so the
        # 1.5s frontend poll renders text as it's produced instead of waiting
        # for the full answer.
        partial_key = f"chat_partial:{chat_message_id}"

        def _write_partial(text_so_far: str) -> None:
            try:
                redis_client.setex(partial_key, 300, text_so_far)
            except Exception:
                pass

        def _user_content(ctx: str) -> str:
            if is_deep:
                from app.services.agentic.deep_search import synthesis_message, unanswered_indexes

                return synthesis_message(msg.query, subquestions, ctx, unanswered_indexes(agent_steps))
            return f"질문: {msg.query}\n\n발췌문:\n{ctx}"

        def _generate(ctx: str) -> str:
            messages = [*history_messages, {"role": "user", "content": _user_content(ctx)}]
            result = provider.generate_stream(system_prompt, messages, _write_partial)
            if _is_degenerate_answer(result):
                logger.warning(
                    "generate_answer: degenerate citation-only output, retrying",
                    extra={"chat_message_id": chat_message_id, "answer": result},
                )
                retry_messages = [
                    *messages,
                    {"role": "assistant", "content": result},
                    {
                        "role": "user",
                        "content": (
                            "방금 답변은 인용 번호만 있고 설명 문장이 없습니다. "
                            "발췌문 내용을 바탕으로 완전한 문장으로 다시 설명해 주세요."
                        ),
                    },
                ]
                result = provider.generate(system_prompt, retry_messages)
            return result

        answer = _generate(context)
        if agent_steps is not None:
            agent_steps["timings_ms"]["answer"] = _elapsed_ms(answer_started)
            progress({"phase": "verifying", "subquestions": subquestions})
        verify_started = time.monotonic()

        # Agentic self-reflection: verify the answer is grounded in what was
        # retrieved. If not, broaden retrieval once and regenerate — capped at
        # exactly one extra hop so a persistently ungrounded question can't loop.
        verifier = _get_verifier_provider(db, conversation, provider, spec["backend"], chunks)
        grounding = GROUNDING_SKIPPED
        broadened = False
        if chunks:
            trace["verifier_model"] = _verifier_model_key(
                verifier, provider, conversation.model_key
            )
            grounded = _is_answer_grounded(verifier, msg.query, context, answer)
            grounding = GROUNDING_PASSED if grounded else GROUNDING_FAILED
            # 심층 검색은 이미 하위 질문별로 보강 검색을 했으므로 다시 넓혀 찾지 않는다(지연 상한)
            if not grounded and not is_deep:
                logger.info(
                    "generate_answer: reflection flagged ungrounded answer, broadening retrieval once",
                    extra={"chat_message_id": chat_message_id},
                )
                broadened_chunks = retrieval_fn(
                    db, str(conversation.user_id), msg.query, collection_id_str,
                    project_id=project_id_str, limit=_BROADEN_LIMIT,
                )
                from app.services.agentic.deep_search import prune_unrelated

                broadened_chunks = _with_parent_context(db, prune_unrelated(broadened_chunks), collection_id_str)
                if broadened_chunks and is_external_backend(spec["backend"]) and blocked_document_ids(
                    db, [c.get("document_id") for c in broadened_chunks]
                ):
                    # 넓힌 근거에 외부로 보낼 수 없는 문서가 섞였다. 넓히기 전의 답을 그대로 둔다
                    broadened_chunks = []
                if broadened_chunks:
                    chunks = broadened_chunks
                    context = _build_context(chunks)
                    answer = _generate(context)
                    broadened = True

        usage = getattr(provider, "last_usage", None)
        if usage:
            from app.db.models.llm_usage_log import LLMUsageLog
            from app.services.llm import estimate_cost_usd

            db.add(
                LLMUsageLog(
                    user_id=str(conversation.user_id),
                    project_id=project_id_str,
                    conversation_id=str(conversation.id),
                    provider=spec["backend"],
                    model_key=conversation.model_key,
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    estimated_cost_usd=estimate_cost_usd(
                        conversation.model_key, usage["input_tokens"], usage["output_tokens"]
                    ),
                )
            )

        locations = _chunk_locations(db, chunks)
        msg.answer = answer
        msg.citations = [
            {
                "index": i + 1,
                "document_id": c["document_id"],
                "collection_id": c.get("collection_id"),
                "collection_name": c.get("collection_name"),
                "filename": c["filename"],
                "page_number": c.get("page_number"),
                "text": c["text"],
                "evidence": c.get("evidence"),
                # 원문에서 근거 자리를 표시할 때 쓴다(전체 점검 1-7). 예전 답변에는 없다
                "chunk_id": c.get("chunk_ref") if c.get("source_kind", "chunk") == "chunk" else None,
                # 절 경로와 끝 쪽(2026-11-17): 쪽 번호만으로는 문서 안의 자리를 알 수 없다
                "section_path": locations.get(str(c.get("chunk_ref")), (None, None))[0],
                "page_end": locations.get(str(c.get("chunk_ref")), (None, None))[1],
            }
            for i, c in enumerate(chunks)
        ]
        # 인용 구절 확인(V1): [n]이 붙은 문장의 구절이 n번 발췌문에 실제로 있는지 문자열로 본다
        from app.services.citation_quote import check_citations

        msg.citations = [
            {**citation, "quote_check": check}
            for citation, check in zip(msg.citations, check_citations(answer, chunks), strict=True)
        ]
        if agent_steps is not None:
            agent_steps["timings_ms"]["verify"] = _elapsed_ms(verify_started)
        msg.agent_steps = agent_steps
        trace["agent_steps"] = agent_steps
        msg.status = "DONE"
        record_answer_trace(
            db, **trace, status="DONE", answer=answer, chunks=chunks, grounding=grounding,
            broadened=broadened, usage=usage, latency_ms=_elapsed_ms(started),
        )
        db.commit()

        try:
            redis_client.delete(partial_key, f"chat_progress:{chat_message_id}")
        except Exception:
            pass

        try:
            # 근거 확인에 실패한 답은 저장하지 않는다. 저장하면 같은 질문에 틀린 답이 캐시 수명 동안 계속 나간다
            if use_cache and grounding != GROUNDING_FAILED:
                redis_client.setex(
                    cache_key,
                    _ANSWER_CACHE_TTL_SECONDS,
                    json.dumps({"answer": msg.answer, "citations": msg.citations, "agent_steps": msg.agent_steps,
                                "expanded_terms": msg.expanded_terms}),
                )
        except Exception:
            logger.exception("generate_answer: failed to write answer cache")

        return {"chat_message_id": chat_message_id, "status": "DONE"}

    except Exception as exc:
        logger.exception(
            "generate_answer failed", extra={"chat_message_id": chat_message_id}
        )
        db.rollback()
        try:
            msg = db.get(ChatMessage, chat_message_id)
            if msg:
                msg.status = "FAILED"
                msg.error_message = str(exc)[:500]
                if "query" in trace:
                    record_answer_trace(
                        db, **trace, status="FAILED", error_message=str(exc),
                        latency_ms=_elapsed_ms(started),
                    )
                db.commit()
        except Exception:
            logger.exception("generate_answer: failed to record failure state")
        try:
            import redis

            redis.from_url(settings.redis_url).delete(
                f"chat_partial:{chat_message_id}", f"chat_progress:{chat_message_id}",
            )
        except Exception:
            logger.warning("generate_answer: failed to clear progress keys", exc_info=True)
        return {"chat_message_id": chat_message_id, "status": "FAILED", "error": str(exc)}
    finally:
        db.close()


# 검색 화면의 재순위(2026-11-27). API 프로세스에는 교차 인코더를 올리지 않으므로(CPU 에서 쌍 하나에 수 초) 모델이
# 이미 올라 있는 worker-embed(llm 큐)에 점수만 맡긴다. API 는 시간 제한 안에 답이 없으면 재순위 없이 결과를 낸다.
@celery_app.task(name="tasks.rerank_texts", queue="llm")
def rerank_texts(query: str, texts: list[str]) -> list[float] | None:
    from app.services.reranker import score_texts

    return score_texts(query, texts)
