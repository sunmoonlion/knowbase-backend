"""A pending amendment must not replace a published public name."""

from alembic import op

revision = "20270102_0099"
down_revision = "20270102_0098"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE graph_identity_event ADD COLUMN impact char(64)
            CHECK (impact IS NULL OR (
                authority IS NOT NULL AND label IS NOT NULL
                AND impact ~ '^[0-9a-f]{64}$'
            ))
    """)
    op.execute("""
        CREATE VIEW graph_current_name AS
        SELECT * FROM (
            SELECT DISTINCT ON (candidate)
                e.operation,e.candidate,e.identity,e.label,e.since,e.until,
                e.ending,e.precision,a.domain,a.action,a.recorded
            FROM graph_identity_event e JOIN graph_operation a USING(operation)
            WHERE a.action IN ('approve','withdraw')
            ORDER BY candidate,revision DESC
        ) latest WHERE action='approve'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM graph_identity_event WHERE impact IS NOT NULL)
            THEN RAISE EXCEPTION 'preserve identity corrections and previous decisions';
            END IF;
        END $$
    """)
    op.execute("DROP VIEW graph_current_name")
    op.execute("ALTER TABLE graph_identity_event DROP COLUMN impact")
