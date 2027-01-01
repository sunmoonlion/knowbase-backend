"""Bind a correction to its table read or the exact original publication."""

from alembic import op

revision = "20270101_0071"
down_revision = "20270101_0070"


def upgrade() -> None:
    # Prior/replacement name the two readings for a table and the two
    # accepted arrivals for a publisher correction. Neither implies access.
    op.execute("""
        ALTER TABLE reading_correction
          ADD COLUMN kind text NOT NULL DEFAULT 'table',
          ADD COLUMN holding_id uuid,
          ALTER COLUMN read_id DROP NOT NULL,
          DROP CONSTRAINT reading_correction_version_id_owner_subject_operation_key,
          ADD CONSTRAINT uq_correction_basis
            UNIQUE(version_id,owner_subject,kind,operation),
          ADD CONSTRAINT ck_correction_basis CHECK(
            (kind='table' AND holding_id IS NULL AND read_id IS NOT NULL)
            OR (kind='publication' AND replacement IS NOT NULL
                AND num_nonnulls(holding_id,read_id)=1))
    """)
    op.execute("ALTER TABLE reading_correction ALTER COLUMN kind DROP DEFAULT")
    op.execute("""
        CREATE INDEX ix_read_publication ON user_data_read(item_id,version_no)
        WHERE grant_id IS NOT NULL AND operation IN ('content','rendition')
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE reading_correction IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT EXISTS(SELECT FROM reading_correction WHERE kind='publication')"
        )
        .scalar_one()
    ):
        raise RuntimeError("Retain original publication correction receipts")
    op.execute("DROP INDEX ix_read_publication")
    op.execute("""
        ALTER TABLE reading_correction
          DROP CONSTRAINT ck_correction_basis,
          DROP CONSTRAINT uq_correction_basis,
          DROP COLUMN holding_id,
          DROP COLUMN kind,
          ALTER COLUMN read_id SET NOT NULL,
          ADD UNIQUE(version_id,owner_subject,operation)
    """)
