"""블록별 기본 처리 시간 제한 — 큰 PDF의 텍스트 추출이 30분 한도에 걸리지 않게 한다."""
from app.pipeline.block_timeouts import (
    DEFAULT_TIMEOUT_SECONDS,
    EXTRACT_TIMEOUT_SECONDS,
    default_block_timeout_seconds,
)


def test_text_extract_gets_the_longer_default_limit():
    assert default_block_timeout_seconds("text_extract") == EXTRACT_TIMEOUT_SECONDS
    assert EXTRACT_TIMEOUT_SECONDS > DEFAULT_TIMEOUT_SECONDS


def test_other_blocks_keep_the_standard_default_limit():
    assert default_block_timeout_seconds("chunk_split") == DEFAULT_TIMEOUT_SECONDS
    assert default_block_timeout_seconds(None) == DEFAULT_TIMEOUT_SECONDS
