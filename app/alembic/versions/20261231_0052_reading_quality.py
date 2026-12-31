"""Open a single intake case for an unsuccessful reading or incomplete balance check."""

from alembic import op

revision = "20261231_0052"
down_revision = "20261231_0051"


def _states(extra: str) -> None:
    op.execute(f"""
        ALTER TABLE data_case DROP CONSTRAINT data_case_source_state_check,
        ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN
            ('failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
             'artifact_unreadable','legacy_binding_missing','origin_review'{extra}))
    """)


def upgrade() -> None:
    _states(",'reading_quality'")
    # Historical review and new receipts never dispatch work.
    op.execute("""
        CREATE FUNCTION needs_reading_review(r user_data_rendition) RETURNS boolean
        LANGUAGE sql IMMUTABLE SET search_path FROM CURRENT AS $$
          SELECT r.processor='knowfeed' AND (
            r.status='failed' OR (r.kind='table' AND r.status='ready' AND
            (r.detail->'quality_passed'='false'::jsonb OR
             (r.detail->'quality' <> '[]'::jsonb AND
              (NOT (r.detail ? 'quality_rule') OR
               r.detail->'quality_passed' IS DISTINCT FROM 'true'::jsonb)))))
        $$
    """)
    op.execute("""
        CREATE FUNCTION receive_reading_review() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          IF needs_reading_review(NEW) THEN
            WITH received AS (
              INSERT INTO data_case(source_id,source_state,received_at)
              VALUES(NEW.id,'reading_quality',NEW.created_at) RETURNING id,revision,duty
            ) INSERT INTO data_case_event(case_id,revision,duty,kind)
              SELECT id,revision,duty,'received' FROM received;
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER on_reading_review AFTER INSERT ON user_data_rendition
        FOR EACH ROW EXECUTE FUNCTION receive_reading_review()
    """)
    op.execute("""
        WITH received AS (
          INSERT INTO data_case(source_id,source_state,received_at)
          SELECT r.id,'reading_quality',r.created_at FROM user_data_rendition r
          WHERE needs_reading_review(r) AND NOT EXISTS(
            SELECT FROM user_data_rendition later WHERE later.version_id=r.version_id
             AND later.kind=r.kind AND later.rendition_no>r.rendition_no
          )
          RETURNING id,revision,duty
        ) INSERT INTO data_case_event(case_id,revision,duty,kind)
          SELECT id,revision,duty,'received' FROM received
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM data_case WHERE source_state='reading_quality') THEN
            RAISE EXCEPTION 'cannot discard reading review evidence';
          END IF;
        END $$
    """)
    op.execute("DROP TRIGGER on_reading_review ON user_data_rendition")
    op.execute("DROP FUNCTION receive_reading_review()")
    op.execute("DROP FUNCTION needs_reading_review(user_data_rendition)")
    _states("")
