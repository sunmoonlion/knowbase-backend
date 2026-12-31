"""One return per reading, linked to the exact intake and any later answer."""

from alembic import op

revision = "20261231_0061"
down_revision = "20261231_0060"


def _events(extra: str) -> None:
    op.execute(f"""
        ALTER TABLE data_case_event DROP CONSTRAINT data_case_event_kind_check,
          ADD CONSTRAINT data_case_event_kind_check
            CHECK (kind IN ('received','claim','assign','revoked','resolved'{extra}))
    """)


def upgrade() -> None:
    _events(",'returned','supplemented'")
    op.execute("""
        CREATE TABLE reading_return (
          operation uuid PRIMARY KEY REFERENCES data_case_event(operation),
          sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
          source uuid NOT NULL UNIQUE REFERENCES reading_attempt(operation),
          upload uuid REFERENCES library_upload(id),
          arrival uuid REFERENCES knowledge_arrival(id),
          problem text NOT NULL CHECK (problem IN ('damaged','content','format')),
          field text NOT NULL CHECK (length(btrim(field)) BETWEEN 1 AND 128),
          location text NOT NULL CHECK (length(btrim(location)) BETWEEN 1 AND 240),
          signature text NOT NULL CHECK (signature ~ '^[0-9a-f]{64}$'),
          snapshot text NOT NULL CHECK (snapshot ~ '^[0-9a-f]{64}$'),
          reply uuid UNIQUE REFERENCES data_case_event(operation),
          CHECK ((upload IS NULL) <> (arrival IS NULL))
        )
    """)
    op.execute(
        "CREATE INDEX upload_requests ON reading_return(upload) "
        "WHERE upload IS NOT NULL"
    )

    op.execute("""
        CREATE VIEW open_upload_return AS
        SELECT r.operation,r.upload,f.subject
          FROM reading_return r
          JOIN library_upload f ON f.id=r.upload AND f.state='saved'
          JOIN data_case_event e ON e.operation=r.operation
          JOIN data_case c ON c.id=e.case_id AND c.closed_at IS NULL
          JOIN reading_attempt a ON a.operation=r.source AND a.rendition_id=c.source_id
          JOIN user_data_version v ON v.id=a.version_id
          JOIN user_data_item i ON i.id=v.item_id AND i.current_version=v.version_no
          JOIN user_data_use u ON u.id=a.basis AND u.subject=i.owner_subject
             AND u.version_no=v.version_no AND u.item_id=i.id
          JOIN user_data_run_grant g ON g.id=a.grant_id
         WHERE i.content_origin='upload' AND i.owner_subject=f.subject
           AND r.reply IS NULL
           AND f.receipt->>'material_id'=i.id::text
           AND f.receipt->>'version_no'=v.version_no::text
           AND v.sha256=f.manifest->>'sha256'
           AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
           AND a.withdrawn_at IS NULL AND u.withdrawn_at IS NULL
           AND (g.revoked_at IS NULL OR g.revoke_reason='released')
           AND u.use='processing:'||v.id::text
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE data_case_event,reading_return IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM reading_return) OR EXISTS(
            SELECT FROM data_case_event WHERE kind IN ('returned','supplemented')
          ) THEN
            RAISE EXCEPTION 'cannot discard reading returns or supplements';
          END IF;
        END $$
    """)
    op.execute("DROP VIEW open_upload_return")
    op.drop_table("reading_return")
    _events("")
