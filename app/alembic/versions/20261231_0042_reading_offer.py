"""Cancelable pointers to exact ranges in previous personal reading receipts."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261231_0042"
down_revision = "20261231_0041"


def upgrade() -> None:
    op.create_table(
        "library_reading_offer",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("operation", sa.UUID(), primary_key=True),
        sa.Column("reference", sa.UUID(), unique=True, nullable=False),
        sa.Column("point", JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE library_reading_offer IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT FROM library_reading_offer)")
    ):
        raise RuntimeError("Preserve reading references")
    op.drop_table("library_reading_offer")
