"""add_spoonbot_settings

Revision ID: f16fd26be3ee
Revises: 885a011a0389
Create Date: 2026-02-08 03:10:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.db.types import EncryptedString

# revision identifiers, used by Alembic.
revision: str = "f16fd26be3ee"
down_revision: Union[str, None] = "885a011a0389"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user_settings",
        sa.Column(
            "agent_backend",
            sa.String(length=16),
            server_default="claude",
            nullable=False,
        ),
    )
    op.add_column(
        "user_settings",
        sa.Column(
            "spoonbot_provider",
            sa.String(length=32),
            server_default="anthropic",
            nullable=False,
        ),
    )
    op.add_column(
        "user_settings",
        sa.Column("spoonbot_api_key", EncryptedString(), nullable=True),
    )
    op.add_column(
        "user_settings",
        sa.Column("spoonbot_model", sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user_settings", "spoonbot_model")
    op.drop_column("user_settings", "spoonbot_api_key")
    op.drop_column("user_settings", "spoonbot_provider")
    op.drop_column("user_settings", "agent_backend")
