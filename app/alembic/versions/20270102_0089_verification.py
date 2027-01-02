"""Keep each use's reviewed verification requirements and the decision evidence."""

from alembic import op

revision = "20270102_0089"
down_revision = "20270102_0088"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE verification_scope (
            subject varchar(255) NOT NULL,
            doc_type varchar(32) NOT NULL,
            purpose varchar(16) NOT NULL CHECK (purpose IN ('delegation','test')),
            can_edit boolean NOT NULL DEFAULT false,
            can_publish boolean NOT NULL DEFAULT false,
            CHECK (can_edit OR can_publish),
            PRIMARY KEY(subject,doc_type,purpose)
        )
    """)
    op.execute("""
        CREATE TABLE verification_event (
            operation uuid PRIMARY KEY,
            doc_type varchar(32) NOT NULL,
            purpose varchar(16) NOT NULL CHECK (purpose IN ('delegation','test')),
            revision integer NOT NULL CHECK (revision>0),
            action text NOT NULL CHECK (action IN ('save','publish','retire')),
            actor varchar(255) NOT NULL,
            reason text NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 500),
            proposal uuid NOT NULL,
            requirements jsonb,
            impact jsonb NOT NULL CHECK (jsonb_typeof(impact)='object'),
            separation jsonb,
            decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            UNIQUE (doc_type,purpose,revision),
            UNIQUE (doc_type,purpose,operation),
            FOREIGN KEY (doc_type,purpose,proposal)
                REFERENCES verification_event (doc_type,purpose,operation),
            CHECK ((action='save')=(operation=proposal)),
            CHECK ((action='save')=(requirements IS NOT NULL)),
            CHECK (jsonb_typeof(requirements)='object'),
            CHECK (jsonb_typeof(separation)='object'),
            CHECK ((action='publish')=(separation IS NOT NULL))
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM verification_event)
                OR EXISTS(SELECT FROM verification_scope) THEN
                RAISE EXCEPTION 'preserve verification requirements and assignments';
            END IF;
        END $$
    """)
    op.drop_table("verification_event")
    op.drop_table("verification_scope")
