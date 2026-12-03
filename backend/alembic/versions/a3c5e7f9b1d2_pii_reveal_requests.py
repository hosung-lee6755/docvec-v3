"""민감정보 원문 열람 요청: pii_reveal_requests

Revision ID: a3c5e7f9b1d2
Revises: e7b9d1f3a5c8
Create Date: 2026-12-03
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3c5e7f9b1d2"
down_revision: Union[str, None] = "e7b9d1f3a5c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pii_reveal_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("document_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requester_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("decided_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_pii_reveal_requests_doc_requester", "pii_reveal_requests", ["document_id", "requester_id"])
    op.create_index("ix_pii_reveal_requests_status_created", "pii_reveal_requests", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_pii_reveal_requests_status_created", table_name="pii_reveal_requests")
    op.drop_index("ix_pii_reveal_requests_doc_requester", table_name="pii_reveal_requests")
    op.drop_table("pii_reveal_requests")
