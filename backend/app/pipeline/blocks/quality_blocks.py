"""품질 검증(quality_check) 블록 겸 검토 게이트 — 통합 설계서 §3.3⑫/§7.4.

파일/텍스트/구조/사전/분할 5개 수준의 지표를 이번 run이 만든 데이터(Document/
DocumentNode/DocumentChunk/DictionaryApplication)에서 직접 계산해 QualityReport
행을 쓴다. 문서 파싱 고도화 Phase 4에서 세 지표가 새로 추가됐다 —
`Document.ocr_page_confidence`(Phase 3)로 페이지 단위 `failed_pages`를,
`Document.tables[*]["detected_as"]`(Phase 3)로 암시적 표 비율을,
`DocumentNode`의 TOC/HEADING 노드(Phase 2)로 목차-제목 일치율을 계산한다 —
이전엔 데이터 소스가 없어 계산 불가능했던 지표들이다. `PARTIAL_FAILURE`는
이제 `failed_pages`가 일부(전체 아님) 있을 때 실제로 도달 가능하다.

일시정지/재개 배관(WAITING_REVIEW 전환, /workflows/runs/{id}/resume)은 이미
실행기(app/pipeline/tasks/workflow.py)에 구현되어 있고 pii_detect의
require_admin_approval이 동일한 BlockResult.requires_review 메커니즘으로 이미
실전 검증했다 — 이 블록은 그 스위치를 켜는 두 번째 생산자일 뿐이다.
"""
import logging
import re

from pydantic import BaseModel

from app.pipeline.blocks.base import BaseBlock, BlockContext, BlockResult
from app.pipeline.blocks.content_blocks import _carry
from app.pipeline.blocks.source_recall import SourceRecall, compute_source_recall
from app.pipeline.blocks.text_usability import single_char_token_ratio, usable_char_count

logger = logging.getLogger(__name__)

# 원문 재현율 측정 상태 — 리포트 metrics.source_recall_status 에 그대로 기록한다.
RECALL_MEASURED = "measured"
RECALL_UNSUPPORTED = "unsupported_format"  # 원본을 그대로 그린 PDF 가 없음(CSV, TXT, 재구성 미리보기)
RECALL_NO_TEXT_LAYER = "no_text_layer"  # 스캔본 — 정답이 없어 측정하지 않는다
RECALL_ERROR = "error"  # 원본을 읽지 못함
# 텍스트 레이어가 있는 페이지가 전체의 이 비율 미만이면 스캔본으로 보고 측정하지 않는다.
_MIN_TEXT_LAYER_PAGE_RATIO = 0.5

# U+FFFD(대체 문자) + 제어문자 — 텍스트 추출이 깨졌을 때 남는 전형적인 신호.
_BROKEN_CHAR_RE = re.compile(r"[�\x00-\x08\x0b\x0c\x0e-\x1f]")
# TOC 항목의 점선/공백 리더 + 페이지 번호 꼬리, 그리고 번호매김/장절조 머리를
# 각각 벗겨내면 TOC 항목과 실제 HEADING 노드 텍스트를 비교할 수 있는 형태가
# 된다 — structure_blocks.py의 동일 패턴과 의도적으로 맞춘 정규식.
# 한글 문서는 "·"·"ㆍ"·"‥" 점선도 많이 쓴다(기계설비 매뉴얼 목차, 2026-11-20). 하이픈 점선("-----")도
# 쓴다(세원화성 에너지진단보고서 목차, 2026-11-20)
_TOC_TRAILING_LEADER_RE = re.compile(
    r"(?:[.…·ㆍ‥\-─\s]{2,}\d{1,4}|" + r"[.…·ㆍ‥\-─](?:\s*[.…·ㆍ‥\-─])+\s*[IVXLCivxlc]{1,7}"
    # 쪽 번호가 다음 줄로 넘어가 점선만 남은 항목("NIUE . . . . .")
    + r"|\s*[.…·ㆍ‥](?:\s*[.…·ㆍ‥]){2,})\s*$"
)
# 영문 앞붙이 목차는 ". . . ." 점선 뒤에 로마 숫자 쪽 번호를 쓰고("Preface. . . . II"), 두 단 목차는
# 한 줄로 합쳐져 "AUSTRALIA . . . 1 NEW CALEDONIA . . . 229"처럼 항목 둘이 붙는다(Pub120, 2026-11-23).
# 점선과 쪽 번호 뒤에 글이 더 이어지면 거기서 항목을 나눈다
_TOC_ENTRY_END_RE = re.compile(
    r"[.…·ㆍ‥\-─](?:\s*[.…·ㆍ‥\-─])+\s*(?:\d{1,4}|[IVXLCivxlc]{1,7})(?=\s+\S)"
    # 점선 없는 영문 두 단 목차("General 1 Routes 22"). 한글 목차의 "제 2 장"을 나누지 않도록
    # 영문자 뒤의 번호와 대문자로 시작하는 다음 항목 사이에서만 나눈다
    r"|(?<=[A-Za-z)])\s\d{1,4}(?=\s+[A-Z])"
)
# 목차의 쪽 번호 열 머리글은 항목이 아니다
_TOC_PAGE_LABELS = {"page", "pages", "쪽", "페이지"}
# 점선 없이 공백 하나 뒤에 붙은 쪽 번호("분석개요 06"). 숫자가 아닌 글자 뒤에서만 뗀다
_TOC_TRAILING_PAGE_RE = re.compile(r"(?<=\D)\s\d{1,4}\s*$")
# 장 구분 "PART 01"과 장 이름을 합친 제목(structure_refine._merge_part_dividers)
_PART_PREFIX_RE = re.compile(r"^\s*(PART\s*\d{1,2})\s+(\S.*)$", re.IGNORECASE)
_LEADING_NUMBER_RE = re.compile(r"^(?:\d+(?:\.\d+)*[.\)]?\s+|제?\s*\d+\s*[장절조편]\s*)")


