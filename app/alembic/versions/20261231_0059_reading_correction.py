"""Keep independent correction receipts without extending a reader's access."""

from alembic import op

revision = "20261231_0059"
down_revision = "20261231_0058"


def upgrade() -> None:
    # One reader, even after many reads of the same table. A log's normal
    # retention period may end before the receipt is removed.
    op.execute("""
        CREATE TABLE reading_correction(
          event uuid PRIMARY KEY,
          operation uuid NOT NULL,
          version_id uuid NOT NULL,
          prior uuid NOT NULL,
          replacement uuid,
          read_id uuid NOT NULL,
          owner_subject varchar(255) NOT NULL CHECK(btrim(owner_subject)<>''),
          thread uuid NOT NULL,
          revision bigint NOT NULL CHECK(revision>=1),
          state text NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued','withdrawn','outdated','received','superseded')),
          digest varchar(64) CHECK(digest ~ '^[a-f0-9]{64}$'),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          confirmed_at timestamptz,
          UNIQUE(version_id, owner_subject, operation),
          UNIQUE(thread, revision),
          CHECK(prior IS DISTINCT FROM replacement),
          CHECK((state='queued')=(confirmed_at IS NULL)),
          CHECK(state NOT IN ('received','superseded') OR digest IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE INDEX ix_table_reads ON user_data_read(item_id,version_no)
        WHERE operation='rendition' AND reading->'rendition'->>'kind'='table'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE reading_correction IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .exec_driver_sql("SELECT EXISTS(SELECT FROM reading_correction)")
        .scalar_one()
    ):
        raise RuntimeError("Retain reading correction deliveries and receipts")
    op.execute("DROP INDEX ix_table_reads")
    op.execute("DROP TABLE reading_correction")
