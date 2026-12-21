"""service token scopes: scopes column on personal_access_tokens

Revision ID: e1b3d5f7a9c2
Revises: d6f8a0c2e4b6
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1b3d5f7a9c2"
down_revision: Union[str, None] = "d6f8a0c2e4b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("personal_access_tokens", sa.Column("scopes", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("personal_access_tokens", "scopes")