def _score_from_ratio(ratio: float, *, warn_above: float) -> float:
    """0이면 100점, warn_above에서 60점, 그 두 배 이상이면 0점으로 선형 보간."""
    if ratio <= 0:
        return 100.0
    if warn_above <= 0:
        return 0.0
    if ratio <= warn_above:
        return 100.0 - 40.0 * (ratio / warn_above)
    return max(0.0, 60.0 - 60.0 * ((ratio - warn_above) / warn_above))


def _compute_failed_pages(ocr_page_confidence: list[dict] | None, min_confidence: float) -> list[int]:
    """OCR 신뢰도가 기준 미달인 페이지 번호 목록(문서 파싱 고도화 Phase 4) —
    페이지 단위 부분 실패를 구분해 PARTIAL_FAILURE 판정에 쓴다."""
    if not ocr_page_confidence:
        return []
    return sorted(
        entry["page_number"] for entry in ocr_page_confidence
        if entry.get("confidence") is not None and entry["confidence"] < min_confidence
    )


def _implicit_table_ratio(tables: list[dict] | None) -> float:
    """전체 표 중 선 없이(정렬 기반으로만) 검출된 표의 비율 — 높을수록 표가
    아닌 정렬된 텍스트를 오탐했을 가능성 신호(문서 파싱 고도화 Phase 4)."""
    if not tables:
        return 0.0
    implicit = sum(1 for t in tables if t.get("detected_as") == "implicit_alignment")
    return implicit / len(tables)


def _normalize_heading_like(text: str) -> str:
    stripped = _TOC_TRAILING_LEADER_RE.sub("", text or "").strip()
    stripped = _LEADING_NUMBER_RE.sub("", stripped).strip()
    return stripped


def _toc_heading_match_ratio(toc_texts: list[str], heading_texts: list[str]) -> float | None:
    """TOC 항목 중 실제 HEADING 노드로 확인되는 비율(문서 파싱 고도화
    Phase 4) — 번호매김/장절조 머리와 점선 리더+페이지번호 꼬리를 벗겨낸
    뒤 정확히 일치하는지로 판단하는 근사치. TOC 노드가 없는 문서는 이 지표
    자체가 성립하지 않으므로 None(경고 대상 아님)."""
    entries = _toc_entries(toc_texts)
    if not entries:
        return None
    heading_keys = _all_heading_keys(heading_texts)
    matched = sum(1 for t in entries if _heading_keys(t) & heading_keys)
    return matched / len(entries)


def _toc_entries(toc_texts: list[str]) -> list[str]:
    """목차 노드 글을 항목 단위로 나눈다. 한 줄에 붙은 두 단 항목은 둘로 나누고 쪽 번호 열 머리글은 뺀다."""
    entries: list[str] = []
    for text in toc_texts:
        start = 0
        for end in _TOC_ENTRY_END_RE.finditer(text or ""):
            entries.append(text[start:end.end()].strip())
            start = end.end()
        entries.append((text or "")[start:].strip())
    return [e for e in entries if e and e.lower() not in _TOC_PAGE_LABELS]


def _heading_keys(text: str) -> set[str]:
    """목차 항목과 제목을 맞대는 열쇠. 번호를 뗀 형태와 떼지 않은 형태를 모두 쓰고, 띄어쓰기는 무시한다
    (목차 링크 "7[D7] …"와 본문 제목 "7 [D7] …"처럼 띄어쓰기만 다른 경우, 완료보고서 실측 2026-11-19).

    점선 없이 공백 하나 뒤에 붙은 쪽 번호("분석개요 06")를 뗀 형태와, "PART 01 분석개요"처럼 합친 장 제목의
    "PART 01"과 장 이름도 열쇠로 쓴다(경기도 데이터분석 사례집, 2026-11-20)."""
    variants = [text or "", _TOC_TRAILING_PAGE_RE.sub("", text or "")]
    part = _PART_PREFIX_RE.match(text or "")
    if part:
        variants += [part.group(1), part.group(2)]
    keys: set[str] = set()
    for variant in variants:
        with_number = _TOC_TRAILING_LEADER_RE.sub("", variant)
        keys.update((re.sub(r"\s+", "", _normalize_heading_like(variant)), re.sub(r"\s+", "", with_number)))
    keys.discard("")
    return keys


