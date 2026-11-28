"""Preserve the disclosure date and source of each public content version."""

import sqlalchemy as sa

from alembic import op

revision = "20261128_0026"
down_revision = "20261128_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_data_version", sa.Column("disclosed_on", sa.Date()))
    op.add_column("user_data_version", sa.Column("source_url", sa.Text()))
    op.execute(
        "UPDATE user_data_version v SET disclosed_on=i.disclosed_on, "
        "source_url=i.provenance->>'source_url' FROM user_data_item i "
        "WHERE i.id=v.item_id AND i.content_origin='disclosure' AND v.version_no=1"
    )


def downgrade():
    op.drop_column("user_data_version", "source_url")
    op.drop_column("user_data_version", "disclosed_on")
