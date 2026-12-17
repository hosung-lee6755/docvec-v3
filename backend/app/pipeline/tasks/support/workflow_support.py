"""워크플로우 실행이 쓰는 보조 함수: 간선 조건 비교, 캐시 키, 오류 문구, 문서 실패 처리, 분석 버전 고르기 (workflow.py에서 분리)."""

import hashlib
import json
import logging
import re


logger = logging.getLogger(__name__)


# 대용량 산출물은 인라인 대신 MinIO artifacts 버킷에 저장 (통합 설계서 §2.3).
_ARTIFACT_INLINE_THRESHOLD_BYTES = 16_000

# 실행 중 블록 -> Document.status 파생 매핑 (통합 설계서 §7.2). 현재 등록된 11개
# 블록 타입은 이 매핑에 없으므로 지금은 사실상 no-op — Phase 3+에서 신규 블록
# 타입이 추가되는 즉시 실행기 재수정 없이 자동으로 작동한다.
_STATUS_FOR_BLOCK_TYPE: dict[str, str] = {
    "file_validate": "VALIDATING",
    "format_detect": "VALIDATING",
    "text_extract": "PARSING",
    "ocr": "PARSING",
    "structure_analyze": "STRUCTURING",
    "text_clean": "REFINING",
    "stopword": "NORMALIZING",
    "synonym": "NORMALIZING",
    "user_dict": "NORMALIZING",
    "pii_detect": "MASKING",
    "chunk_split": "CHUNKING",
    "quality_check": "VALIDATING",
    "rag_store": "EMBEDDING",
}


# GPU 모델을 쓰는 블록: rag_store는 임베딩, 분석 블록 넷은 로컬 LLM(qwen2.5-3b)을 호출하고,
# output은 요약을 저장한 뒤 요약 인덱스용으로 BGE-M3 임베딩을 호출한다.
_GPU_BLOCK_TYPES = frozenset({
    "rag_store", "summarize", "extract_keywords", "classify", "extract_entities", "output",
})


def step_queue_for_block(block) -> str:
    """어느 블록이 GPU 모델(임베딩·로컬 LLM)을 쓰는지에 따라 실행 큐를 나눈다 —
    rag_store, 분석 블록(요약/키워드/분류/개체), output(요약 인덱스)은 항상, chunk_split은
    strategy=semantic일 때만 모델을 호출한다. 이 블록들을 별도의 'embed' 큐로 보내면 worker-embed
    컨테이너(concurrency=1)가 순차 실행해, 프로세스마다 모델 사본을 올려 GPU 메모리 하나를
    여러 워커 슬롯이 동시에 점유하며 서로 밀어내는 경합(CUDA launch failure)을 막는다."""
    if block.block_type in _GPU_BLOCK_TYPES:
        return "embed"
    if block.block_type == "text_extract":
        # Docling 레이아웃·표 모델과 EasyOCR이 GPU를 쓴다(문서 하나에 약 1.2GB). 임베딩·LLM과 같은
        # 프로세스에 두면 긴 문서 추출 동안 채팅이 멈추므로 worker-extract로 따로 보낸다
        return "extract"
    if block.block_type == "chunk_split" and (block.config or {}).get("strategy") == "semantic":
        return "embed"
    return "normal"


def _evaluate_condition(condition: dict | None, output: dict) -> bool:
    if condition is None:
        return True
    return _same_value(output.get(condition.get("output_field")), condition.get("equals"))


def _same_value(actual: object, expected: object) -> bool:
    """조건 값 비교. 파이썬은 True == 1, False == 0이라 불리언과 숫자를 구분하지 않으면
    "참"으로 건 조건이 숫자 1에도 걸린다. 불리언은 불리언끼리만 같다고 본다."""
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    return actual == expected


