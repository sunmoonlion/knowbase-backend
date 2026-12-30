"""Keep confirmed uploads within their original scope, never add collection."""

from alembic import op

revision = "20261231_0043"
down_revision = "20261231_0042"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE library_display_preference (
            subject varchar(255) NOT NULL,
            revision integer NOT NULL,
            operation_id uuid,
            decided_at timestamptz NOT NULL,
            choices jsonb NOT NULL,
            PRIMARY KEY(subject, revision),
            UNIQUE(subject, operation_id)
        )
    """)
    # Never infer a decision from the old default. Revision zero is inert.
    op.execute("""
        INSERT INTO library_display_preference (subject, revision, decided_at, choices)
        SELECT subject, (default_display_seen_at IS NOT NULL)::int,
               COALESCE(default_display_seen_at, updated_at),
               jsonb_build_object(
                'upload', CASE WHEN default_display
                    THEN '["knowbench","knowlab"]'::jsonb
                               ELSE '[]'::jsonb END,
                'collected', '[]'::jsonb)
        FROM user_data_account
    """)
    op.drop_table("user_data_account")


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT EXISTS (SELECT FROM library_display_preference "
            "WHERE operation_id IS NOT NULL)"
        )
        .scalar_one()
    ):
        raise RuntimeError("display decisions must be retained")
    op.execute("""
        CREATE TABLE user_data_account (
            subject varchar(255) PRIMARY KEY,
            default_display boolean NOT NULL DEFAULT true,
            default_display_seen_at timestamptz,
            updated_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO user_data_account
        SELECT subject, jsonb_array_length(choices->'upload') > 0,
               CASE WHEN revision > 0 THEN decided_at END, decided_at
        FROM library_display_preference
    """)
    op.drop_table("library_display_preference")
