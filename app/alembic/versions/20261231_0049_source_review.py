"""Public original conflicts follow the existing intake assignment lifecycle."""

from alembic import op

revision = "20261231_0049"
down_revision = "20261231_0048"


def _states(extra: str) -> None:
    op.execute(f"""
        ALTER TABLE data_case DROP CONSTRAINT data_case_source_state_check,
        ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN
            ('failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
             'artifact_unreadable','legacy_binding_missing'{extra}))
    """)


def upgrade() -> None:
    _states(",'origin_review'")
    op.execute("""
        CREATE TABLE knowledge_review (
            operation uuid PRIMARY KEY REFERENCES data_case_event(operation),
            case_id uuid NOT NULL UNIQUE REFERENCES data_case(id),
            request varchar(64) NOT NULL,
            evidence text NOT NULL,
            outcome text NOT NULL
                CHECK (outcome IN ('return','new','correction','forward')),
            accepted uuid REFERENCES knowledge_arrival(id),
            snapshot jsonb NOT NULL,
            CHECK ((outcome='return') = (accepted IS NULL))
        )
    """)
    op.execute("""
        CREATE FUNCTION queue_origin_review() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          WITH opened AS (
              INSERT INTO data_case(source_id,source_state,received_at)
              VALUES (NEW.id,'origin_review',NEW.created_at)
              RETURNING id,revision,duty
          )
          INSERT INTO data_case_event(case_id,revision,duty,kind)
            SELECT id,revision,duty,'received' FROM opened;
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER origin_review_received AFTER INSERT ON knowledge_arrival
        FOR EACH ROW WHEN (NEW.decision='review' AND NEW.realm='disclosure'
                           AND NEW.owner='public:disclosure')
        EXECUTE FUNCTION queue_origin_review()
    """)
    op.execute("""
        WITH opened AS (
            INSERT INTO data_case(source_id,source_state,received_at)
            SELECT id,'origin_review',created_at FROM knowledge_arrival
            WHERE decision='review' AND realm='disclosure' AND owner='public:disclosure'
            RETURNING id,revision,duty
        )
        INSERT INTO data_case_event(case_id,revision,duty,kind)
            SELECT id,revision,duty,'received' FROM opened
    """)


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("""
        SELECT EXISTS(SELECT FROM data_case WHERE source_state='origin_review'
                      AND (revision>1 OR closed_at IS NOT NULL OR assignee IS NOT NULL))
    """).scalar_one():
        raise RuntimeError("retain assigned source reviews and receipts")
    op.execute("DROP TRIGGER origin_review_received ON knowledge_arrival")
    op.execute("DROP FUNCTION queue_origin_review()")
    op.drop_table("knowledge_review")
    op.execute("""
        DELETE FROM data_case_event e USING data_case c WHERE e.case_id=c.id
            AND c.source_state='origin_review' AND e.kind='received'
    """)
    op.execute("DELETE FROM data_case WHERE source_state='origin_review'")
    _states("")