def _serialize(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, default=str).encode()


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# These 3 block types read dictionary_entries as of WorkflowRun.dictionary_version
# (통합 설계서 §5) — their cache key must fold that version in so an edited
# dictionary busts the cache for exactly these blocks, per §2.4's cache key
# formula ("... + 사전 버전(사전 블록만) + ..."). Every other block type ignores
# the dictionary entirely, so including it there would only cause needless
# cache misses whenever anyone edits an unrelated dictionary entry.
_DICTIONARY_BLOCK_TYPES = frozenset({"stopword", "synonym", "user_dict", "pii_detect"})
# skip_review only changes quality_check's requires_review decision (9항목
# 펀치리스트 #1) — scoped the same way dictionary_version is scoped to
# _DICTIONARY_BLOCK_TYPES below, so it doesn't perturb every other block's
# cache key.
_REVIEW_GATED_BLOCK_TYPES = frozenset({"quality_check"})

# BlockExecutionCache is a cross-run, content-addressed cache — safe ONLY for
# block types whose real DB side effect lives on the Document row itself
# (text_extract's parsed_text/elements/images/tables/etc.), since that row
# already holds the correct final state no matter which run last wrote it.
# Every other block type persists rows scoped by run_id (structure_analyze ->
# DocumentNode, text_clean/user_dict/synonym/stopword -> CleaningChange/
# DictionaryApplication, pii_detect -> PiiDetection, chunk_split ->
# DocumentChunk, quality_check -> QualityReport, ...) — a cache hit from an
# EARLIER run would silently skip creating rows under the CURRENT run_id,
# leaving every doc.active_run_id-scoped query (구조/정제 비교/사전 적용/
# 민감정보 tabs) empty even though the step shows COMPLETED. This bug occurs
# when text_extract through pii_detect are cache hits from an earlier run and
# write nothing under the current run_id, while later blocks like chunk_split
# execute normally. Deny-by-default so a newly added block type is safe
# until explicitly added here.
_CACHE_SAFE_BLOCK_TYPES = frozenset({"file_validate", "format_detect", "text_extract"})


def _compute_cache_key(
    document_id: str | None,
    input_hash: str,
    block_type: str,
    block_version: str,
    config: dict,
    dictionary_version: int | None = None,
    skip_review: bool = False,
    file_hash: str | None = None,
) -> str:
    # file_hash(원본 체크섬)는 같은 document_id의 원본이 교체돼도(재업로드/복원)
    # 이전 내용의 캐시 출력을 재사용하지 않도록 키에 섞는다 — 엔트리 블록은 상류
    # 출력이 없어 input_hash만으로는 원본 변경을 감지할 수 없다.
    # document_id is required even though most blocks derive their output from
    # upstream_outputs: an entry block (e.g. file_validate) has NO upstream, so
    # its input_hash is identical ({} serialized) across every document — without
    # document_id, two unrelated documents' entry-block runs would collide on
    # the same cache key and each would replay the other's cached output.
    config_hash = _hash_bytes(_serialize(config or {}))
    dict_version_part = dictionary_version if block_type in _DICTIONARY_BLOCK_TYPES else None
    skip_review_part = skip_review if block_type in _REVIEW_GATED_BLOCK_TYPES else None
    return _hash_bytes(
        f"{document_id}:{input_hash}:{block_type}:{block_version}:{config_hash}:"
        f"{dict_version_part}:{skip_review_part}:{file_hash}".encode()
    )


def _update_document_status(db, run, block_type: str) -> None:
    from app.db.models.document import Document

    new_status = _STATUS_FOR_BLOCK_TYPE.get(block_type)
    if new_status is None or not run.document_id:
        return
    doc = db.get(Document, run.document_id)
    if doc is not None:
        doc.status = new_status
        db.commit()


_HANGUL_RE = re.compile(r"[가-힣]")

# 알려진 라이브러리/드라이버 예외 문자열 패턴 -> 한글 안내 문구. 원문에 없으면
# _localize_error_message가 일반 안내 문구로 대체한다.
_KNOWN_ERROR_PATTERNS: list[tuple[str, str]] = [
    (
        "NUL (0x00)",
        "추출된 문서 텍스트에 데이터베이스가 저장할 수 없는 문자(NUL)가 포함되어 있어 처리에 실패했습니다.",
    ),
    ("TimeLimitExceeded", "처리 시간 제한을 초과하여 작업이 중단되었습니다."),
    ("SoftTimeLimitExceeded", "처리 시간 제한을 초과하여 작업이 중단되었습니다."),
]


