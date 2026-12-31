"""Reserve a stable receipt and a private object namespace before transfer."""

from alembic import op

revision = "20261231_0047"
down_revision = "20261231_0046"


def upgrade():
    op.execute("""
    CREATE TABLE library_upload (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      subject varchar(255) NOT NULL,
      batch uuid NOT NULL,
      item uuid NOT NULL,
      manifest jsonb NOT NULL,
      parts jsonb NOT NULL,
      state varchar(20) NOT NULL,
      created_at timestamptz NOT NULL,
      expires_at timestamptz NOT NULL,
      decision varchar(64),
      receipt jsonb,
      cleaned boolean NOT NULL,
      CONSTRAINT uq_library_upload_owner UNIQUE (subject,item),
      CONSTRAINT ck_library_upload_state CHECK (
        state IN ('transferring','ready','removed','expired','saved')
        AND ((state='saved')=(receipt IS NOT NULL AND decision IS NOT NULL))
      )
    )""")
    op.execute(
        "CREATE INDEX ix_library_upload_batch "
        "ON library_upload (subject,batch,created_at)"
    )
    op.execute(
        "CREATE INDEX ix_library_upload_cleanup ON library_upload (cleaned,expires_at)"
    )


def downgrade():
    op.execute("""
    DO $$ BEGIN
        IF EXISTS (SELECT FROM library_upload) THEN
            RAISE EXCEPTION 'retain original transfers and receipts before rollback';
        END IF;
    END $$""")
    op.drop_table("library_upload")
