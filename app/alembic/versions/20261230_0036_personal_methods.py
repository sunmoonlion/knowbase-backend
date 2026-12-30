"""Exact personal method versions and individually checkable origins."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261230_0036"
down_revision = "20261229_0035"


def upgrade() -> None:
    op.create_table(
        "personal_method",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("subject", sa.String(512), nullable=False),
        sa.Column("author", sa.String(512), nullable=False),
        sa.Column("method_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("digest", sa.String(71), nullable=False),
        sa.Column("conflict", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "subject", "method_id", "version", name="uq_personal_method_version"
        ),
        sa.CheckConstraint(
            "version > 0 AND kind IN ('tool','expert') "
            "AND digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_personal_method_identity",
        ),
    )
    op.create_index(
        "ix_personal_method_subject",
        "personal_method",
        ["subject", "kind", "updated_at", "id"],
    )
    op.create_table(
        "personal_method_origin",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "holding_id",
            sa.UUID(),
            sa.ForeignKey("personal_method.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("operation", sa.UUID(), nullable=False),
        sa.Column("proof", sa.String(71), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notice", JSONB(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source", "operation", name="uq_personal_method_origin"),
        sa.CheckConstraint(
            "source IN ('author','market') AND proof ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_personal_method_origin",
        ),
    )
    op.create_index(
        "ix_personal_method_origin", "personal_method_origin", ["holding_id"]
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM personal_method)")):
        raise RuntimeError(
            "Preserve holding receipts before reverting personal methods"
        )
    op.drop_table("personal_method_origin")
    op.drop_table("personal_method")
