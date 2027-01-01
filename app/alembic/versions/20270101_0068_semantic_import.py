"""Keep an import decision, its rejected rows and the accepted source references."""

from alembic import op

revision = "20270101_0068"
down_revision = "20270101_0067"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE semantic_mandate(
          id uuid PRIMARY KEY,
          space varchar(64) NOT NULL CHECK(space ~ '^(organization|personal):[a-zA-Z0-9_-]{1,48}$'),
          title varchar(120) NOT NULL CHECK(btrim(title)<>''),
          subject varchar(255) NOT NULL CHECK(btrim(subject)<>''),
          source varchar(64) NOT NULL,
          revision varchar(64) NOT NULL,
          purpose varchar(48) NOT NULL,
          valid_from timestamptz NOT NULL,
          valid_until timestamptz NOT NULL CHECK(valid_until>valid_from),
          withdrawn_at timestamptz,
          FOREIGN KEY(source,revision) REFERENCES semantic_source
        )
    """)
    op.execute("""CREATE INDEX semantic_mandate_grantee
                  ON semantic_mandate(subject,source,revision,purpose) WHERE withdrawn_at IS NULL""")
    op.execute("""
        CREATE TABLE semantic_import(
          operation uuid PRIMARY KEY,
          previous uuid,
          actor varchar(255) NOT NULL,
          space varchar(64) NOT NULL,
          mandate uuid REFERENCES semantic_mandate,
          source varchar(64) NOT NULL,
          revision varchar(64) NOT NULL,
          purpose varchar(48) NOT NULL,
          request_digest varchar(64) NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
          receipt jsonb NOT NULL CHECK(jsonb_typeof(receipt)='object'
                AND receipt ? 'operation' AND receipt->>'operation'=operation::text),
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY(source,revision) REFERENCES semantic_source,
          UNIQUE(operation,space,source,revision,purpose),
          FOREIGN KEY(previous,space,source,revision,purpose)
            REFERENCES semantic_import(operation,space,source,revision,purpose),
          CHECK((space='public')=(mandate IS NULL))
        )
    """)
    op.execute("""CREATE INDEX semantic_import_inbox
                  ON semantic_import(space,source,revision,purpose,created_at DESC)""")
    op.execute("""
        CREATE TABLE semantic_intake(
          batch uuid NOT NULL,
          space varchar(64) NOT NULL,
          source varchar(64) NOT NULL,
          revision varchar(64) NOT NULL,
          code varchar(160) NOT NULL,
          purpose varchar(48) NOT NULL,
          digest varchar(64) NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
          PRIMARY KEY(batch,code),
          FOREIGN KEY(batch,space,source,revision,purpose)
                REFERENCES semantic_import(operation,space,source,revision,purpose),
          FOREIGN KEY(source,revision,code) REFERENCES semantic_concept,
          UNIQUE(space,source,revision,code,purpose)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
        IF EXISTS(SELECT FROM semantic_import) OR EXISTS(SELECT FROM semantic_mandate) THEN
            RAISE EXCEPTION 'Preserve semantic intake evidence and mandates';
        END IF;
        END $$;
    """)
    op.drop_table("semantic_intake")
    op.drop_table("semantic_import")
    op.drop_table("semantic_mandate")
