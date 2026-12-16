"""Track method reads in flight and a withdrawal of one immutable path."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_0030"
down_revision = "20261215_0029"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_data_method_read
          ADD COLUMN withdrawal_id uuid,
          ADD COLUMN withdrawal_preview uuid,
          ADD UNIQUE (beneficiary,withdrawal_id),
          ADD CHECK ((withdrawal_id IS NULL) = (withdrawal_preview IS NULL)),
          ADD CHECK (withdrawal_id IS NULL OR revoked_at IS NOT NULL)
    """)
    op.execute("""
        CREATE TABLE user_data_method_access (
            operation_id uuid PRIMARY KEY,
            beneficiary varchar(255) NOT NULL,
            call_id uuid NOT NULL,
            started_at timestamptz NOT NULL,
            finished_at timestamptz,
            released boolean,
            CHECK ((finished_at IS NULL) = (released IS NULL)),
            FOREIGN KEY (beneficiary,call_id)
              REFERENCES user_data_method_read(beneficiary,call_id)
        )
    """)
    op.execute("""
        CREATE INDEX method_access_path
          ON user_data_method_access(beneficiary,call_id)
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM user_data_method_access)
            OR EXISTS (SELECT FROM user_data_method_read
                       WHERE withdrawal_id IS NOT NULL)
    """)
    ):
        raise RuntimeError("Preserve recorded reads and withdrawals before rollback")
    op.drop_table("user_data_method_access")
    op.drop_column("user_data_method_read", "withdrawal_preview")
    op.drop_column("user_data_method_read", "withdrawal_id")