def _all_heading_keys(heading_texts: list[str]) -> set[str]:
    return {key for heading in heading_texts for key in _heading_keys(heading)}


# 경고가 가리키는 대상을 화면이 짚어 줄 수 있게 품질 보고서에 함께 남기는 목록의 상한
MAX_EMPTY_PAGES_LISTED = 200
MAX_TOC_UNMATCHED_LISTED = 30


def _unmatched_toc_entries(toc_texts: list[str], heading_texts: list[str]) -> list[str]:
    """제목으로 확인되지 않은 목차 항목. "목차-제목 일치율" 경고가 어느 항목 때문인지 보여 주는 데 쓴다."""
    heading_keys = _all_heading_keys(heading_texts)
    return [t for t in _toc_entries(toc_texts) if not _heading_keys(t) & heading_keys]


def _empty_pages(page_numbers: set[int], max_page: int) -> list[int]:
    """글이 한 줄도 없는 쪽 번호. "빈 페이지 비율" 경고가 어느 쪽 때문인지 보여 주는 데 쓴다."""
    return [page for page in range(1, max_page + 1) if page not in page_numbers]


_MAX_LINEAGE_DEPTH = 8


def _lineage_run_ids(db, run_id) -> list:
    """이 run 과 그 조상(parent_run_id) run id 목록(자신이 맨 앞). 순환이어도 끝난다.

    부분 재처리는 시작 블록 상류 단계의 결과를 부모 run 에서 복사해 오지만, 그 단계들이 DB 에 쓴
    노드·청크·사전 적용 행은 부모 run_id 에 그대로 남는다 — 새 run_id 로만 조회하면 비어 있다."""
    from app.db.models.workflow_run import WorkflowRun

    ids = [run_id]
    current = run_id
    for _ in range(_MAX_LINEAGE_DEPTH):
        run = db.get(WorkflowRun, current)
        parent = getattr(run, "parent_run_id", None)
        if not parent or parent in ids:
            break
        ids.append(parent)
        current = parent
    return ids


def _pdf_page_texts(data: bytes) -> list[tuple[str, str, str]]:
    """쪽마다 (저장 순서, 위치 정렬, 텍스트 객체 단위) 세 읽기 순서의 글. 객체 단위 읽기는 PDFium 텍스트 페이지가
    같은 높이의 다른 글상자 글을 한 줄로 합쳐 도식·표 칸 글이 이어 붙는 쪽을 위한 것이다(산업단지 완료보고 슬라이드,
    PyMuPDF 대조에서 재현율이 1%p 낮던 원인, 2026-11-30)."""
    from app.pipeline.adapters.pdf_backend import PdfFile, object_text, page_texts

    texts: list[tuple[str, str, str]] = []
    with PdfFile(data) as pdf:
        for page_no in range(1, pdf.page_count() + 1):
            with pdf.page(page_no) as page:
                texts.append((*page_texts(page), object_text(page)))
    return texts


def _load_pdf_page_texts(doc) -> list[tuple[str, str, str]]:
    """원본 PDF 를 MinIO 에서 내려받아 페이지별 텍스트 레이어를 세 읽기 순서(_pdf_page_texts)로 돌려준다.
    재현율은 쪽마다 본문과 더 잘 맞는 순서로 잰다(compute_source_recall)."""
    from app.core.config import settings
    from app.services.storage import storage_service

    return _pdf_page_texts(storage_service.download_file(settings.minio_bucket_originals, doc.minio_key))


def _load_preview_page_texts(doc) -> list[tuple[str, str, str]] | None:
    """PDF 가 아닌 원본(HWP, HWPX, DOCX, PPTX, XLSX, HTML)을 그대로 그린 미리보기 PDF 의 쪽별 글. 원본을 직접 열지
    못해 재구성한 미리보기면 None 이다(우리가 읽은 글로 다시 만든 것이라 원본 대조가 되지 않는다)."""
    from app.services.preview_service import cached_preview_pdf, preview_is_faithful, preview_url_for

    document_id = str(doc.id)
    filename = doc.original_filename or doc.filename
    preview_url_for(document_id, filename, doc.minio_key)
    if not preview_is_faithful(document_id, filename):
        return None
    data = cached_preview_pdf(document_id)
    if data is None:
        return None
    return _pdf_page_texts(data)


