"""Separate immutable meanings, decisions and the ordered release feed."""

from alembic import op

revision = "20270101_0069"
down_revision = "20270101_0068"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE semantic_mandate ADD COLUMN responsibilities text[]
          NOT NULL DEFAULT ARRAY['import'] CHECK (
            cardinality(responsibilities)>0 AND
            responsibilities <@ ARRAY['import','draft','review','publish'])
    """)
    op.execute("""
        CREATE TABLE semantic_revision (
          version uuid PRIMARY KEY,
          term uuid NOT NULL,
          revision integer NOT NULL CHECK(revision>0),
          batch uuid NOT NULL,
          code varchar(160) NOT NULL,
          context varchar(64) NOT NULL CHECK(context ~ '^[0-9a-f]{64}$'),
          kind varchar(24) NOT NULL
            CHECK(kind IN ('term','role','dimension','mapping')),
          document jsonb NOT NULL CHECK(jsonb_typeof(document)='object'
            AND document ? 'kind' AND document->>'kind'=kind),
          digest varchar(64) NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
          names text[] NOT NULL CHECK(cardinality(names)>0),
          dependencies uuid[] NOT NULL,
          UNIQUE(term,revision),
          FOREIGN KEY(batch,code) REFERENCES semantic_intake
        )
    """)
    op.execute("""CREATE INDEX semantic_revision_source
                  ON semantic_revision(context,batch,code,kind)""")
    op.execute(
        "CREATE INDEX semantic_revision_names ON semantic_revision USING gin(names)"
    )
    op.execute("""CREATE INDEX semantic_revision_references
                  ON semantic_revision USING gin(dependencies)""")
    op.execute("""
        CREATE TABLE semantic_action (
          operation uuid PRIMARY KEY,
          step bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
          version uuid NOT NULL REFERENCES semantic_revision,
          base uuid REFERENCES semantic_action,
          actor varchar(255) NOT NULL,
          mandate uuid REFERENCES semantic_mandate,
          action varchar(24) NOT NULL CHECK(action IN
            ('save','submit','return','approve','cancel','publish','retire','block')),
          reason varchar(600),
          request_digest varchar(64) NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
          preview jsonb NOT NULL CHECK(jsonb_typeof(preview)='object'
            AND preview ? 'digest'),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CHECK((action='save')=(operation=version)),
          CHECK(action='save' OR (base IS NOT NULL AND reason IS NOT NULL
             AND btrim(reason)<>''))
        )
    """)
    op.execute(
        "CREATE INDEX semantic_action_history ON semantic_action(version,step DESC)"
    )
    op.execute("""
        CREATE TABLE semantic_publication (
          event uuid PRIMARY KEY REFERENCES semantic_action,
          context varchar(64) NOT NULL,
          sequence bigint NOT NULL CHECK(sequence>0),
          manifest jsonb NOT NULL CHECK(jsonb_typeof(manifest)='object'
             AND manifest ? 'event' AND manifest->>'event'=event::text
             AND manifest ? 'context' AND manifest->>'context'=context
             AND manifest ? 'sequence' AND manifest->>'sequence'=sequence::text),
          digest varchar(64) NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
          UNIQUE(context,sequence)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM semantic_revision)
              OR EXISTS (SELECT FROM semantic_mandate
                           WHERE responsibilities<>ARRAY['import']) THEN
                RAISE EXCEPTION 'Keep meaning revisions and decisions';
            END IF;
        END $$;
    """)
    op.drop_table("semantic_publication")
    op.drop_table("semantic_action")
    op.drop_table("semantic_revision")
    op.drop_column("semantic_mandate", "responsibilities")
