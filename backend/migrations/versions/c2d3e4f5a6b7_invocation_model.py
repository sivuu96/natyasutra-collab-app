"""invocation model: the model a session turn was asked to use

Revision ID: c2d3e4f5a6b7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-04 09:00:00.000000

Null means the turn ran before models could be chosen, or was not a session turn; it used the runtime default.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c2d3e4f5a6b7"
down_revision: str | Sequence[str] | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_invocations", sa.Column("model", sa.String(length=60), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_invocations", "model")
