"""Check a registered, unclaimed notice by its original event only."""

from alembic import op

revision = "20270102_0084"
down_revision = "20270102_0083"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE knowledge_share
          DROP CONSTRAINT knowledge_share_notice_check,
          ADD COLUMN check_after timestamptz,
          ADD CONSTRAINT knowledge_share_notice_check CHECK(
            (notice IN ('queued','received','superseded','outdated')
             AND check_after IS NULL) OR
            (notice='waiting' AND check_after IS NOT NULL AND digest IS NOT NULL)
          )
    """)
    op.execute("""
        CREATE INDEX share_notice_due ON knowledge_share(check_after,operation)
            WHERE notice='waiting'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_share IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM knowledge_share WHERE notice='waiting') THEN
            RAISE EXCEPTION 'preserve outstanding share receipts';
          END IF;
        END $$;
    """)
    op.execute("""
        ALTER TABLE knowledge_share
          DROP CONSTRAINT knowledge_share_notice_check,
          DROP COLUMN check_after,
          ADD CONSTRAINT knowledge_share_notice_check CHECK(
            notice IN ('queued','received','superseded','outdated')
          )
    """)
