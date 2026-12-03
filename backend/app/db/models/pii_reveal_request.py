"""민감정보 원문 열람 요청(2026-12-03).

관리자가 아닌 사용자는 문서 하나의 민감정보 원문을 보려면 사유를 적어 요청하고, 관리자가 승인한 뒤
정해진 시간(settings.pii_reveal_grant_hours) 동안만 볼 수 있다. 관리자는 반려하거나, 승인한 열람을
만료 전에 회수할 수 있다. 만료는 따로 상태를 바꾸지 않고 expires_at 으로 판단한다.
"""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import UTCDateTime

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_REVOKED = "revoked"
REVEAL_REQUEST_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_REVOKED)


class PiiRevealRequest(Base):
    __tablename__ = "pii_reveal_requests"
    __table_args__ = (
        Index("ix_pii_reveal_requests_doc_requester", "document_id", "requester_id"),
        Index("ix_pii_reveal_requests_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[str] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE")
    )
    requester_id: Mapped[str] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default=STATUS_PENDING)
    decided_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 승인한 열람이 끝나는 시각. 승인 전과 반려에서는 비어 있다
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=datetime.utcnow)
