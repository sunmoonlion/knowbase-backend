"""Record completed expert binding snapshots, including empty sets."""

import sqlalchemy as sa

from alembic import op

revision = "20261128_0025"
down_revision = "20261128_0024"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_data_binding_freeze",
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("use", sa.String(160), primary_key=True),
    )
    op.execute(
        "INSERT INTO user_data_binding_freeze(subject, use) "
        "SELECT DISTINCT subject, use FROM user_data_use "
        "WHERE created_via = 'knowlab-delivery' AND use LIKE 'expert:%@%' "
    )


def downgrade():
    op.drop_table("user_data_binding_freeze")
