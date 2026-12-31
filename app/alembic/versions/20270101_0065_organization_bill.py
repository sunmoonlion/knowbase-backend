"""A measured turn remains on its original lookup until billing acknowledges it."""

from alembic import op

revision = "20270101_0065"
down_revision = "20270101_0064"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE organization_work ADD CONSTRAINT organization_bill_attempt
        CHECK (result->>'billing_reference' IS NULL OR (
            result->>'meter'='measured'
            AND result->>'billing_reference'=result->>'attempt_id'
        ) IS TRUE)
    """)
    op.execute("""
        UPDATE organization_work SET next_check=clock_timestamp()
        WHERE state IN ('ready','failed') AND sent_at IS NOT NULL
          AND result->>'meter'='measured' AND result->>'billing_reference' IS NULL
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE organization_work IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM organization_work WHERE result->>'meter'='measured')
            THEN RAISE EXCEPTION 'Keep original organization usage and billing evidence';
            END IF;
        END $$
    """)
    op.execute(
        "ALTER TABLE organization_work DROP CONSTRAINT organization_bill_attempt"
    )
