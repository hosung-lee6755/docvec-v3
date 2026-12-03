"""민감정보 원문 열람 요청의 요청과 응답 형식(2026-12-03)."""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

REASON_MIN = 5
REASON_MAX = 500
NOTE_MAX = 500


class PiiRevealRequestCreate(BaseModel):
    document_id: UUID
    reason: str = Field(..., max_length=REASON_MAX)

    @field_validator("reason")
    @classmethod
    def _reason_has_content(cls, value: str) -> str:
        text = value.strip()
        if len(text) < REASON_MIN:
            raise ValueError(f"열람 사유를 {REASON_MIN}자 이상 적어 주세요")
        return text


class PiiRevealDecision(BaseModel):
    note: str | None = Field(None, max_length=NOTE_MAX)

    @field_validator("note")
    @classmethod
    def _blank_note_is_none(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


class PiiRevealRequestOut(BaseModel):
    id: str
    document_id: str
    document_name: str | None = None
    requester_id: str
    requester_name: str | None = None
    reason: str
    status: str
    decided_by_name: str | None = None
    decided_at: datetime | None = None
    decision_note: str | None = None
    expires_at: datetime | None = None
    created_at: datetime
    # 승인되었고 아직 만료나 회수 전인지
    is_active: bool = False


class PiiRevealStatus(BaseModel):
    can_reveal: bool
    # 관리자는 요청 없이 본다. 그 밖의 사용자는 이 문서에 낸 가장 최근 요청
    request: PiiRevealRequestOut | None = None


class PiiRevealRequestList(BaseModel):
    items: list[PiiRevealRequestOut]
    pending_count: int