def _measure_source_recall(doc) -> tuple[SourceRecall | None, str]:
    """원본 텍스트 대비 재현율을 잰다. PDF 는 원본을, 다른 형식은 원본을 그대로 그린 미리보기 PDF 를 쓴다
    (2026-11-23, 예전에는 PDF 만 재서 나머지 형식은 원본과 한 번도 대조되지 않았다). 못 재면 (None, 사유)."""
    is_pdf = "pdf" in (getattr(doc, "mime_type", "") or "").lower()
    try:
        page_texts = _load_pdf_page_texts(doc) if is_pdf else _load_preview_page_texts(doc)
    except Exception:
        logger.warning("source recall: failed to read original PDF for document %s", doc.id, exc_info=True)
        return None, RECALL_ERROR
    if page_texts is None:
        return None, RECALL_UNSUPPORTED  # 원본을 그대로 그린 PDF 가 없다(CSV, TXT, 재구성 미리보기 등)
    result = compute_source_recall(page_texts, doc.parsed_text)
    if result.recall is None or result.measured_pages < result.total_pages * _MIN_TEXT_LAYER_PAGE_RATIO:
        return None, RECALL_NO_TEXT_LAYER
    return result, RECALL_MEASURED


def _determine_status(
    *, chunk_count: int, overall_score: float, fail_below_score: float,
    failed_pages: list[int], total_ocr_pages: int, has_warnings: bool,
    unusable_text: bool = False,
) -> str:
    """overall_score는 5개 지표 평균이라, 청크 0개처럼 그 자체로 치명적인
    신호가 다른 지표(예: 표 문법만으로 min_extraction_chars를 넘겨버린
    textExtraction=100)에 희석돼 SUCCESS_WITH_WARNING으로 조용히 넘어갈 수
    있다 — 청크 0개는 평균과 무관하게 먼저 FAILURE로 확정한다."""
    if chunk_count == 0 or unusable_text:
        return "FAILURE"
    if overall_score < fail_below_score:
        return "FAILURE"
    if failed_pages and len(failed_pages) < total_ocr_pages:
        return "PARTIAL_FAILURE"
    if has_warnings:
        return "SUCCESS_WITH_WARNING"
    return "SUCCESS"


def _decide_review(status: str, review_policy: str, skip_review: bool) -> tuple[str, bool]:
    """FAILURE/PARTIAL_FAILURE는 review_policy와 무관하게 항상 검토를
    강제한다 — skip_review("검토 없이 진행" 업로드 옵션)는 review_policy를
    이 run에 한해 auto_pass로 낮출 뿐이라, 실제로 실패한 문서까지 조용히
    통과되지는 않는다(9항목 펀치리스트 #1)."""
    effective_policy = "auto_pass" if skip_review else review_policy
    if status in ("FAILURE", "PARTIAL_FAILURE"):
        return status, True
    if status == "SUCCESS_WITH_WARNING" and effective_policy in ("review_on_warning", "always_review"):
        return "REVIEW_REQUIRED", True
    if status == "SUCCESS" and effective_policy == "always_review":
        return "REVIEW_REQUIRED", True
    return status, False


class QualityCheckConfig(BaseModel):
    min_extraction_chars: int = 50
    max_broken_char_ratio: float = 0.05
    # ocr_used=True인 문서에만 적용 — Document.ocr_page_confidence(문서 파싱
    # 고도화 Phase 3, pytesseract.image_to_data 기반 실측 페이지 평균)가 있으면
    # 그것을 쓰고, 없으면(Phase 3 이전에 처리된 문서, 또는 전 페이지가 cloud
    # VLM으로 OCR돼 단어별 신뢰도가 없는 경우) format_detect 블록이 남긴
    # has_text_layer 판정용 confidence(WorkflowRunStep.output에서 조회)를
    # 근사치로 폴백한다.
    min_ocr_confidence: float = 0.5
    max_empty_page_ratio: float = 0.2
    min_chunk_chars_warning: int = 50
    max_chunk_chars_warning: int = 2000
    # 문서 파싱 고도화 Phase 4 — 셋 다 대응하는 데이터 소스가 없어 이전엔
    # 계산 불가능했던 지표.
    max_implicit_table_ratio: float = 0.2
    min_toc_heading_match_ratio: float = 0.5
    # 원본 PDF 텍스트 레이어 대비 추출 결과 재현율의 하한 — 미만이면 경고, 점수는 하한에서 60점,
    # (1-하한)×2 만큼 빠지면 0점. 텍스트 레이어가 없는 스캔본·PDF 가 아닌 문서는 측정하지 않는다.
    min_source_recall: float = 0.8
    # 쪽당 실질 글자(표/제목 기호·공백 제외)가 이 값 미만이면 평균 점수와 무관하게 FAILURE —
    # 스캔 PDF 가 거의 빈 텍스트로 추출돼도 다른 지표가 높아 통과하던 문제(서울 데이터 펠로우십 PDF)를 막는다.
    min_usable_chars_per_page: int = 30
    # OCR 결과에서 한 글자 한글 토큰 비율이 이 값을 넘으면 글자가 벌어진 것으로 본다(정상 ~5%, 실패 ~40%).
    max_ocr_single_char_ratio: float = 0.25
    review_policy: str = "review_on_warning"  # auto_pass | review_on_warning | always_review
    fail_below_score: float = 30.0


