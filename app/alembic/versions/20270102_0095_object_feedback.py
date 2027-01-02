"""A report always references one disclosed public basis and exact revision."""

from alembic import op

revision = "20270102_0095"
down_revision = "20270102_0094"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE graph_feedback(
          id uuid PRIMARY KEY,
          owner text NOT NULL,
          assertion uuid NOT NULL,
          reported integer NOT NULL,
          support uuid NOT NULL,
          instant timestamptz,
          snapshot char(64) NOT NULL,
          FOREIGN KEY(assertion, reported)
            REFERENCES graph_verdict(assertion, revision),
          FOREIGN KEY(assertion, support) REFERENCES graph_support(assertion, id)
        )
    """)
    op.execute("CREATE INDEX feedback_by_owner ON graph_feedback(owner,assertion)")
    op.execute(
        "CREATE INDEX feedback_by_assertion ON graph_feedback(assertion,reported)"
    )
    op.execute("""
        CREATE TABLE graph_feedback_step(
          operation uuid PRIMARY KEY,
          feedback uuid NOT NULL REFERENCES graph_feedback,
          revision integer NOT NULL CHECK(revision>=1),
          action text NOT NULL CHECK(action IN
            ('report','accept','request','supplement','resolve')),
          message text NOT NULL CHECK(length(btrim(message)) BETWEEN 1 AND 1000),
          actor text NOT NULL,
          assignment uuid,
          request char(64) NOT NULL,
          observed integer,
          decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          notice text CHECK(notice IN
                    ('queued','waiting','outdated','received','superseded')),
          digest text CHECK(digest ~ '^[a-f0-9]{64}$'),
          confirmed_at timestamptz,
          check_after timestamptz,
          UNIQUE(feedback,revision),
          CHECK((revision=1)=(action='report')),
          CHECK((assignment IS NULL)=(action IN ('report','supplement'))),
          CHECK((assignment IS NULL)=(notice IS NULL)),
          CHECK((notice IS NOT DISTINCT FROM 'waiting')=(check_after IS NOT NULL)),
          CHECK(coalesce(notice IN ('received','superseded','outdated'),false)=
                (confirmed_at IS NOT NULL)),
          CHECK(notice IS NULL OR notice IN ('queued','outdated') OR digest IS NOT NULL)
        )
    """)
    op.execute("""CREATE INDEX feedback_notice_due
        ON graph_feedback_step(check_after,operation)
        WHERE notice='waiting'""")
    op.execute("""
        CREATE VIEW graph_current_feedback AS
          SELECT DISTINCT ON (feedback) feedback,revision,operation,action,decided_at
          FROM graph_feedback_step ORDER BY feedback,revision DESC
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE graph_feedback,graph_feedback_step IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM graph_feedback) THEN
             RAISE EXCEPTION 'retain public feedback and inbox receipts';
          END IF;
        END $$
    """)
    op.execute("DROP VIEW graph_current_feedback")
    op.drop_table("graph_feedback_step")
    op.drop_table("graph_feedback")
