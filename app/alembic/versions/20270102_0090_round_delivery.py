"""Index a complete delivery without storing another copy of a private response."""

from alembic import op

revision = "20270102_0090"
down_revision = "20270102_0089"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE round_delivery(
            event uuid PRIMARY KEY,
            digest text NOT NULL CHECK(digest~'^[a-f0-9]{64}$'),
            consent uuid NOT NULL REFERENCES user_data_use,
            subscription uuid NOT NULL,
            number uuid NOT NULL,
            revision bigint NOT NULL CHECK(revision>0),
            demand uuid NOT NULL,
            accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(subscription, number, revision)
        )
    """)
    op.execute("""
        CREATE TABLE round_member(
            event uuid NOT NULL REFERENCES round_delivery,
            member uuid NOT NULL,
            holding uuid NOT NULL REFERENCES user_data_holding,
            version_id uuid NOT NULL REFERENCES user_data_version,
            handoff uuid NOT NULL,
            PRIMARY KEY(event,member)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM round_delivery) THEN
                RAISE EXCEPTION 'preserve confirmed subscription deliveries';
            END IF;
        END $$
    """)
    op.drop_table("round_member")
    op.drop_table("round_delivery")
