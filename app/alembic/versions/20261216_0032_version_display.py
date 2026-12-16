"""An application can only present versions explicitly selected by the holder."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_0032"
down_revision = "20261216_0031"


def upgrade() -> None:
    # A material-level candidate never proves consent to any specific version.
    op.execute(
        "DELETE FROM user_data_use WHERE use LIKE 'app:%' AND version_no IS NULL"
    )
    op.execute("""
        ALTER TABLE user_data_use ADD CONSTRAINT ck_version_display
            CHECK (use NOT LIKE 'app:%' OR
              (use IN ('app:knowbench','app:knowlab') AND item_id IS NOT NULL
               AND version_no IS NOT NULL AND version_no > 0))
    """)
    op.drop_index("uq_user_data_use_live")
    op.execute("""
        CREATE UNIQUE INDEX uq_user_data_use_live
            ON user_data_use(subject,item_id,use)
            WHERE withdrawn_at IS NULL AND item_id IS NOT NULL AND use NOT LIKE 'app:%'
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_version_display_live
            ON user_data_use(subject,item_id,use,version_no)
            WHERE withdrawn_at IS NULL AND use LIKE 'app:%'
    """)
    op.execute("""
        CREATE TABLE user_data_display_decision (
            subject varchar(255) NOT NULL,
            operation_id uuid NOT NULL,
            preview jsonb NOT NULL,
            effective_at timestamptz NOT NULL,
            PRIMARY KEY (subject,operation_id)
        )
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM user_data_display_decision)
            OR EXISTS (SELECT FROM user_data_use WHERE use LIKE 'app:%')
    """)
    ):
        raise RuntimeError("Preserve version display decisions before rollback")
    op.drop_table("user_data_display_decision")
    op.drop_index("uq_version_display_live")
    op.drop_index("uq_user_data_use_live")
    op.drop_constraint("ck_version_display", "user_data_use")
    op.execute("""
        CREATE UNIQUE INDEX uq_user_data_use_live ON user_data_use(subject,item_id,use)
            WHERE withdrawn_at IS NULL AND item_id IS NOT NULL
    """)
