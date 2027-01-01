"""Track per-object cleanup intent independently from the upload receipt."""

import sqlalchemy as sa

from alembic import op

revision = "20270102_0080"
down_revision = "20270102_0079"


def upgrade() -> None:
    op.execute("ALTER TABLE library_upload ADD COLUMN cleanup jsonb")
    op.execute("""
      UPDATE library_upload SET cleanup=jsonb_build_object('prior',true)
      WHERE NOT cleaned
        AND (state IN ('removed','saved','expired') OR expires_at<=now())
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM library_upload
         WHERE cleanup IS NOT NULL AND cleanup<>jsonb_build_object('prior',true))
    """)
    ):
        raise RuntimeError("cannot discard staged object cleanup records")
    op.drop_column("library_upload", "cleanup")
