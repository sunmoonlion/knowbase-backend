"""Material ownership is independent of display and acquisition records."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_0033"
down_revision = "20261216_0032"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_data_item
            DROP COLUMN app, DROP COLUMN origin,
            DROP COLUMN origin_ref, DROP COLUMN no_resale
    """)
    op.execute("""
        CREATE INDEX ix_user_data_item_owner ON user_data_item (owner_subject)
            WHERE deleted_at IS NULL
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM user_data_item)")):
        raise RuntimeError(
            "Cannot reconstruct removed material fields for existing items"
        )
    op.drop_index("ix_user_data_item_owner")
    op.execute("""
        ALTER TABLE user_data_item
            ADD COLUMN app varchar(16),
            ADD COLUMN origin varchar(16) NOT NULL,
            ADD COLUMN origin_ref varchar(255),
            ADD COLUMN no_resale boolean NOT NULL DEFAULT false,
            ADD CONSTRAINT ck_user_data_item_app
                CHECK (app IN ('knowbench','knowlab','knowmart')),
            ADD CONSTRAINT ck_user_data_item_origin
                CHECK (origin IN ('upload','collect','purchase'))
    """)
    op.execute("""
        CREATE INDEX ix_user_data_item_owner ON user_data_item (owner_subject,app)
            WHERE deleted_at IS NULL
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_user_data_item_origin
            ON user_data_item (owner_subject,app,origin_ref)
            WHERE origin_ref IS NOT NULL
    """)
