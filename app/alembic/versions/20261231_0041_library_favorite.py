"""Favorite receipts independent of material and grant lifecycles."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_0041"
down_revision = "20261231_0040"


def upgrade() -> None:
    op.create_table(
        "library_favorite",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("operation", sa.UUID(), primary_key=True),
        sa.Column("material_id", sa.UUID(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("saved", sa.Boolean(), nullable=False),
        sa.UniqueConstraint(
            "subject", "material_id", "revision", name="uq_library_favorite_revision"
        ),
        sa.CheckConstraint("revision > 0 AND version_no > 0"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE library_favorite IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM library_favorite)")):
        raise RuntimeError("Preserve favorite receipts")
    op.drop_table("library_favorite")