class QualityCheckBlock(BaseBlock):
    @property
    def block_type(self) -> str:
        return "quality_check"

    @property
    def block_version(self) -> str:
        # Bumped: failed_pages/implicit_table_ratio/toc_heading_match_ratio가
        # 이제 계산되어 새롭게 PARTIAL_FAILURE에 도달할 수 있다 — 캐시된
        # 업그레이드 이전 리포트는 이 지표들이 없어 재사용하면 안 된다.
        #
        # 1.3.0: 분할 수준 점검이 이제 chunk_tier=="child" 청크만 센다 — parent
        # Retrieval 청크를 포함하면 "너무 긴 청크" 오탐이 생긴다.
        #
        # 1.4.0: 청크 0개는 overall_score 평균과 무관하게 무조건 FAILURE로
        # 강제한다 — 캐시된 pre-1.4.0 결과는 청크 0개인 문서도 SUCCESS_WITH_
        # WARNING으로 남아 있을 수 있어 재사용하면 안 된다.
        #
        # 1.5.0: 원본 PDF 텍스트 레이어 대비 재현율(sourceRecall) 실측 지표 추가, 측정하지 않는
        # 고정값(normalization 항상 100점)을 종합점수 평균에서 제외 — 캐시된 1.4.0 이하 결과는
        # 종합점수가 부풀려져 있어 재사용하면 안 된다.
        # 1.6.0: 쪽당 실질 글자 수 미달(스캔본이 빈 텍스트로 추출)은 평균과 무관하게 FAILURE, OCR 글자
        # 벌어짐(한 글자 토큰 비율)을 측정해 ocr 점수에 반영한다. 캐시된 1.5.0 이하 결과에는 없다.
        #
        # 1.7.0: 경고 대상을 화면이 짚을 수 있게 빈 쪽 번호(empty_pages)와 제목으로 확인되지 않은 목차
        # 항목(toc_unmatched)을 metrics에 남긴다(2026-11-17).
        # 1.8.0: 목차-제목 대조가 띄어쓰기 차이를 무시하고, 번호를 뗀 형태와 떼지 않은 형태를 모두 맞대 본다(2026-11-19).
        # 1.8.1: 목차 점선으로 "·"·"ㆍ"·"‥"도 알아본다(2026-11-20).
        # 1.9.0: 원본 재현율을 쪽마다 PDF 저장 순서와 위치 정렬 가운데 본문과 더 잘 맞는 순서로 잰다. 기호를 보이는
        #        순서로 바로잡은 본문이 저장 순서 기준과만 견줘져 누락으로 잡히던 문제(세원화성, 2026-11-20 감사).
        # 1.10.0: 목차 대조가 로마 숫자 쪽 번호, 한 줄에 붙은 두 단 목차, 쪽 번호 열 머리글("Page")을 알아본다
        #         (Pub120 목차 일치율 30%가 57%로, 2026-11-23).
        # 1.11.0: PDF가 아닌 형식도 원본을 그대로 그린 미리보기 PDF의 글과 대조해 원문 재현율을 잰다
        #         (예전에는 PDF만 재서 DOCX, HWP, PPTX, XLSX, HTML은 원본과 한 번도 대조되지 않았다, 2026-11-23).
        # 1.12.0: 원본·미리보기 PDF 글을 pypdfium2(PDFium)로 읽고, 재현율 읽기 순서에 텍스트 객체 단위 읽기를 더한다
        #         (두 겹 글자층 문서에서 글이 두 번 세지던 문제도 함께 사라짐, 2026-11-30).
        return "1.12.0"

    @property
    def category(self) -> str:
        return "품질·제어"

    @property
    def config_schema(self):
        return QualityCheckConfig

    def run(self, context: BlockContext) -> BlockResult:
        from app.db.models.dictionary_application import DictionaryApplication
        from app.db.models.document import Document
        from app.db.models.document_chunk import DocumentChunk
        from app.db.models.document_node import DocumentNode
        from app.db.models.quality_report import QualityReport
        from app.db.models.workflow import WorkflowBlockInstance
        from app.db.models.workflow_run import WorkflowRunStep
        from app.db.session import get_sync_db
        from app.pipeline.tasks.workflow import _resolve_output

        if not context.document_id:
            raise ValueError("실행할 문서가 지정되지 않았습니다.")
        cfg = QualityCheckConfig(**(context.config or {}))

        db = get_sync_db()
        try:
            doc = db.get(Document, context.document_id)
            if doc is None:
                raise ValueError("지정된 문서를 찾을 수 없습니다.")

            warnings: list[str] = []
            warning_categories: list[str] = []

            def add_warning(category: str, message: str) -> None:
                warnings.append(message)
                warning_categories.append(category)

            scores: dict[str, float] = {}

            # --- 텍스트 수준 ---
            text = doc.parsed_text or ""
            text_len = len(text)
            extraction_score = 100.0 if text_len >= cfg.min_extraction_chars else (
                100.0 * text_len / cfg.min_extraction_chars if cfg.min_extraction_chars > 0 else 100.0
            )
            if text_len < cfg.min_extraction_chars:
                add_warning("textExtraction", f"추출된 텍스트가 매우 짧습니다({text_len}자 < {cfg.min_extraction_chars}자 기준).")

            broken_ratio = (len(_BROKEN_CHAR_RE.findall(text)) / text_len) if text_len else 0.0
            broken_score = _score_from_ratio(broken_ratio, warn_above=cfg.max_broken_char_ratio)
            if broken_ratio > cfg.max_broken_char_ratio:
                add_warning("textExtraction", f"깨진 문자 비율이 기준을 초과했습니다({broken_ratio:.1%} > {cfg.max_broken_char_ratio:.1%}).")

            scores["textExtraction"] = round((extraction_score + broken_score) / 2, 1)

            # --- OCR 수준 (사용된 경우에만) ---
            ocr_score = 100.0
            if doc.ocr_used:
                page_confidences = [
                    entry["confidence"] for entry in (doc.ocr_page_confidence or [])
                    if entry.get("confidence") is not None
                ]
                if page_confidences:
                    confidence = sum(page_confidences) / len(page_confidences)
                else:
                    # Phase 3 이전에 처리된 문서, 또는 전 페이지가 cloud VLM으로
                    # OCR돼 단어별 신뢰도가 없는 경우 — format_detect 근사치로 폴백.
                    step = (
                        db.query(WorkflowRunStep)
                        .join(WorkflowBlockInstance, WorkflowRunStep.block_instance_id == WorkflowBlockInstance.id)
                        .filter(
                            WorkflowRunStep.run_id == context.run_id,
                            WorkflowBlockInstance.block_type == "format_detect",
                        )
                        .first()
                    )
                    confidence = _resolve_output(step.output if step else None).get("confidence") if step else None
                if confidence is not None:
                    ocr_score = 100.0 if confidence >= cfg.min_ocr_confidence else 100.0 * confidence / cfg.min_ocr_confidence
                    if confidence < cfg.min_ocr_confidence:
                        add_warning("ocr", f"OCR 신뢰도가 기준 이하입니다({confidence:.2f} < {cfg.min_ocr_confidence:.2f}).")
                else:
                    add_warning("ocr", "OCR을 사용했으나 신뢰도 정보를 확인할 수 없습니다.")
                    ocr_score = 70.0
            # 단어 신뢰도가 높아도 글자 사이가 벌어지면 단어 검색·임베딩이 무력하다 — 별도 측정으로 점수를 깎는다.
            ocr_single_char_ratio = single_char_token_ratio(text) if doc.ocr_used else None
            if ocr_single_char_ratio is not None and ocr_single_char_ratio > cfg.max_ocr_single_char_ratio:
                add_warning(
                    "ocr",
                    f"OCR 결과에서 글자 사이가 벌어진 단어가 많습니다({ocr_single_char_ratio:.0%} > "
                    f"{cfg.max_ocr_single_char_ratio:.0%}). 검색 품질이 크게 떨어질 수 있습니다.",
                )
                ocr_score = min(
                    ocr_score,
                    _score_from_ratio(ocr_single_char_ratio, warn_above=cfg.max_ocr_single_char_ratio),
                )
            scores["ocr"] = round(ocr_score, 1)

            # 쪽당 실질 글자 수 — 길이(text_len)는 표 문법만으로도 채워져 "추출됨"으로 오판된다.
            page_total = max(
                getattr(doc, "page_count", None) or 0,
                max((entry[1] for entry in (doc.page_map or [])), default=0),
                1,
            )
            usable_chars_per_page = usable_char_count(text) / page_total
            unusable_text = usable_chars_per_page < cfg.min_usable_chars_per_page
            if unusable_text:
                add_warning(
                    "textExtraction",
                    f"검색에 쓸 수 있는 텍스트가 거의 없습니다(쪽당 {usable_chars_per_page:.0f}자 < "
                    f"{cfg.min_usable_chars_per_page}자). 스캔 문서이거나 추출 엔진이 내용을 읽지 못했을 수 있습니다.",
                )

            failed_pages = _compute_failed_pages(doc.ocr_page_confidence, cfg.min_ocr_confidence)

            # 빈 페이지 비율: page_map은 텍스트가 있었던 페이지만 기록하므로,
            # 관측된 최대 페이지 번호 대비 빠진 페이지 번호 개수로 역산한다.
            page_map = doc.page_map or []
            page_numbers = {entry[1] for entry in page_map}
            max_page = max(page_numbers) if page_numbers else 0
            empty_page_ratio = ((max_page - len(page_numbers)) / max_page) if max_page else 0.0
            empty_pages = _empty_pages(page_numbers, max_page)
            if empty_page_ratio > cfg.max_empty_page_ratio:
                add_warning("structure", f"빈 페이지 비율이 기준을 초과했습니다({empty_page_ratio:.1%} > {cfg.max_empty_page_ratio:.1%}).")

            # 상류 단계 결과를 부모 run 에서 복사해 시작한 부분 재처리에서는 이 run 의 run_id 로 쓰인
            # 행이 없다 — 청크가 있는 가장 가까운 조상 run 을 데이터 기준 run 으로 쓴다.
            chunks: list = []
            data_run_id = context.run_id
            for candidate_run_id in _lineage_run_ids(db, context.run_id):
                chunks = (
                    db.query(DocumentChunk)
                    .filter(
                        DocumentChunk.document_id == doc.id, DocumentChunk.run_id == candidate_run_id,
                        # Chunk 계층형 Parent Retrieval(메타 정보 생성.txt 3절, Phase 9) —
                        # parent 행은 의도적으로 훨씬 크므로 포함하면 "너무 긴 청크"
                        # 경고가 잘못 뜬다.
                        DocumentChunk.chunk_tier == "child",
                    )
                    .all()
                )
                if chunks:
                    data_run_id = candidate_run_id
                    break

            # --- 구조 수준 — 빈 페이지도 함께 반영 ---
            nodes = (
                db.query(DocumentNode)
                .filter(DocumentNode.document_id == doc.id, DocumentNode.run_id == data_run_id)
                .all()
            )
            node_types = {n.node_type for n in nodes}
            if not nodes:
                add_warning("structure", "구조 분석 결과가 없습니다 — 상류에 구조 분석 블록이 있는지 확인하세요.")
                structure_score = 50.0
            else:
                heading_score = 100.0 if "HEADING" in node_types else 60.0
                content_score = 100.0 if any(t in node_types for t in ("PARAGRAPH", "LIST_ITEM")) else 0.0
                empty_page_score = _score_from_ratio(empty_page_ratio, warn_above=cfg.max_empty_page_ratio)
                structure_score = (heading_score + content_score + empty_page_score) / 3
                if "HEADING" not in node_types:
                    add_warning("structure", "제목이 하나도 탐지되지 않았습니다.")
            scores["structure"] = round(structure_score, 1)

            toc_texts = [n.text for n in nodes if n.node_type == "TOC" and n.text]
            heading_texts = [n.text for n in nodes if n.node_type == "HEADING" and n.text]
            toc_match_ratio = _toc_heading_match_ratio(toc_texts, heading_texts)
            toc_unmatched = _unmatched_toc_entries(toc_texts, heading_texts)
            if toc_match_ratio is not None and toc_match_ratio < cfg.min_toc_heading_match_ratio:
                add_warning(
                    "structure",
                    f"목차-제목 일치율이 낮습니다({toc_match_ratio:.1%} < {cfg.min_toc_heading_match_ratio:.1%}).",
                )

            implicit_table_ratio = _implicit_table_ratio(doc.tables)
            if doc.tables and implicit_table_ratio > cfg.max_implicit_table_ratio:
                add_warning(
                    "table",
                    f"암시적(선 없는) 표 비율이 높습니다({implicit_table_ratio:.1%} > "
                    f"{cfg.max_implicit_table_ratio:.1%}) — 오탐 가능성을 확인하세요.",
                )

            # --- 사전 수준 (정보성 — 건수 0은 경고 아님) ---
            dict_application_count = (
                db.query(DictionaryApplication)
                .filter(DictionaryApplication.document_id == doc.id, DictionaryApplication.run_id == data_run_id)
                .count()
            )
            # 정규화는 측정값이 없는 항목이라 점수에 넣지 않는다(건수는 metrics 에 참고용으로만 남긴다).

            # --- 분할 수준 ---
            short_chunk_ids: list[str] = []
            long_chunk_ids: list[str] = []
            if chunks:
                sizes = [len(c.chunk_text or "") for c in chunks]
                short_chunk_ids = [str(c.id) for c, s in zip(chunks, sizes) if s < cfg.min_chunk_chars_warning]
                long_chunk_ids = [str(c.id) for c, s in zip(chunks, sizes) if s > cfg.max_chunk_chars_warning]
                too_small = len(short_chunk_ids)
                too_large = len(long_chunk_ids)
                bad_ratio = (too_small + too_large) / len(sizes)
                chunking_score = _score_from_ratio(bad_ratio, warn_above=0.1)
                # "chunking_short"/"chunking_long"으로 세분화 — 프런트가 경고를
                # 클릭했을 때 청크 탭으로만 이동하는 게 아니라 metrics.short_chunk_ids/
                # long_chunk_ids로 실제 문제되는 청크로 바로 스크롤·강조할 수 있게
                # 한다.
                if too_small:
                    add_warning("chunking_short", f"너무 짧은 청크가 {too_small}개 있습니다({cfg.min_chunk_chars_warning}자 미만).")
                if too_large:
                    add_warning("chunking_long", f"너무 큰 청크가 {too_large}개 있습니다({cfg.max_chunk_chars_warning}자 초과).")
            else:
                add_warning("chunking", "생성된 청크가 없습니다.")
                chunking_score = 0.0
            scores["chunking"] = round(chunking_score, 1)

            # --- 원문 재현율 (PDF 이고 텍스트 레이어가 있을 때만) ---
            source_recall, source_recall_status = _measure_source_recall(doc)
            if source_recall is not None:
                missing_ratio = 1.0 - source_recall.recall
                scores["sourceRecall"] = round(
                    _score_from_ratio(missing_ratio, warn_above=1.0 - cfg.min_source_recall), 1
                )
                if source_recall.recall < cfg.min_source_recall:
                    pages_hint = (
                        f" 특히 누락 의심 페이지: {source_recall.low_pages[:10]}" if source_recall.low_pages else ""
                    )
                    add_warning(
                        "sourceRecall",
                        f"원본 PDF 텍스트 대비 추출 재현율이 낮습니다({source_recall.recall:.1%} < "
                        f"{cfg.min_source_recall:.0%}).{pages_hint}",
                    )

            overall_score = round(sum(scores.values()) / len(scores), 1)

            # --- 상태 판정 ---
            status = _determine_status(
                chunk_count=len(chunks),
                overall_score=overall_score,
                fail_below_score=cfg.fail_below_score,
                failed_pages=failed_pages,
                total_ocr_pages=len(doc.ocr_page_confidence or []),
                has_warnings=bool(warnings),
                unusable_text=unusable_text,
            )
            if status == "PARTIAL_FAILURE":
                # 일부 페이지만 OCR 신뢰도 기준 미달 — 문서 전체 재작업이
                # 아니라 해당 페이지만 다시 확인하면 되는 부분 실패로 구분한다
                # (모든 페이지가 미달이면 이미 ocr_score 자체가 낮아 위
                # FAILURE 분기에서 걸린다).
                add_warning("ocr", f"OCR 신뢰도가 낮은 페이지가 있습니다: {failed_pages}.")

            status, requires_review = _decide_review(status, cfg.review_policy, context.skip_review)

            metrics = {
                "overall_score": overall_score,
                "text_chars": text_len,
                "usable_chars_per_page": round(usable_chars_per_page, 1),
                "ocr_single_char_ratio": (
                    round(ocr_single_char_ratio, 4) if ocr_single_char_ratio is not None else None
                ),
                "broken_char_ratio": round(broken_ratio, 4),
                "empty_page_ratio": round(empty_page_ratio, 4),
                "empty_pages": empty_pages[:MAX_EMPTY_PAGES_LISTED],
                "toc_unmatched": toc_unmatched[:MAX_TOC_UNMATCHED_LISTED],
                "node_count": len(nodes),
                "dictionary_application_count": dict_application_count,
                "chunk_count": len(chunks),
                "short_chunk_ids": short_chunk_ids,
                "long_chunk_ids": long_chunk_ids,
                "source_recall": round(source_recall.recall, 4) if source_recall else None,
                "source_recall_status": source_recall_status,
                "source_recall_measured_pages": source_recall.measured_pages if source_recall else 0,
                "source_recall_low_pages": source_recall.low_pages[:50] if source_recall else [],
                "failed_pages": failed_pages,
                "implicit_table_ratio": round(implicit_table_ratio, 4),
                "toc_heading_match_ratio": (
                    round(toc_match_ratio, 4) if toc_match_ratio is not None else None
                ),
                **scores,
            }

            report = db.query(QualityReport).filter(QualityReport.run_id == context.run_id).one_or_none()
            if report is None:
                report = QualityReport(run_id=context.run_id, document_id=doc.id)
                db.add(report)
            report.overall_score = overall_score
            report.scores = scores
            report.metrics = metrics
            report.warnings = warnings
            report.warning_categories = warning_categories
            report.status = status

            doc.quality_status = status
            db.commit()

            return BlockResult(
                output={
                    **_carry(context),
                    "quality_report_id": str(report.id),
                    "quality_status": status,
                    "overall_score": overall_score,
                },
                warnings=warnings,
                metrics=metrics,
                requires_review=requires_review,
            )
        finally:
            db.close()
