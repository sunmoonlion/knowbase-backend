"""A private grant is a specific, versioned right. Never an asset-wide holding."""

from alembic import op

revision = "20270102_0083"
down_revision = "20270102_0082"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowledge_share(
          share_id uuid NOT NULL,
          revision integer NOT NULL CHECK(revision>0),
          operation uuid NOT NULL UNIQUE,
          command_digest text NOT NULL,
          action text NOT NULL
            CHECK(action IN ('share','narrow','withdraw','upstream')),
          decided_at timestamptz NOT NULL,
          sender text NOT NULL,
          recipient text NOT NULL,
          recipient_binding uuid NOT NULL REFERENCES auth_user(id),
          edition uuid NOT NULL REFERENCES user_data_version(id),
          title text NOT NULL,
          holding uuid REFERENCES user_data_holding(id),
          parent uuid,
          parent_revision integer,
          pins jsonb NOT NULL,
          terms jsonb NOT NULL,
          expires_at timestamptz NOT NULL,
          ended boolean NOT NULL,
          impact jsonb NOT NULL,
          notice text NOT NULL DEFAULT 'queued'
            CHECK(notice IN ('queued','received','superseded','outdated')),
          digest text,
          confirmed_at timestamptz,
          PRIMARY KEY(share_id,revision),
          FOREIGN KEY(parent,parent_revision)
            REFERENCES knowledge_share(share_id,revision) MATCH FULL,
          CHECK(sender<>recipient AND (holding IS NULL)<>(parent IS NULL)),
          CHECK((action='share')=(revision=1)),
          CHECK((action='withdraw' OR action='upstream') OR NOT ended),
          CHECK(action<>'withdraw' OR ended),
          CHECK(ended OR expires_at>decided_at)
        )
    """)
    op.execute(
        "CREATE INDEX share_recipient ON "
        "knowledge_share(recipient,share_id,revision DESC)"
    )
    op.execute(
        "CREATE INDEX share_sender ON knowledge_share(sender,share_id,revision DESC)"
    )
    op.execute(
        "CREATE INDEX share_edition ON knowledge_share(edition,share_id,revision DESC)"
    )
    op.execute(
        "CREATE INDEX share_parent ON knowledge_share(parent) WHERE parent IS NOT NULL"
    )
    op.execute("""
        CREATE VIEW current_share AS
           SELECT DISTINCT ON (share_id) * FROM knowledge_share
             ORDER BY share_id,revision DESC
    """)

    op.execute("""
        CREATE VIEW shareable_reading AS
        WITH candidates AS (
          SELECT v.id AS edition,v.item_id,'original' AS kind,v.version_no AS revision,
                 v.sha256,true AS preferred FROM user_data_version v
          UNION ALL
          SELECT v.id,v.item_id,r.kind,r.rendition_no,r.sha256,p.current
            FROM approved_reading p JOIN user_data_rendition r ON r.id=p.rendition_id
            JOIN user_data_version v ON v.id=p.version_id
           WHERE r.status='ready' AND r.kind IN ('text','pages','table')
             AND r.sha256 IS NOT NULL
        )
        SELECT c.edition,c.kind,c.preferred,
               jsonb_build_object('revision',c.revision,'sha256',c.sha256) AS pin
          FROM candidates c JOIN user_data_item i ON i.id=c.item_id
         WHERE i.disabled_at IS NULL AND i.purged_at IS NULL
           AND NOT EXISTS(SELECT FROM retiring_edition WHERE edition=c.edition)
           AND NOT EXISTS(SELECT FROM edition_limit e WHERE e.edition=c.edition AND
              (e.facet='disable' OR (e.facet='reading' AND e.value=c.kind)))
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_share IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM knowledge_share) THEN
            RAISE EXCEPTION 'Preserve the share revisions and their delivery evidence';
          END IF;
        END $$
    """)
    op.execute("DROP VIEW shareable_reading")
    op.execute("DROP VIEW current_share")
    op.execute("DROP TABLE knowledge_share")
