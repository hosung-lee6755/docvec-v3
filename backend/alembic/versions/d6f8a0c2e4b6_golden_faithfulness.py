"""골든 평가 충실도: golden_eval_runs.mean_faithfulness

Revision ID: d6f8a0c2e4b6
Revises: c5e7a9b1d3f5
Create Date: 2026-12-17
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d6f8a0c2e4b6"
down_revision: Union[str, None] = "c5e7a9b1d3f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("golden_eval_runs", sa.Column("mean_faithfulness", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("golden_eval_runs", "mean_faithfulness")
