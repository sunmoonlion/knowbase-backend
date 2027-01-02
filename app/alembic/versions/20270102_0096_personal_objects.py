"""Keep personal decisions separate from public graph approvals."""

from alembic import op

revision = "20270102_0096"
down_revision = "20270102_0095"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE graph_personal_event(
          operation uuid PRIMARY KEY,
          owner text NOT NULL,
          edition uuid NOT NULL REFERENCES user_data_version(id),
          candidate uuid NOT NULL,
          revision integer NOT NULL CHECK(revision>0),
          action text NOT NULL CHECK(action IN
              ('link','create','exclude','defer','unlink')),
          request char(64) NOT NULL,
          proof char(64) NOT NULL,
          manual boolean NOT NULL,
          identity uuid,
          authority uuid,
          domain text,
          label text,
          entity text,
          role text CHECK(role IN('about','mentions','source')),
          term jsonb,
          recorded timestamptz NOT NULL DEFAULT clock_timestamp(),
          UNIQUE(owner,candidate,revision),
          CHECK ((action IN ('link','create'))=(identity IS NOT NULL)),
          CHECK ((identity IS NULL)=(authority IS NULL)),
          CHECK ((identity IS NULL)=(term IS NULL)),
          CHECK ((identity IS NULL)=(role IS NULL)),
          CHECK ((action='create')=(label IS NOT NULL)),
          CHECK ((label IS NULL)=(entity IS NULL)),
          CHECK (action!='create' OR
                   (identity=operation AND authority=operation AND domain IS NULL)),
          CHECK (domain IS NULL OR action='link')
        )
    """)
    op.execute(
        "CREATE INDEX personal_by_version ON graph_personal_event(edition,owner)"
    )
    op.execute("""
        CREATE INDEX personal_by_object ON graph_personal_event(owner,identity)
         WHERE identity IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE graph_personal_event IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM graph_personal_event) THEN
             RAISE EXCEPTION 'retain personal evidence decisions';
          END IF;
        END $$
    """)
    op.drop_table("graph_personal_event")
