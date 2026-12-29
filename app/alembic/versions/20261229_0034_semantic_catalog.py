"""semantic catalog

Revision ID: 20261229_0034
Revises: 20261216_0033
Create Date: 2026-12-29 17:04:29.553958

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261229_0034"
down_revision = "20261216_0033"


def upgrade() -> None:
    op.create_table(
        "semantic_release",
        sa.Column("release_id", sa.String(length=96), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_release_digest"
        ),
        sa.PrimaryKeyConstraint("release_id"),
    )
    op.create_table(
        "semantic_source",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "imported_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_source_digest"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(snapshot) = 'object'", name="ck_semantic_source_snapshot"
        ),
        sa.PrimaryKeyConstraint("source", "revision"),
    )
    op.create_table(
        "semantic_concept",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=256), nullable=False),
        sa.Column(
            "attributes", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.CheckConstraint(
            "jsonb_typeof(attributes) = 'object'", name="ck_semantic_concept_attributes"
        ),
        sa.CheckConstraint(
            "label <> '' AND code <> ''", name="ck_semantic_concept_name"
        ),
        sa.ForeignKeyConstraint(
            ["source", "revision"],
            ["semantic_source.source", "semantic_source.revision"],
        ),
        sa.PrimaryKeyConstraint("source", "revision", "code"),
    )
    op.create_table(
        "semantic_release_source",
        sa.Column("release_id", sa.String(length=96), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["release_id"],
            ["semantic_release.release_id"],
        ),
        sa.ForeignKeyConstraint(
            ["source", "revision"],
            ["semantic_source.source", "semantic_source.revision"],
        ),
        sa.PrimaryKeyConstraint("release_id", "source"),
    )
    op.create_index(
        "ix_semantic_release_ref",
        "semantic_release_source",
        ["source", "revision"],
        unique=False,
    )
    op.create_table(
        "semantic_label",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.Column("normalized", sa.String(length=256), nullable=False),
        sa.ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        sa.PrimaryKeyConstraint("source", "revision", "code", "normalized"),
    )
    op.create_index(
        "ix_semantic_label_lookup",
        "semantic_label",
        ["normalized", "source", "revision"],
        unique=False,
    )
    op.create_table(
        "semantic_preset",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("preset", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.Column("shape", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(shape) = 'object'", name="ck_semantic_preset_shape"
        ),
        sa.ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        sa.PrimaryKeyConstraint("source", "revision", "preset"),
    )


def downgrade() -> None:
    # Keep the source snapshot even when the release has not been consumed yet.
    op.execute("LOCK TABLE semantic_source, semantic_release IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM semantic_source) "
            "OR EXISTS (SELECT 1 FROM semantic_release)"
        )
    ):
        raise RuntimeError("Cannot discard semantic sources or release history")
    op.drop_table("semantic_preset")
    op.drop_index("ix_semantic_label_lookup", table_name="semantic_label")
    op.drop_table("semantic_label")
    op.drop_index("ix_semantic_release_ref", table_name="semantic_release_source")
    op.drop_table("semantic_release_source")
    op.drop_table("semantic_concept")
    op.drop_table("semantic_source")
    op.drop_table("semantic_release")
