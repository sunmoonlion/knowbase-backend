"""Scope the object desk and preserve every rule decision and its evidence."""

from alembic import op

revision = "20270102_0092"
down_revision = "20270102_0091"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE graph_mandate (
            subject text NOT NULL,
            domain text NOT NULL CHECK (domain ~ '^[a-z][a-z0-9_]{0,47}$'),
            assignment uuid UNIQUE NOT NULL,
            can_edit boolean NOT NULL DEFAULT false,
            can_review boolean NOT NULL DEFAULT false,
            can_publish boolean NOT NULL DEFAULT false,
            PRIMARY KEY(subject,domain),
            CHECK (can_edit OR can_review OR can_publish)
        )
    """)
    op.execute("""
        CREATE TABLE graph_source (
            domain text NOT NULL CHECK (domain ~ '^[a-z][a-z0-9_]{0,47}$'),
            channel text NOT NULL CHECK (length(trim(channel)) BETWEEN 1 AND 200),
            kind text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_]{0,39}$'),
            PRIMARY KEY(domain,channel,kind)
        )
    """)
    op.execute("""
        CREATE TABLE graph_rule_event (
            operation uuid PRIMARY KEY,
            domain text NOT NULL,
            revision integer NOT NULL CHECK (revision>0),
            action text NOT NULL CHECK (action IN ('save','publish','retire')),
            assignment uuid NOT NULL,
            actor text NOT NULL,
            reason text NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 500),
            proposal uuid NOT NULL,
            request char(64) NOT NULL,
            definition jsonb,
            impact jsonb NOT NULL CHECK (jsonb_typeof(impact)='object'),
            separation jsonb,
            recorded timestamptz NOT NULL DEFAULT statement_timestamp(),
            UNIQUE(domain,revision),
            UNIQUE(domain,operation),
            FOREIGN KEY(domain,proposal) REFERENCES graph_rule_event(domain,operation),
            CHECK ((action='save')=(operation=proposal)),
            CHECK ((action='save')=(definition IS NOT NULL)),
            CHECK (jsonb_typeof(definition)='object'),
            CHECK (jsonb_typeof(separation)='object'),
            CHECK ((action='publish')=(separation IS NOT NULL))
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM graph_rule_event)
                OR EXISTS(SELECT FROM graph_mandate)
                OR EXISTS(SELECT FROM graph_source) THEN
                RAISE EXCEPTION 'preserve object rules, mandates and source scopes';
            END IF;
        END $$
    """)
    op.drop_table("graph_rule_event")
    op.drop_table("graph_source")
    op.drop_table("graph_mandate")
