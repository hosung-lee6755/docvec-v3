"""블록별 기본 처리 시간 제한(초). 워크플로우 설정에 timeoutSeconds가 없을 때 쓴다."""

DEFAULT_TIMEOUT_SECONDS = 1800
# 텍스트 추출(Docling, OCR)은 큰 PDF에서 30분을 넘겨 시간 초과로 실패했다. 재처리하면 성공했으므로 한도를 넓힌다.
EXTRACT_TIMEOUT_SECONDS = 7200


def default_block_timeout_seconds(block_type: str | None) -> int:
    return EXTRACT_TIMEOUT_SECONDS if block_type == "text_extract" else DEFAULT_TIMEOUT_SECONDS
