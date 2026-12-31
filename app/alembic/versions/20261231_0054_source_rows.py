"""Keep printed unit evidence and reasons for partial standardization."""

from alembic import op

revision = "20261231_0054"
down_revision = "20261231_0053"


def upgrade() -> None:
    # The governing app may have several purposes for the very same account.
    # Existing references have exactly one contract use. Reject ambiguous data.
    op.execute("ALTER TABLE semantic_reference ADD COLUMN purpose varchar(64)")
    op.execute("""
        UPDATE semantic_reference r SET purpose=(
          SELECT u.purpose FROM semantic_use u
          WHERE (u.release_id,u.edition,u.source,u.revision,u.code,u.application)
              = (r.release_id,r.edition,r.source,r.revision,r.code,r.application)
            AND u.stage='contract'
        )
    """)
    op.execute("ALTER TABLE semantic_reference ALTER COLUMN purpose SET NOT NULL")
    # A historical source never acquires invented evidence from a newer processor.
    op.execute("""
        ALTER TABLE user_data_fact_raw
          ADD COLUMN label_parts jsonb
            CHECK (jsonb_array_length(label_parts) BETWEEN 2 AND 3),
          ADD COLUMN unit_source varchar(24),
          ADD COLUMN mapping_issue varchar(24),
          ADD CONSTRAINT source_unit_proof CHECK (
            (unit_source IS NOT NULL AND unit_source IN (
              'row','statement_page','above_title',
              'declared_elsewhere','missing','conflict'))
            OR (unit_source IS NULL AND mapping_issue IS NULL AND label_parts IS NULL))
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM user_data_fact_raw
            WHERE unit_source IS NOT NULL OR mapping_issue IS NOT NULL
              OR label_parts IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard source or mapping evidence';
          END IF;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (
            SELECT FROM semantic_reference r WHERE
              (SELECT array_agg(u.purpose) FROM semantic_use u
                WHERE (u.release_id,u.edition,u.source,u.revision,u.code,u.application)
                    = (r.release_id,r.edition,r.source,r.revision,r.code,r.application)
                  AND u.stage='contract') IS DISTINCT FROM ARRAY[r.purpose]
          ) THEN
            RAISE EXCEPTION 'cannot discard reference purpose';
          END IF;
        END $$
    """)
    op.execute("ALTER TABLE semantic_reference DROP COLUMN purpose")
    op.execute("""
        ALTER TABLE user_data_fact_raw DROP COLUMN mapping_issue,
        DROP COLUMN unit_source, DROP COLUMN label_parts
    """)
