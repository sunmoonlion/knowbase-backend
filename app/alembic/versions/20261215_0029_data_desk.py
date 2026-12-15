"""Keep each failed job episode and its assignments in the owning database."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0029"
down_revision = "20261215_0028"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE data_case (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            source_id uuid NOT NULL,
            source_state text NOT NULL
              CHECK (source_state IN ('failed','ragflow_parse_failed',
                'ragflow_config_error','external_api_error',
                'artifact_unreadable','legacy_binding_missing')),
            duty text NOT NULL DEFAULT 'knowbase.intake'
              CHECK (duty = 'knowbase.intake'),
            received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            due_at timestamptz,
            revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
            assignee uuid REFERENCES auth_user(id),
            assigned_epoch bigint,
            closed_at timestamptz,
            CHECK ((assignee IS NULL) = (assigned_epoch IS NULL))
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX one_open_data_case "
        "ON data_case(source_id) WHERE closed_at IS NULL"
    )
    op.execute(
        "CREATE INDEX data_queue_owner "
        "ON data_case(assignee, due_at, received_at, id) WHERE closed_at IS NULL"
    )
    op.execute("""
        CREATE TABLE data_case_event (
            case_id uuid NOT NULL REFERENCES data_case(id),
            revision bigint NOT NULL,
            operation uuid UNIQUE NOT NULL DEFAULT gen_random_uuid(),
            kind text NOT NULL
              CHECK (kind IN ('received','claim','assign','revoked','resolved')),
            actor uuid REFERENCES auth_user(id),
            duty text NOT NULL,
            previous_actor uuid REFERENCES auth_user(id),
            next_actor uuid REFERENCES auth_user(id),
            reason text NOT NULL DEFAULT '',
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            notified_at timestamptz,
            PRIMARY KEY(case_id,revision)
        )
    """)
    # Do not depend on search_path supplied by the writer.
    op.execute("""
        CREATE FUNCTION data_case_on_failure() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          IF TG_OP <> 'INSERT' THEN
            IF TG_OP = 'UPDATE' AND OLD.status = NEW.status THEN RETURN NEW; END IF;
            WITH closed AS (
              UPDATE data_case SET closed_at=clock_timestamp(), revision=revision+1
              WHERE source_id=OLD.id AND closed_at IS NULL
              RETURNING id,revision,duty,assignee
            ) INSERT INTO data_case_event(case_id,revision,duty,kind,previous_actor)
              SELECT id,revision,duty,'resolved',assignee FROM closed;
          END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          IF NEW.status IN ('failed','ragflow_parse_failed',
                'ragflow_config_error','external_api_error',
                'artifact_unreadable','legacy_binding_missing') THEN
            WITH opened AS (
              INSERT INTO data_case(source_id,source_state) VALUES(NEW.id,NEW.status)
              RETURNING id,revision,duty
            ) INSERT INTO data_case_event(case_id,revision,duty,kind)
              SELECT id,revision,duty,'received' FROM opened;
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER data_case_transition AFTER INSERT OR UPDATE OF status OR DELETE
        ON knowledge_ingestion_job FOR EACH ROW EXECUTE FUNCTION data_case_on_failure()
    """)
    op.execute("""
        WITH opened AS (
          INSERT INTO data_case(source_id,source_state,received_at)
          SELECT id,status,updated_at
          FROM knowledge_ingestion_job
          WHERE status IN ('failed','ragflow_parse_failed',
                'ragflow_config_error','external_api_error',
                'artifact_unreadable','legacy_binding_missing')
          RETURNING id,revision,duty
        ) INSERT INTO data_case_event(case_id,revision,duty,kind)
          SELECT id,revision,duty,'received' FROM opened
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_ingestion_job IN SHARE ROW EXCLUSIVE MODE")
    op.execute("LOCK TABLE data_case IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM data_case)")):
        raise RuntimeError("Preserve assignment history before downgrade")
    op.execute("DROP TRIGGER data_case_transition ON knowledge_ingestion_job")
    op.execute("DROP FUNCTION data_case_on_failure()")
    op.execute("DROP TABLE data_case_event")
    op.execute("DROP TABLE data_case")
