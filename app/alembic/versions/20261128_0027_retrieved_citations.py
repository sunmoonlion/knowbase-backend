"""Remember the evidence and reader associated with a browser citation."""

import sqlalchemy as sa

from alembic import op

revision = "20261128_0027"
down_revision = "20261128_0026"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "retrieved_citation",
        sa.Column("evidence_id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(120), primary_key=True),
        sa.Column(
            "version_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_document_version.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_retrieved_citation_version_id", "retrieved_citation", ["version_id"]
    )


def downgrade():
    op.drop_table("retrieved_citation")
