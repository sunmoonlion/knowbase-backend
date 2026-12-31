"""Keep independent decisions with the draft and exact tested scope."""

from alembic import op

revision = "20261231_0057"
down_revision = "20261231_0056"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE standard_authority
          ADD COLUMN can_review boolean NOT NULL DEFAULT false,
          ADD COLUMN can_publish boolean NOT NULL DEFAULT false
    """)
    op.execute("""
        ALTER TABLE standard_work DROP CONSTRAINT standard_work_kind_check,
        ADD CONSTRAINT standard_work_kind_check
          CHECK(kind IN ('draft','trial','review')),
        ADD COLUMN verification jsonb,
        ADD CONSTRAINT standard_work_separation CHECK(
          (kind='review')=(verification IS NOT NULL)
          AND (verification IS NULL OR (jsonb_typeof(verification)='object'
            AND verification @> '{"eligible": true}')))
    """)
    op.execute("""
        CREATE UNIQUE INDEX standard_review_once
          ON standard_work((receipt->>'trial'),(receipt->>'scope'))
          WHERE kind='review'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM standard_work WHERE kind='review')
            OR EXISTS (SELECT FROM standard_authority WHERE can_review OR can_publish)
          THEN RAISE EXCEPTION 'cannot discard standard review or authority';
          END IF;
        END $$;
    """)
    op.execute("DROP INDEX standard_review_once")
    op.execute("""
        ALTER TABLE standard_work DROP CONSTRAINT standard_work_kind_check,
        ADD CONSTRAINT standard_work_kind_check CHECK(kind IN ('draft','trial')),
        DROP COLUMN verification
    """)
    op.execute("""
        ALTER TABLE standard_authority DROP COLUMN can_review,DROP COLUMN can_publish
    """)
