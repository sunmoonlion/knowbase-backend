"""A reviewed retry keeps the original handoff and its own decision receipt."""

from alembic import op

revision = "20261231_0053"
down_revision = "20261231_0052"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE reading_attempt
          DROP CONSTRAINT reading_arrival_once,
          ADD COLUMN review uuid UNIQUE REFERENCES data_case_event(operation),
          ADD COLUMN location varchar(240),
          ADD CONSTRAINT review_evidence CHECK (
            (review IS NULL AND location IS NULL) OR
            (review IS NOT NULL AND location IS NOT NULL AND length(trim(location)) > 0)
          )
    """)
    op.execute("""
        CREATE UNIQUE INDEX reading_arrival_once ON reading_attempt(arrival,kind)
        WHERE review IS NULL
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM reading_attempt WHERE review IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard reading retry evidence';
          END IF;
        END $$
    """)
    op.execute("DROP INDEX reading_arrival_once")
    op.execute("""
        ALTER TABLE reading_attempt DROP COLUMN review, DROP COLUMN location,
          ADD CONSTRAINT reading_arrival_once UNIQUE (arrival,kind)
    """)
