"""service access tokens: kind and collection scope

Revision ID: c5e7a9b1d3f5
Revises: b4d6f8a0c2e4
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c5e7a9b1d3f5"
down_revision: Union[str, None] = "b4d6f8a0c2e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("personal_access_tokens",
                  sa.Column("kind", sa.String(10), nullable=False, server_default="personal"))
    op.add_column("personal_access_tokens", sa.Column("collection_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("personal_access_tokens", "collection_ids")
    op.drop_column("personal_access_tokens", "kind")
