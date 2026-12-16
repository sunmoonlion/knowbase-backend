"""Save platform decisions together with their pending acknowledgements."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_0031"
down_revision = "20261216_0030"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE user_data_platform_decision (
            subject varchar(255) NOT NULL,
            use varchar(160) NOT NULL,
            operation_id uuid NOT NULL,
            preview jsonb NOT NULL,
            reason varchar(40) NOT NULL,
            effective_at timestamptz NOT NULL,
            synced_at timestamptz,
            PRIMARY KEY (subject, use),
            UNIQUE (subject, operation_id),
            CHECK (reason IN ('withdrawn','finished','rejected','cancelled')),
            CHECK (reason='withdrawn' OR synced_at IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE user_data_platform_access (
            id uuid PRIMARY KEY,
            grant_id uuid NOT NULL REFERENCES user_data_run_grant(id),
            started_at timestamptz NOT NULL,
            finished_at timestamptz,
            released boolean,
            CHECK ((finished_at IS NULL) = (released IS NULL))
        )
    """)
    op.execute("""
        CREATE INDEX platform_access_pending ON user_data_platform_access(grant_id)
        WHERE finished_at IS NULL
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM user_data_platform_decision)
            OR EXISTS (SELECT FROM user_data_platform_access)
    """)
    ):
        raise RuntimeError(
            "Preserve platform decisions and access evidence before rollback"
        )
    op.drop_table("user_data_platform_access")
    op.drop_table("user_data_platform_decision")
