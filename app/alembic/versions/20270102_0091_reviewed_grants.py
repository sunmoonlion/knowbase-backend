"""Preserve which data request and revision authorized the original inputs."""

from alembic import op

revision = "20270102_0091"
down_revision = "20270102_0090"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_data_run_grant
          ADD COLUMN resolution_id uuid,
          ADD COLUMN resolution_revision integer,
          ADD CONSTRAINT fk_grant_resolution
            FOREIGN KEY(resolution_id,resolution_revision)
            REFERENCES user_data_resolution(id,revision) MATCH FULL,
          ADD CONSTRAINT ck_grant_resolution
            CHECK(resolution_id IS NULL OR process IN ('test','delegation'))
    """)
    op.execute("""
        CREATE INDEX ix_resolution_task ON user_data_resolution
           (subject,app,task_ref) WHERE task_ref IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM user_data_run_grant
                 WHERE resolution_id IS NOT NULL) THEN
                RAISE EXCEPTION 'preserve reviewed grants';
            END IF;
        END $$
    """)
    op.drop_index("ix_resolution_task", table_name="user_data_resolution")
    op.execute("""
        ALTER TABLE user_data_run_grant
          DROP COLUMN resolution_id,
          DROP COLUMN resolution_revision
    """)
