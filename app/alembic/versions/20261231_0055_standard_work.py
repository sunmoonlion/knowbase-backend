"""Keep mappings and trial evidence outside the tables used for official queries."""

from alembic import op

revision = "20261231_0055"
down_revision = "20261231_0054"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE standard_authority(
          subject varchar(255) PRIMARY KEY CHECK (btrim(subject)<>''),
          can_draft boolean NOT NULL DEFAULT false
        )
    """)
    # Only the original identifier is retained for access checks. Staff evidence
    # must neither prevent lawful erasure nor permit a read after it.
    op.execute("""
        CREATE TABLE standard_work(
          operation uuid PRIMARY KEY,
          actor varchar(255) NOT NULL CHECK(btrim(actor)<>''),
          kind varchar(12) NOT NULL CHECK(kind IN ('draft','trial')),
          draft uuid NOT NULL,
          version integer NOT NULL CHECK(version>0),
          row_id uuid NOT NULL,
          request_digest varchar(64) NOT NULL CHECK(request_digest ~ '^[a-f0-9]{64}$'),
          receipt jsonb NOT NULL CHECK(jsonb_typeof(receipt)='object'),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CHECK ((kind='draft' AND version=1)=(operation=draft)),
          CHECK (receipt->>'operation'=operation::text AND receipt->>'draft'=draft::text
            AND (receipt->>'version')::integer=version AND receipt->>'kind'=kind)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX standard_revision
            ON standard_work(draft,version) WHERE kind='draft'
    """)
    op.execute("""
        CREATE INDEX standard_by_field ON standard_work(row_id,created_at DESC)
    """)
    op.execute("""
        CREATE INDEX standard_trials ON standard_work(draft,version,created_at DESC)
            WHERE kind='trial'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM standard_work)
            OR EXISTS (SELECT FROM standard_authority) THEN
            RAISE EXCEPTION 'cannot discard standard work or authority';
          END IF;
        END $$;
    """)
    op.execute("DROP TABLE standard_work")
    op.execute("DROP TABLE standard_authority")
