"""Bind each private processing attempt to a single version, rule and receipt."""

from alembic import op

revision = "20261231_0050"
down_revision = "20261231_0049"


def upgrade() -> None:
    # Pre-existing grants may still have an unobserved result. Do not put them
    # into a new queue. Old consent without a receipt is shown as unconfirmed.
    op.execute("""
        CREATE TABLE reading_attempt (
          operation uuid PRIMARY KEY,
          sequence bigint GENERATED ALWAYS AS IDENTITY,
          withdrawn_at timestamptz,
          version_id uuid NOT NULL REFERENCES user_data_version,
          basis uuid NOT NULL REFERENCES user_data_use,
          kind text NOT NULL CHECK(kind IN ('text','pages','table')),
          rule varchar(40) NOT NULL,
          quote varchar(64) NOT NULL,
          created_at timestamptz NOT NULL,
          grant_id uuid UNIQUE REFERENCES user_data_run_grant,
          rendition_id uuid UNIQUE REFERENCES user_data_rendition,
          CHECK (rendition_id IS NULL OR grant_id IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX reading_open ON reading_attempt(version_id,kind)
        WHERE rendition_id IS NULL
    """)
    op.execute(
        "CREATE INDEX reading_history ON reading_attempt(version_id,kind,sequence DESC)"
    )
    op.execute("""
        CREATE INDEX reading_queue ON reading_attempt(created_at,operation)
        WHERE grant_id IS NULL AND withdrawn_at IS NULL
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM reading_attempt) THEN
            RAISE EXCEPTION 'cannot drop processing approvals and attempts';
          END IF;
        END $$
    """)
    op.execute("DROP TABLE reading_attempt")
