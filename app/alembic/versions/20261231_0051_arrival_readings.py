"""Pin a supplied reading to its accepted handoff, including public originals."""

from alembic import op

revision = "20261231_0051"
down_revision = "20261231_0050"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE reading_attempt
          ALTER COLUMN basis DROP NOT NULL,
          ADD COLUMN arrival uuid REFERENCES knowledge_arrival,
          ADD CONSTRAINT reading_authority
            CHECK (basis IS NOT NULL OR arrival IS NOT NULL),
          ADD CONSTRAINT reading_arrival_once UNIQUE (arrival,kind)
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM reading_attempt WHERE arrival IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot drop arrival processing evidence';
          END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE reading_attempt DROP COLUMN arrival,
          ALTER COLUMN basis SET NOT NULL
    """)
