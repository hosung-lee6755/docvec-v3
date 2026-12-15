"""MCP 응답에 덧붙이는 청크 종류·절 계층·문서 메타(2026-12-15).

기존 필드(`text`, `section_path` 등)는 건드리지 않고 새 필드만 만든다. 가리기 전 원문(original_text)은
여기서도 읽지 않는다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.document import Document
from app.db.models.document_chunk import DocumentChunk
from app.services.source_places import _uuids

_TABLE_TYPE = "TABLE"
_SEPARATOR_CELL = re.compile(r"^:?-{3,}:?$")
_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


@dataclass(frozen=True)
class ChunkInfo:
    chunk_type: str | None
    plain_text: str | None
    section_titles: list[str]


def section_titles(section_path) -> list[str]:
    """절 경로를 위에서 아래 순서의 제목 배열로 돌려준다. 빈 값은 뺀다."""
    if not section_path:
        return []
    items = [section_path] if isinstance(section_path, str) else list(section_path)
    return [str(item).strip() for item in items if item is not None and str(item).strip()]


def _cells(line: str) -> list[str]:
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
    return [cell.strip().replace("\\|", "|") for cell in _UNESCAPED_PIPE.split(body)]


def _is_table_line(line: str) -> bool:
    return line.strip().startswith("|") and line.count("|") >= 2


def table_plain_text(text: str | None) -> str | None:
    """GFM 표 청크를 "머리글: 값 | 머리글: 값" 줄로 풀어 읽기 쉽게 만든다. 표가 아니면 None.
    표 앞뒤의 설명 줄은 그대로 둔다."""
    if not text or not any(_is_table_line(line) for line in text.splitlines()):
        return None
    out: list[str] = []
    header: list[str] | None = None
    for line in text.splitlines():
        if not _is_table_line(line):
            header = None
            if line.strip():
                out.append(line.strip())
            continue
        cells = _cells(line)
        if all(_SEPARATOR_CELL.match(c) for c in cells if c) and any(cells):
            continue
        if header is None:
            header = cells
            continue
        pairs = [f"{head}: {cell}" if head else cell for head, cell in zip(header, cells) if head or cell]
        out.append(" | ".join(pairs))
    return "\n".join(out) or None


def _info(chunk_type, text, path) -> ChunkInfo:
    is_table = (chunk_type or "").upper() == _TABLE_TYPE
    return ChunkInfo(chunk_type, table_plain_text(text) if is_table else None, section_titles(path))


EMPTY_INFO = ChunkInfo(None, None, [])


def info_for_row(chunk) -> ChunkInfo:
    """이미 읽어 둔 DocumentChunk 행에서 만든다(read_chunk, read_document)."""
    return _info(chunk.chunk_type, chunk.chunk_text, chunk.section_path)


async def chunk_infos(db: AsyncSession, owners: dict[str, str]) -> dict[str, ChunkInfo]:
    """청크 id -> ChunkInfo. owners 는 청크 id -> 문서 id 이고, 다른 문서의 청크는 버린다.
    표 청크만 본문을 읽는다."""
    ids = _uuids(owners)  # UUID가 아닌 id(옛 색인)는 행이 없는 것으로 본다
    if not ids:
        return {}
    is_table = func.upper(DocumentChunk.chunk_type) == _TABLE_TYPE
    rows = (await db.execute(
        select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.chunk_type,
               DocumentChunk.section_path, case((is_table, DocumentChunk.chunk_text), else_=None))
        .where(DocumentChunk.id.in_(ids))
    )).all()
    return {
        str(cid): _info(chunk_type, text, path)
        for cid, doc_id, chunk_type, path, text in rows
        if str(doc_id) == str(owners.get(str(cid)))
    }


async def document_infos(db: AsyncSession, document_ids) -> dict[str, dict]:
    """문서 id -> 문서 단위 메타(제목, 유형, 분류, 언어). 유형은 지정값이 없으면 자동 판별값이다."""
    ids = _uuids(set(document_ids))
    if not ids:
        return {}
    rows = (await db.execute(
        select(Document.id, Document.title, Document.document_type, Document.detected_document_type,
               Document.category, Document.language).where(Document.id.in_(ids))
    )).all()
    return {
        str(r.id): {"title": r.title, "document_type": r.document_type or r.detected_document_type,
                    "category": r.category, "language": r.language}
        for r in rows
    }
