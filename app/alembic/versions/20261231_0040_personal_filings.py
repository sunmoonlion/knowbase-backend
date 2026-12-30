"""Owner decisions for individual workspace files and historical conversions."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_0040"
down_revision = "20261231_0039"


def upgrade() -> None:
    op.create_table(
        "library_filing",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("operation", sa.UUID(), primary_key=True),
        sa.Column("origin", sa.String(255), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("item_id", sa.UUID(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("subject", "origin", name="uq_library_filing_source"),
        sa.CheckConstraint("version_no > 0"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE library_filing IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM library_filing)")):
        raise RuntimeError("Preserve personal filing receipts")
    op.drop_table("library_filing")
