"""Private reading positions and annotations with operation receipts."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261231_0039"
down_revision = "20261231_0038"


def upgrade() -> None:
    op.create_table(
        "library_reading_mark",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("operation", sa.UUID(), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("item_id", sa.UUID(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("mark_id", sa.UUID(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("anchor", JSONB()),
        sa.CheckConstraint(
            "revision > 0 AND version_no > 0", name="ck_reading_mark_revision"
        ),
        sa.UniqueConstraint(
            "subject", "mark_id", "revision", name="uq_reading_mark_revision"
        ),
    )
    op.create_index(
        "ix_reading_mark_active",
        "library_reading_mark",
        ["subject", "item_id", "version_no"],
        postgresql_where=sa.text("anchor IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE library_reading_mark IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM library_reading_mark)")
    ):
        raise RuntimeError("private reading history must be preserved")
    op.drop_table("library_reading_mark")
