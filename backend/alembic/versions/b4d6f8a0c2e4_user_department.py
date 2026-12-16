"""사용자 소속(부서): users.department

Revision ID: b4d6f8a0c2e4
Revises: a3c5e7f9b1d2
Create Date: 2026-12-03
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b4d6f8a0c2e4"
down_revision: Union[str, None] = "a3c5e7f9b1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 값이 없는 열을 더하는 것이라 표를 다시 쓰지 않는다
    op.add_column("users", sa.Column("department", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "department")
