"""semantic usage

Revision ID: 20261229_0035
Revises: 20261229_0034
Create Date: 2026-12-29 17:11:05.744910

"""

import sqlalchemy as sa

from alembic import op

revision = "20261229_0035"
down_revision = "20261229_0034"


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_semantic_release_revision",
        "semantic_release_source",
        ["release_id", "source", "revision"],
    )
    op.create_table(
        "semantic_index",
        sa.Column("release_id", sa.String(length=96), nullable=False),
        sa.Column("edition", sa.String(length=64), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["release_id"],
            ["semantic_release.release_id"],
        ),
        sa.PrimaryKeyConstraint("release_id", "edition"),
    )
    op.create_table(
        "semantic_reference",
        sa.Column("release_id", sa.String(length=96), nullable=False),
        sa.Column("edition", sa.String(length=64), nullable=False),
        sa.Column("application", sa.String(length=48), nullable=False),
        sa.Column("location", sa.String(length=256), nullable=False),
        sa.Column("artifact_digest", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.CheckConstraint(
            "artifact_digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_reference_digest"
        ),
        sa.ForeignKeyConstraint(
            ["release_id", "edition"],
            ["semantic_index.release_id", "semantic_index.edition"],
        ),
        sa.ForeignKeyConstraint(
            ["release_id", "source", "revision"],
            [
                "semantic_release_source.release_id",
                "semantic_release_source.source",
                "semantic_release_source.revision",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        sa.PrimaryKeyConstraint("release_id", "edition", "application", "location"),
    )
    op.create_index(
        "ix_semantic_reference_target",
        "semantic_reference",
        ["release_id", "edition", "source", "code"],
        unique=False,
    )
    op.create_table(
        "semantic_use",
        sa.Column("release_id", sa.String(length=96), nullable=False),
        sa.Column("edition", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.Column("application", sa.String(length=48), nullable=False),
        sa.Column("purpose", sa.String(length=64), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "stage IN ('contract','planned')", name="ck_semantic_use_stage"
        ),
        sa.ForeignKeyConstraint(
            ["release_id", "edition"],
            ["semantic_index.release_id", "semantic_index.edition"],
        ),
        sa.ForeignKeyConstraint(
            ["release_id", "source", "revision"],
            [
                "semantic_release_source.release_id",
                "semantic_release_source.source",
                "semantic_release_source.revision",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        sa.PrimaryKeyConstraint(
            "release_id", "edition", "source", "code", "application", "purpose"
        ),
    )
    op.create_index(
        "ix_semantic_use_app",
        "semantic_use",
        ["release_id", "edition", "application"],
        unique=False,
    )
    op.create_index(
        "ix_semantic_use_purpose",
        "semantic_use",
        ["release_id", "edition", "purpose", "application"],
        unique=False,
    )
    op.create_index(
        "ix_semantic_attributes",
        "semantic_concept",
        ["attributes"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"attributes": "jsonb_path_ops"},
    )
    op.create_index(
        "ix_semantic_kind",
        "semantic_concept",
        ["kind", "source", "revision", "code"],
        unique=False,
    )


def downgrade() -> None:
    op.execute("LOCK TABLE semantic_index IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM semantic_index)")):
        raise RuntimeError("Cannot discard semantic index history")
    op.drop_index("ix_semantic_kind", table_name="semantic_concept")
    op.drop_index(
        "ix_semantic_attributes",
        table_name="semantic_concept",
        postgresql_using="gin",
        postgresql_ops={"attributes": "jsonb_path_ops"},
    )
    op.drop_index("ix_semantic_use_purpose", table_name="semantic_use")
    op.drop_index("ix_semantic_use_app", table_name="semantic_use")
    op.drop_table("semantic_use")
    op.drop_index("ix_semantic_reference_target", table_name="semantic_reference")
    op.drop_table("semantic_reference")
    op.drop_table("semantic_index")
    op.drop_constraint(
        "uq_semantic_release_revision", "semantic_release_source", type_="unique"
    )
