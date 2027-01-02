"""Public identity work is scoped to a rule, a source edition and an operation."""

from alembic import op

revision = "20270102_0093"
down_revision = "20270102_0092"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE graph_operation (
            operation uuid PRIMARY KEY,
            domain text NOT NULL,
            rule uuid NOT NULL,
            actor text,
            assignment uuid,
            action text NOT NULL CHECK(action IN
                ('scan','submit','approve','return','reject','link','withdraw')),
            reason text NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 500),
            request char(64) NOT NULL,
            separation jsonb,
            recorded timestamptz NOT NULL DEFAULT statement_timestamp(),
            FOREIGN KEY(domain,rule) REFERENCES graph_rule_event(domain,operation),
            CHECK ((actor IS NULL)=(action='link')),
            CHECK ((assignment IS NULL)=(action='link')),
            CHECK ((separation IS NOT NULL)=(action IN ('approve','return','reject')))
        )
    """)
    op.execute("""
        CREATE TABLE graph_scan (
            id uuid PRIMARY KEY,
            batch uuid REFERENCES graph_operation,
            rule uuid NOT NULL REFERENCES graph_rule_event(operation),
            arrival uuid NOT NULL REFERENCES knowledge_arrival,
            edition uuid NOT NULL REFERENCES user_data_version,
            message uuid NOT NULL UNIQUE,
            state text NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued','examined','unavailable','superseded')),
            finished timestamptz,
            CHECK ((state='queued')=(finished IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX graph_scan_current ON graph_scan(rule,arrival)
        WHERE state!='unavailable'
    """)
    op.execute("CREATE INDEX graph_scan_batch ON graph_scan(batch)")
    op.execute("CREATE INDEX graph_scan_edition ON graph_scan(edition)")
    op.execute("""
        CREATE TABLE graph_candidate (
            id uuid PRIMARY KEY,
            scan uuid NOT NULL REFERENCES graph_scan,
            field text NOT NULL,
            entity text NOT NULL,
            namespace text NOT NULL,
            identifier text NOT NULL,
            reliable boolean NOT NULL,
            UNIQUE(scan,field)
        )
    """)
    op.execute("""
        CREATE INDEX graph_identifier_lookup ON graph_candidate(namespace,identifier)
    """)
    op.execute("""
        CREATE TABLE graph_identity (
            id uuid PRIMARY KEY,
            domain text NOT NULL,
            entity text NOT NULL,
            created uuid NOT NULL UNIQUE REFERENCES graph_operation
        )
    """)
    op.execute("""
        CREATE TABLE graph_identity_event (
            operation uuid PRIMARY KEY REFERENCES graph_operation,
            candidate uuid NOT NULL REFERENCES graph_candidate,
            revision integer NOT NULL CHECK(revision > 0),
            proposal uuid REFERENCES graph_identity_event,
            identity uuid REFERENCES graph_identity,
            authority uuid REFERENCES graph_identity_event,
            label text CHECK(length(trim(label)) BETWEEN 1 AND 200),
            since timestamptz,
            until timestamptz,
            ending text CHECK(ending IN ('known','ongoing','unknown')),
            precision text CHECK(precision IN ('year','month','day','instant')),
            UNIQUE(candidate,revision),
            CHECK ((label IS NULL)=(precision IS NULL)),
            CHECK ((label IS NULL)=(since IS NULL)),
            CHECK ((label IS NULL)=(ending IS NULL)),
            CHECK ((until IS NOT NULL)=(ending IS NOT DISTINCT FROM 'known')),
            CHECK (until>since)
        )
    """)
    op.execute("""CREATE INDEX graph_identity_history
                  ON graph_identity_event(identity) WHERE identity IS NOT NULL""")
    op.execute("""
        CREATE VIEW graph_last_identity AS
        SELECT DISTINCT ON (candidate) e.*,a.domain,a.action,a.actor,a.recorded,
            a.rule,a.reason
        FROM graph_identity_event e JOIN graph_operation a USING(operation)
        ORDER BY candidate, revision DESC
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM graph_operation)
                OR EXISTS(SELECT FROM graph_scan) THEN
                RAISE EXCEPTION 'preserve identity decisions and edition checkpoints';
            END IF;
        END $$
    """)
    op.execute("DROP VIEW graph_last_identity")
    for name in (
        "graph_identity_event",
        "graph_identity",
        "graph_candidate",
        "graph_scan",
        "graph_operation",
    ):
        op.drop_table(name)
