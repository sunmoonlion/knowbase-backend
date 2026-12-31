"""Index a particular approved text, keeping uncertain uploads out of retry."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "20261231_0062"
down_revision = "20261231_0061"

FAILURES = (
    "'failed','ragflow_parse_failed','ragflow_config_error',"
    "'external_api_error','artifact_unreadable','legacy_binding_missing'"
)


def _cases(states: str) -> None:
    op.execute("ALTER TABLE data_case DROP CONSTRAINT data_case_source_state_check")
    op.execute(f"""
        ALTER TABLE data_case ADD CONSTRAINT data_case_source_state_check
        CHECK (source_state IN ({states},'origin_review','reading_quality'))
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION data_case_on_failure() RETURNS trigger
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
          IF NEW.status IN ({states}) THEN
            WITH opened AS (
              INSERT INTO data_case(source_id,source_state) VALUES(NEW.id,NEW.status)
              RETURNING id,revision,duty
            ) INSERT INTO data_case_event(case_id,revision,duty,kind)
              SELECT id,revision,duty,'received' FROM opened;
          END IF;
          RETURN NEW;
        END $$
    """)


def upgrade() -> None:
    op.execute(
        "LOCK TABLE knowledge_ingestion_job,user_data_version,knowledge_document,"
        "knowledge_document_version,retrieved_citation,outbox_message"
        " IN SHARE ROW EXCLUSIVE MODE"
    )
    # No provenance can be inferred from the retired four columns. Stop before
    # modifying such a database, including when only one old value is present.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM user_data_version
             WHERE num_nonnulls(ragflow_dataset_id,ragflow_document_id,
                                ragflow_job_id,ragflow_status)>0) THEN
            RAISE EXCEPTION 'verify existing per-version index references first';
          END IF;
          IF EXISTS (SELECT FROM retrieved_citation)
             OR EXISTS (SELECT FROM knowledge_document_version)
             OR EXISTS (SELECT FROM knowledge_document)
             OR EXISTS (SELECT FROM knowledge_ingestion_job
                WHERE status IN ('accepted','running','succeeded')
                  OR source_app='knowbase'
                   OR source_artifact_refs<>'[]'::jsonb
                   OR payload<>'{}'::jsonb OR num_nonnulls(title,canonical_url,
                      source_name,knowledge_document_id,ragflow_document_id)>0)
             OR EXISTS (SELECT FROM outbox_message m
                 WHERE m.topic='knowledge.ingest.v1'
                   AND NOT EXISTS (SELECT FROM inbox_message i
                      WHERE i.message_id=m.id AND i.consumer=m.topic)) THEN
            RAISE EXCEPTION 'check outstanding index jobs before taking ownership';
          END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE knowledge_ingestion_job
          ADD COLUMN reading_basis jsonb,
          ADD COLUMN indexed_dataset text,
          ADD COLUMN indexed_document text,
          ADD CONSTRAINT index_publication_complete CHECK (
            (indexed_document IS NULL AND indexed_dataset IS NULL)
            OR (source_app='knowbase' AND status='succeeded'
              AND indexed_dataset IS NOT NULL AND indexed_document IS NOT NULL
              AND length(trim(indexed_document))>0 AND length(trim(indexed_dataset))>0)
          ),
          ADD CONSTRAINT index_document_owner
            UNIQUE(profile_key,indexed_dataset,indexed_document),
          DROP COLUMN source_artifact_refs, DROP COLUMN payload,
          DROP COLUMN title,DROP COLUMN canonical_url,DROP COLUMN source_name,
          DROP COLUMN knowledge_document_id,DROP COLUMN ragflow_document_id
    """)
    op.drop_table("retrieved_citation")
    op.drop_table("knowledge_document_version")
    op.drop_table("knowledge_document")
    op.execute("""
        ALTER TABLE user_data_version DROP COLUMN ragflow_dataset_id,
            DROP COLUMN ragflow_document_id,DROP COLUMN ragflow_job_id,
            DROP COLUMN ragflow_status
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_index_per_reading
            ON knowledge_ingestion_job(source_document_version_id,profile_key)
            WHERE source_app='knowbase'
    """)
    op.execute("""
        ALTER TABLE data_case_event ADD COLUMN index_receipt jsonb
            CHECK (index_receipt IS NULL OR
                   (kind='resolved' AND actor IS NOT NULL AND operation IS NOT NULL
                    AND length(btrim(reason))>0 AND reason IS NOT NULL
                    AND jsonb_typeof(index_receipt)='object'
                    AND index_receipt ?&
                          ARRAY['job','signature','action','generation']))
    """)
    _cases(FAILURES + ",'reconciliation_required'")
    op.execute("""
        WITH opened AS (
          INSERT INTO data_case(source_id,source_state,received_at)
          SELECT id,status,updated_at FROM knowledge_ingestion_job j
           WHERE status='reconciliation_required'
             AND NOT EXISTS(SELECT FROM data_case WHERE source_id=j.id
                 AND closed_at IS NULL)
          RETURNING id,revision,duty
        ) INSERT INTO data_case_event(case_id,revision,duty,kind)
           SELECT id,revision,duty,'received' FROM opened
    """)
    op.execute("""
        CREATE VIEW indexable_text AS
        SELECT v.item_id AS material,v.id AS version,v.version_no,v.sha256 AS original,
               r.id AS reading,r.rendition_no AS edition,r.sha256 AS digest,
               a.operation,a.rule,a.grant_id,a.basis,a.arrival
          FROM approved_reading p
          JOIN user_data_rendition r ON r.id=p.rendition_id
           AND r.version_id=p.version_id
          JOIN reading_attempt a ON a.rendition_id=r.id AND a.operation=p.operation
           AND a.version_id=p.version_id AND a.kind=p.kind
           AND a.rule=r.processor_version
          JOIN user_data_version v ON v.id=p.version_id
          JOIN user_data_item i ON i.id=v.item_id
          JOIN user_data_run_grant g ON g.id=a.grant_id
           AND g.beneficiary=i.owner_subject
          JOIN user_data_run_grant_item x ON x.grant_id=g.id AND x.item_id=i.id
           AND x.version_no=v.version_no
         WHERE p.current AND p.kind='text' AND r.status='ready' AND r.sha256 IS NOT NULL
           AND a.withdrawn_at IS NULL AND g.process='processing'
           AND (g.revoked_at IS NULL OR g.revoke_reason='released')
           AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
           AND ((i.content_origin='disclosure' AND a.basis IS NULL) OR EXISTS (
             SELECT FROM user_data_use u WHERE u.id=a.basis AND u.item_id=i.id
               AND u.version_no=v.version_no AND u.subject=i.owner_subject
               AND u.use=x.basis_ref AND u.withdrawn_at IS NULL))
           AND ((i.content_origin='upload' AND a.arrival IS NULL
                 AND x.basis_ref='processing:'||v.id::text)
             OR (i.content_origin IN ('collected','disclosure') AND EXISTS (
               SELECT FROM knowledge_arrival h WHERE h.id=a.arrival
                 AND h.version_id=v.id
                 AND h.owner=i.owner_subject AND h.sha256=v.sha256
                 AND h.decision<>'review')))
           AND NOT EXISTS (SELECT FROM reading_return WHERE source=a.operation)
    """)
    op.execute("""
        CREATE VIEW published_text AS
        SELECT j.id AS job,i.version,i.reading,j.profile_key AS purpose,
               j.indexed_dataset AS dataset,j.indexed_document AS document
          FROM indexable_text i JOIN knowledge_ingestion_job j
            ON j.source_document_version_id=i.reading AND j.source_app='knowbase'
           AND j.source_document_id=i.material AND j.content_hash=i.digest
           AND j.status='succeeded' AND j.indexed_document IS NOT NULL
           AND j.reading_basis=to_jsonb(i)
         WHERE (j.profile_key='web' AND j.indexed_document=i.reading::text)
            OR j.profile_key='evidence'
    """)
    op.execute("""
        CREATE TABLE evidence_lookup(
            call_id uuid PRIMARY KEY,
            started_at timestamptz NOT NULL,
            requested integer NOT NULL CHECK (requested>0),
            scope jsonb NOT NULL CHECK(jsonb_typeof(scope)='array'
                AND jsonb_array_length(scope) BETWEEN 1 AND requested),
            state text NOT NULL DEFAULT 'requested' CHECK (state IN (
                'requested','complete','partial','unconfirmed','unavailable','denied')),
            finished_at timestamptz,
            CHECK ((finished_at IS NULL)=(state='requested'))
        )
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE knowledge_ingestion_job,data_case_event,evidence_lookup "
        "IN SHARE ROW EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM knowledge_ingestion_job
                      WHERE source_app='knowbase' OR status='succeeded'
                         OR reading_basis IS NOT NULL OR indexed_document IS NOT NULL)
            OR EXISTS (SELECT FROM data_case
                        WHERE source_state='reconciliation_required')
            OR EXISTS (SELECT FROM evidence_lookup)
            OR EXISTS (SELECT FROM data_case_event WHERE index_receipt IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard reading index evidence';
          END IF;
        END $$
    """)
    op.execute("DROP TABLE evidence_lookup")
    op.execute("DROP VIEW published_text")
    op.execute("DROP VIEW indexable_text")
    _cases(FAILURES)
    op.execute("ALTER TABLE data_case_event DROP COLUMN index_receipt")
    op.execute("DROP INDEX one_index_per_reading")
    op.execute("""
        ALTER TABLE knowledge_ingestion_job
          DROP COLUMN indexed_document, DROP COLUMN indexed_dataset,
          DROP COLUMN reading_basis, ADD COLUMN source_artifact_refs jsonb
          NOT NULL DEFAULT '[]'::jsonb, ADD COLUMN payload jsonb
          NOT NULL DEFAULT '{}'::jsonb, ADD COLUMN title text,
          ADD COLUMN canonical_url text,ADD COLUMN source_name varchar(255),
          ADD COLUMN knowledge_document_id varchar(255),
          ADD COLUMN ragflow_document_id varchar(255)
    """)
    op.execute("""
        ALTER TABLE knowledge_ingestion_job ALTER payload DROP DEFAULT,
          ALTER source_artifact_refs DROP DEFAULT
    """)
    # No successful jobs can reach this point. The frozen schema builders
    # therefore have no document bindings or citations to backfill.
    run_path(str(Path(__file__).with_name("20260715_0003_retrieval_domain.py")))[
        "upgrade"
    ]()
    for table in ("knowledge_document", "knowledge_document_version"):
        op.execute(f"ALTER TABLE {table} ALTER id SET DEFAULT gen_random_uuid()")
    run_path(str(Path(__file__).with_name("20261128_0027_retrieved_citations.py")))[
        "upgrade"
    ]()
    op.execute("""
        ALTER TABLE user_data_version ADD COLUMN ragflow_dataset_id varchar(64),
          ADD COLUMN ragflow_document_id varchar(64),
          ADD COLUMN ragflow_job_id varchar(64),
          ADD COLUMN ragflow_status varchar(32)
    """)
