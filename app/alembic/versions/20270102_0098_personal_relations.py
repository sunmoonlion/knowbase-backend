"""Retain a directed relation's source and rule on the personal decision."""

from alembic import op

revision = "20270102_0098"
down_revision = "20270102_0097"


def constraints(*, relations: bool) -> None:
    links = "'link','create'" + (",'connect'" if relations else "")
    domain = "action IN ('link','connect')" if relations else "action='link'"
    role = (
        "(action IN ('link','create'))=(role IS NOT NULL)"
        if relations
        else "(identity IS NULL)=(role IS NULL)"
    )
    op.execute(f"""
        ALTER TABLE graph_personal_event
            DROP CONSTRAINT graph_personal_event_action_check,
            DROP CONSTRAINT graph_personal_event_check,
            DROP CONSTRAINT graph_personal_event_check3,
            DROP CONSTRAINT graph_personal_event_check7,
            ADD CONSTRAINT graph_personal_event_action_check
              CHECK(action IN ({links},'exclude','defer','unlink')),
            ADD CONSTRAINT graph_personal_event_check
              CHECK((action IN ({links}))=(identity IS NOT NULL)),
            ADD CONSTRAINT graph_personal_event_check3
              CHECK({role}),
            ADD CONSTRAINT graph_personal_event_check7
              CHECK(domain IS NULL OR {domain})
    """)


def upgrade() -> None:
    constraints(relations=True)
    op.execute("""
        ALTER TABLE graph_personal_event
            ADD subject uuid, ADD origin uuid, ADD predicate text,
            ADD rule uuid REFERENCES graph_rule_event(operation),
            ADD CONSTRAINT personal_endpoints CHECK (
              (action='connect' AND subject IS NOT NULL AND origin IS NOT NULL
               AND subject<>identity AND predicate IS NOT NULL AND rule IS NOT NULL
               AND domain IS NOT NULL AND reason IS NOT NULL AND work IS NOT NULL)
               OR (action<>'connect' AND subject IS NULL AND origin IS NULL
                   AND predicate IS NULL AND rule IS NULL))
    """)
    op.execute("""
        CREATE INDEX personal_outgoing ON graph_personal_event
            (owner,subject,domain,predicate) WHERE action='connect'
    """)
    op.execute("""
        CREATE INDEX personal_incoming ON graph_personal_event
            (owner,identity,domain,predicate) WHERE action='connect'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE graph_personal_event IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM graph_personal_event WHERE action='connect') THEN
             RAISE EXCEPTION 'retain personal object relations';
          END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE graph_personal_event DROP COLUMN subject, DROP COLUMN origin,
          DROP COLUMN predicate, DROP COLUMN rule
    """)
    constraints(relations=False)