def _localize_error_message(exc: Exception) -> str:
    """워커 내부에서 잡히는 예외(SQLAlchemy/DB 드라이버/셀러리 등 라이브러리 예외)의
    원문은 영어라, Document/WorkflowRun/WorkflowRunStep.error_message에 그대로
    노출하면 사용자가 읽을 수 없다. 우리 블록 코드가 이미 한글로
    직접 작성한 BlockExecutionError 메시지(대부분의 경우)는 한글이 포함돼 있으므로
    그대로 통과시키고, 그 외(알려진 패턴 또는 순수 영어 라이브러리 예외)만 번역한다.
    원본 예외는 이 함수 호출 후에도 그대로 raise되어 워커 로그에 남으므로, 여기서
    기술적 세부사항을 생략해도 진단 정보가 소실되지는 않는다."""
    text = str(exc)
    for marker, korean_message in _KNOWN_ERROR_PATTERNS:
        if marker in text:
            return korean_message
    if _HANGUL_RE.search(text):
        return text
    # 알려진 패턴에도 없고 한글도 없는 예외는 그동안 이 안내 문구 하나로 완전히
    # 뭉개버려, 워커가 재시작되어 로그가 사라지면 원인을 영영 알 수 없었다
    # (2026-07-29 classify 블록 실패 건에서 실측 확인 — 워커 재시작 이후 원본
    # 예외 정보가 로그에도, Document.error_message에도 남아있지 않았다).
    # 사용자 안내 문구는 유지하되 예외 타입 + 원문 일부를 덧붙여 DB 자체에
    # 최소한의 진단 단서를 남긴다.
    detail = f"{type(exc).__name__}: {text}"[:200]
    return f"처리 중 예기치 않은 오류가 발생했습니다. 문제가 반복되면 관리자에게 문의하세요. [{detail}]"


_LIVE_RUN_STATUSES = ("QUEUED", "RUNNING", "WAITING_REVIEW")


def _fail_document(db, run, error_message: str) -> None:
    """Mirrors the retired fixed pipeline's failure behavior (parse_document/
    continue_processing always set Document.status="FAILED" on error) so the
    document list/detail UI still surfaces workflow-driven failures.

    Defect 3: Guard active_run_id 갱신 — 늦게 도착한 이전 run이 최신 run을
    덮어쓰면 안 됨. _maybe_complete_run과 동일한 guard를 적용."""
    from app.db.models.document import Document

    from app.db.models.workflow_run import WorkflowRun

    if not run.document_id:
        return
    doc = db.get(Document, run.document_id)
    if doc is None:
        return
    # 문서가 다른 run을 아직 진행 중으로 가리키면(재처리 등) 늦게 실패한 옛 run이
    # 문서 상태/오류/active_run_id 어느 것도 건드리면 안 된다 (Defect 3).
    # 가리키는 run이 이미 끝났거나 사라졌다면 stale 포인터이므로 이 run으로 바로잡는다
    # (AUTO_ANALYSIS run 실패 시에도 active_run_id가 실패한 run을 가리켜야 한다).
    if doc.active_run_id is not None and str(doc.active_run_id) != str(run.id):
        other = db.get(WorkflowRun, doc.active_run_id)
        if other is not None and other.status in _LIVE_RUN_STATUSES:
            return
    doc.status = "FAILED"
    doc.error_message = error_message[:500]
    doc.active_run_id = run.id
    # 올린 사람과 관리자에게 알린다(전체 점검 2-7). 알림 오류는 처리를 막지 않는다
    from app.services.notifications import notify_document_failed

    notify_document_failed(db, doc, error_message)


# 시스템 표준 분석 워크플로우의 고정 ID(마이그레이션 b9d1f3a5c7e9 가 만든다). 프로젝트가 없는 분석 워크플로우를
# 모두 표준으로 보면 프로젝트 없이 만든 다른 워크플로우를 잘못 고를 수 있어 ID 로 찾는다
STANDARD_ANALYSIS_WORKFLOW_ID = "00000000-0000-0000-0000-0000000000e1"


