"""Keep approved reading history and one explicit choice per version and kind."""

from alembic import op

revision = "20261231_0056"
down_revision = "20261231_0055"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_data_rendition ADD CONSTRAINT reading_identity
        UNIQUE (id,version_id,kind)
    """)
    op.execute("""
        CREATE TABLE approved_reading(
          rendition_id uuid PRIMARY KEY,
          version_id uuid NOT NULL,
          kind varchar(16) NOT NULL,
          operation uuid NOT NULL UNIQUE,
          current boolean NOT NULL,
          approved_at timestamptz NOT NULL,
          FOREIGN KEY(rendition_id,version_id,kind)
            REFERENCES user_data_rendition(id,version_id,kind) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX current_reading ON approved_reading(version_id,kind)
            WHERE current
    """)
    # An existing, successful attempt has a receipt. Multiple proven attempts
    # retain their history without choosing on behalf of the reviewer.
    op.execute("""
        INSERT INTO approved_reading
          (rendition_id,version_id,kind,operation,current,approved_at)
        SELECT r.id,r.version_id,r.kind,a.operation,
               count(*) OVER (PARTITION BY r.version_id,r.kind)=1, r.ready_at
          FROM user_data_rendition r
          JOIN reading_attempt a ON a.rendition_id=r.id AND a.version_id=r.version_id
             AND a.kind=r.kind AND a.rule=r.processor_version
          JOIN user_data_run_grant g ON g.id=a.grant_id
          JOIN user_data_version v ON v.id=r.version_id
          JOIN user_data_item i ON i.id=v.item_id AND g.beneficiary=i.owner_subject
          JOIN user_data_run_grant_item x ON x.grant_id=g.id
            AND x.item_id=v.item_id AND x.version_no=v.version_no
         WHERE r.status='ready' AND r.processor='knowfeed'
           AND r.sha256 ~ '^[a-f0-9]{64}$' AND r.ready_at IS NOT NULL
           AND g.process='processing' AND a.withdrawn_at IS NULL
           AND g.executor_app='knowfeed' AND g.ref='reading:'||a.operation::text
           AND x.content_owner=i.owner_subject AND x.basis='processing'
           AND x.basis_ref='processing:'||v.id::text AND g.issued_at<=r.ready_at
           AND r.ready_at<g.expires_at AND (g.revoked_at IS NULL
                OR r.ready_at<=g.revoked_at)
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM approved_reading p LEFT JOIN reading_attempt a
            ON p.rendition_id=a.rendition_id AND p.operation=a.operation
            WHERE a.operation IS NULL OR NOT p.current) THEN
            RAISE EXCEPTION 'cannot discard approved reading history';
          END IF;
        END $$;
    """)
    op.execute("DROP TABLE approved_reading")
    op.execute("ALTER TABLE user_data_rendition DROP CONSTRAINT reading_identity")
