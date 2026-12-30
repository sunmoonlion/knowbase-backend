"""Record searched and returned positions without queries or content."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261231_0038"
down_revision = "20261231_0037"


def upgrade() -> None:
    op.add_column("user_data_read", sa.Column("reading", JSONB()))


def downgrade() -> None:
    op.execute("LOCK TABLE user_data_read IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM user_data_read WHERE reading IS NOT NULL)"
        )
    ):
        raise RuntimeError("reading evidence must be preserved")
    op.drop_column("user_data_read", "reading")
