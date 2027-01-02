"""Bind a personal decision to one released proposal, without copying its text."""

from alembic import op

revision = "20270102_0097"
down_revision = "20270102_0096"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE graph_personal_event
          ADD work uuid REFERENCES organization_work(id),
          ADD position smallint CHECK (position BETWEEN 0 AND 23),
          ADD suggestion char(64),
          ADD reason text CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
          ADD CONSTRAINT personal_organization CHECK (
              (work IS NULL AND position IS NULL AND suggestion IS NULL)
              OR (work IS NOT NULL AND position IS NOT NULL AND suggestion IS NOT NULL
                  AND NOT manual AND reason IS NOT NULL))
    """)
    op.execute("""
        CREATE INDEX personal_by_proposal ON graph_personal_event(work,position)
         WHERE work IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE graph_personal_event IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM graph_personal_event WHERE work IS NOT NULL
            OR reason IS NOT NULL) THEN
             RAISE EXCEPTION 'retain organized evidence decisions';
          END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE graph_personal_event DROP COLUMN work, DROP COLUMN position,
          DROP COLUMN suggestion, DROP COLUMN reason
    """)
