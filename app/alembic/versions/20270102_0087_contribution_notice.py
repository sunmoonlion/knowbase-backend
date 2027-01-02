"""Only a new review decision creates a personal delivery obligation."""

from alembic import op

revision = "20270102_0087"
down_revision = "20270102_0086"


def upgrade() -> None:
    op.execute("""
      CREATE TABLE contribution_notice(
        operation uuid PRIMARY KEY REFERENCES contribution_step(operation),
        decided_at timestamptz NOT NULL,
        notice text NOT NULL DEFAULT 'queued',
        digest text CHECK(digest ~ '^[a-f0-9]{64}$'),
        confirmed_at timestamptz,
        check_after timestamptz,
        CHECK((notice='waiting')=(check_after IS NOT NULL)),
        CHECK((notice IN ('received','superseded','outdated'))=
              (confirmed_at IS NOT NULL)),
        CHECK(notice IN ('queued','outdated') OR
              (notice IN ('waiting','received','superseded') AND digest IS NOT NULL))
      )
    """)
    op.execute("""
      CREATE INDEX contribution_notice_due ON contribution_notice(check_after,operation)
        WHERE notice='waiting'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE contribution_notice IN ACCESS EXCLUSIVE MODE")
    op.execute("""
      DO $$ BEGIN
        IF EXISTS(SELECT FROM contribution_notice) THEN
          RAISE EXCEPTION 'Preserve personal contribution receipts';
        END IF;
      END $$
    """)
    op.execute("DROP TABLE contribution_notice")
