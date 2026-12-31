"""Keep a reviewer's verification on the existing case event, without raw data."""

from alembic import op

revision = "20261231_0060"
down_revision = "20261231_0059"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE data_case_event ADD COLUMN inspection jsonb,
        ADD CONSTRAINT checked_reading_result CHECK (
          inspection IS NULL OR (
            kind='resolved' AND actor IS NOT NULL AND duty='knowbase.intake'
            AND reason IS NOT NULL AND length(btrim(reason))>0
            AND jsonb_typeof(inspection)='object'
            AND inspection ?& ARRAY['source','candidate','snapshot','signature',
                                    'field','location','kind','rule','rendition','version']
            AND inspection->>'source'<>inspection->>'candidate'
            AND inspection->>'snapshot' ~ '^[0-9a-f]{64}$'
            AND inspection->>'signature' ~ '^[0-9a-f]{64}$'
            AND length(btrim(inspection->>'field'))>0
            AND length(btrim(inspection->>'location'))>0
          ) IS TRUE
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE data_case_event IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM data_case_event WHERE inspection IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard reading acceptance evidence';
          END IF;
        END $$
    """)
    op.execute("ALTER TABLE data_case_event DROP COLUMN inspection")