def _document_analysis_version(db, document, collection):
    """업로드 때 문서에 고른 분석 워크플로우의 최신 게시 버전(2026-11-24). 고른 것이 없거나, 지워졌거나, 분석 종류가
    아니거나, 지금 컬렉션의 프로젝트에서 쓸 수 없거나(옮겨진 문서), 게시된 버전이 없으면 None 이다."""
    from app.db.models.workflow import WorkflowDefinition, WorkflowVersion
    from app.services.workflow_scope import fits_project

    chosen_id = getattr(document, "analysis_workflow_id", None) if document is not None else None
    if not chosen_id:
        return None
    workflow = db.get(WorkflowDefinition, chosen_id)
    project_id = collection.project_id if collection is not None else None
    if workflow is None or workflow.kind != "ANALYSIS" or not fits_project(workflow.project_id, project_id):
        logger.warning("문서에 고른 분석 워크플로우를 쓸 수 없어 컬렉션 기본을 씁니다", extra={"document_id": str(document.id)})
        return None
    return db.query(WorkflowVersion).filter(
        WorkflowVersion.workflow_id == workflow.id, WorkflowVersion.published_at.isnot(None)
    ).order_by(WorkflowVersion.version_number.desc()).first()


def _resolve_analysis_version(db, collection, document=None):
    """전처리가 끝난 문서를 분석할 워크플로우 버전. 컬렉션의 기본 분석 워크플로우(고정 버전 또는 최신 게시 버전)가
    먼저이고, 없으면 시스템 표준 분석 워크플로우(STANDARD_ANALYSIS_WORKFLOW_ID)의 최신 게시 버전이다. 업로드가 전처리
    워크플로우를 고르는 순서(_resolve_preprocess_version_id)와 같다.

    예전(2026-11-16~11-20)에는 분석 워크플로우가 없으면 워크플로우 밖에서 요약·메타데이터 작업을 직접 보냈다.
    처리 이력에 남지 않고 화면에서 고칠 수도 없었으며, 컬렉션 화면의 "지정하면 요약·키워드가 생긴다"는 안내와도
    어긋났다(사용자 검토). 표준 분석 워크플로우가 같은 일(요약, 키워드, 분류, 저장)을 한다.

    업로드 때 문서에 고른 분석 워크플로우가 있으면 그것이 가장 먼저다(2026-11-24, _document_analysis_version)."""
    from app.db.models.workflow import WorkflowDefinition, WorkflowVersion

    chosen = _document_analysis_version(db, document, collection)
    if chosen is not None:
        return chosen
    if collection is not None and collection.default_analysis_workflow_id:
        query = db.query(WorkflowVersion).filter(WorkflowVersion.workflow_id == collection.default_analysis_workflow_id)
        if collection.default_analysis_workflow_version is not None:
            return query.filter(
                WorkflowVersion.version_number == collection.default_analysis_workflow_version
            ).first()
        return query.filter(WorkflowVersion.published_at.isnot(None)).order_by(
            WorkflowVersion.version_number.desc()
        ).first()

    standard = db.get(WorkflowDefinition, STANDARD_ANALYSIS_WORKFLOW_ID)
    if standard is None:
        logger.warning("표준 분석 워크플로우가 없어 분석을 건너뜁니다")
        return None
    return db.query(WorkflowVersion).filter(
        WorkflowVersion.workflow_id == standard.id, WorkflowVersion.published_at.isnot(None)
    ).order_by(WorkflowVersion.version_number.desc()).first()


def _forget_summary_index(document_id: str) -> None:
    """요약을 비운 문서를 요약 검색에서 뺀다. 색인 서버가 잠시 안 돼도 분석은 이어 간다."""
    from app.services import summary_index

    try:
        summary_index.delete_document_summary(document_id)
    except Exception:
        logger.exception("summary index delete failed", extra={"document_id": document_id})
