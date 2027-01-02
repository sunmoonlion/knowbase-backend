"""Public assertions retain each separately governed evidentiary basis."""

from alembic import op

revision = "20270102_0094"
down_revision = "20270102_0093"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE graph_assertion (
            id uuid PRIMARY KEY,
            domain text NOT NULL,
            rule uuid NOT NULL,
            signature char(64) NOT NULL UNIQUE,
            subject uuid NOT NULL REFERENCES graph_identity,
            predicate text NOT NULL,
            exclusive boolean NOT NULL,
            caption text NOT NULL,
            target uuid REFERENCES graph_identity,
            value jsonb,
            fact uuid REFERENCES user_data_fact,
            since timestamptz NOT NULL,
            until timestamptz,
            precision text NOT NULL
                CHECK(precision IN ('year','month','day','instant')),
            ending text NOT NULL CHECK(ending IN ('known','ongoing','unknown')),
            FOREIGN KEY(domain,rule) REFERENCES graph_rule_event(domain,operation),
            CHECK (num_nonnulls(target, value, fact)=1),
            CHECK ((until IS NOT NULL)=(ending='known')),
            CHECK (until>since)
        )
    """)
    for endpoint in ("subject", "target"):
        op.execute(f"""CREATE INDEX graph_by_{endpoint}
            ON graph_assertion(domain,{endpoint},predicate,since)""")
    op.execute("""
        CREATE TABLE graph_support (
            id uuid PRIMARY KEY,
            assertion uuid NOT NULL REFERENCES graph_assertion,
            arrival uuid NOT NULL REFERENCES knowledge_arrival,
            edition uuid NOT NULL REFERENCES user_data_version,
            field text NOT NULL CHECK(field IN ('original','text','pages','table')),
            pin uuid NOT NULL,
            part integer NOT NULL CHECK(part>=0),
            line integer NOT NULL CHECK(line>0),
            digest char(64) NOT NULL,
            stance text NOT NULL CHECK(stance IN ('supports','disputes')),
            UNIQUE(assertion,id),
            UNIQUE(assertion,arrival,field,pin,part,line),
            CHECK ((field='original')=(pin=edition))
        )
    """)
    op.execute("CREATE INDEX graph_by_edition ON graph_support(edition,assertion)")
    op.execute("""
        CREATE TABLE graph_verdict (
            operation uuid PRIMARY KEY REFERENCES graph_operation,
            assertion uuid NOT NULL,
            revision integer NOT NULL CHECK(revision>0),
            support uuid NOT NULL,
            proposal uuid REFERENCES graph_verdict,
            reading uuid REFERENCES user_data_read,
            FOREIGN KEY(assertion,support) REFERENCES graph_support(assertion,id),
            UNIQUE(assertion,revision)
        )
    """)
    op.execute("""CREATE INDEX graph_verdict_history
                    ON graph_verdict(support,revision DESC)""")
    op.execute("""
        CREATE VIEW graph_last_support AS
        SELECT DISTINCT ON (support) v.*,a.action,a.actor,a.reason,a.recorded
        FROM graph_verdict v JOIN graph_operation a USING(operation)
        ORDER BY support, revision DESC
    """)
    op.execute("""
        CREATE TABLE graph_adoption (
            assertion uuid PRIMARY KEY,
            revision integer NOT NULL,
            adopted timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(assertion, revision)
                REFERENCES graph_verdict(assertion,revision)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM graph_assertion) THEN
                RAISE EXCEPTION 'retain assertion evidence and decisions';
            END IF;
        END $$
    """)
    op.drop_table("graph_adoption")
    op.execute("DROP VIEW graph_last_support")
    for name in ("graph_verdict", "graph_support", "graph_assertion"):
        op.drop_table(name)
