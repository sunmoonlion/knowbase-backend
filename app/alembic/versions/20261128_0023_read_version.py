"""Record the exact content version that a grant actually read."""

import sqlalchemy as sa
from alembic import op

revision = "20261128_0023"
down_revision = "20261119_0022"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_data_read", sa.Column("version_no", sa.Integer()))
    op.execute("""
        UPDATE user_data_read r SET version_no = versions.version_no
        FROM (
            SELECT i.grant_id, i.item_id, v.sha256, min(i.version_no) AS version_no
            FROM user_data_run_grant_item i
            JOIN user_data_version v ON v.item_id = i.item_id AND v.version_no = i.version_no
            GROUP BY i.grant_id, i.item_id, v.sha256
            HAVING count(DISTINCT i.version_no) = 1
        ) versions
        WHERE r.grant_id = versions.grant_id AND r.item_id = versions.item_id
          AND r.sha256 = versions.sha256
    """)


def downgrade():
    op.drop_column("user_data_read", "version_no")
