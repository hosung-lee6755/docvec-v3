"""골든 평가 답 없음 질의 거절률: golden_eval_runs.mean_abstain_rate

Revision ID: e7b9d1f3a5c8
Revises: f8c0e2a4b6d8
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e7b9d1f3a5c8"
down_revision: Union[str, None] = "f8c0e2a4b6d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("golden_eval_runs", sa.Column("mean_abstain_rate", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("golden_eval_runs", "mean_abstain_rate")
