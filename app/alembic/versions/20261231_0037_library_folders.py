"""Personal folders with material membership and owner-scoped decisions."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261231_0037"
down_revision = "20261230_0036"


def upgrade() -> None:
    op.create_table(
        "library_folder",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("parent", sa.UUID()),
        sa.Column("name", sa.String(120), nullable=False),
        sa.UniqueConstraint("subject", "id", name="uq_library_folder_owner"),
        sa.ForeignKeyConstraint(
            ["subject", "parent"],
            ["library_folder.subject", "library_folder.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "subject",
            "parent",
            "name",
            postgresql_nulls_not_distinct=True,
            name="uq_library_folder_name",
        ),
        sa.CheckConstraint(
            "id <> parent AND btrim(name) <> ''", name="ck_library_folder"
        ),
    )
    op.create_table(
        "library_folder_member",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("folder", sa.UUID(), primary_key=True),
        sa.Column(
            "item_id",
            sa.UUID(),
            sa.ForeignKey("user_data_item.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.ForeignKeyConstraint(
            ["subject", "folder"],
            ["library_folder.subject", "library_folder.id"],
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_library_folder_item", "library_folder_member", ["subject", "item_id"]
    )
    op.create_table(
        "library_folder_record",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("operation_id", sa.UUID(), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("decision", JSONB, nullable=False),
        sa.Column("receipt", JSONB, nullable=False),
        sa.UniqueConstraint("subject", "revision", name="uq_library_folder_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT FROM library_folder) "
            "OR EXISTS(SELECT FROM library_folder_record)"
        )
    ):
        raise RuntimeError(
            "Preserve the personal folders and receipts before reverting"
        )
    op.drop_table("library_folder_record")
    op.drop_table("library_folder_member")
    op.drop_table("library_folder")
