"""Restrict a purpose or reading and retire the affected grant entries."""

import sqlalchemy as sa

from alembic import op

revision = "20270102_0078"
down_revision = "20270102_0077"

_QUEUE = {
    "restriction_review": "restrict",
    "restore_review": "restore_data",
    "special_review": "special_review",
    "erasure": "erase",
    "retention_review": "erase",
}


def _policy(enable: bool) -> None:
    extra = "".join(f",'{state}'" for state in _QUEUE) if enable else ""
    duties = (
        " ".join(
            f"WHEN source_state='{state}' THEN duty='knowbase.{role}'"
            for state, role in _QUEUE.items()
        )
        if enable
        else ""
    )
    op.execute(f"""
        ALTER TABLE data_case
          DROP CONSTRAINT data_case_source_state_check,
          DROP CONSTRAINT data_case_duty_check,
          ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN (
            'failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
            'artifact_unreadable','legacy_binding_missing','reconciliation_required',
            'origin_review','reading_quality','member_review','access_review',
            'evidence_review'{extra})),
          ADD CONSTRAINT data_case_duty_check CHECK (
            CASE WHEN source_state='access_review' THEN duty='knowbase.audit'
              WHEN source_state='evidence_review' THEN duty='knowbase.evidence_review'
              {duties}
              ELSE duty='knowbase.intake' END)
    """)


def _publication(source: str) -> None:
    # Rebind the dependent view by name. Renaming a view preserves its OID.
    op.execute(f"""
        CREATE OR REPLACE VIEW published_text AS
        SELECT j.id AS job,i.version,i.reading,j.profile_key AS purpose,
               j.indexed_dataset AS dataset,j.indexed_document AS document
          FROM {source} i JOIN knowledge_ingestion_job j
            ON j.source_document_version_id=i.reading AND j.source_app='knowbase'
           AND j.source_document_id=i.material AND j.content_hash=i.digest
           AND j.status='succeeded' AND j.indexed_document IS NOT NULL
           AND j.reading_basis=to_jsonb(i)
         WHERE (j.profile_key='web' AND j.indexed_document=i.reading::text)
            OR j.profile_key='evidence'
    """)


def upgrade() -> None:
    _policy(True)
    op.execute("""
      ALTER TABLE user_data_run_grant_item ADD COLUMN revoked_at timestamptz,
        ADD COLUMN revoke_record uuid REFERENCES disposal_case,
        ADD COLUMN revoked_readings text[] NOT NULL DEFAULT '{}'
          CHECK(revoked_readings <@ ARRAY['text','pages','table']),
        ADD CONSTRAINT grant_restriction_check
          CHECK((revoke_record IS NULL)=(revoked_at IS NULL))
    """)
    op.execute("""
       CREATE TABLE disposal_review(
         id uuid PRIMARY KEY REFERENCES data_case,
         origin uuid REFERENCES data_case CHECK(origin<>id),
         source_revision bigint CHECK(source_revision>0),
         version_id uuid NOT NULL REFERENCES user_data_version,
         record uuid REFERENCES disposal_case,
         reason text NOT NULL CHECK(length(reason) BETWEEN 1 AND 48),
         CHECK ((origin IS NULL)=(source_revision IS NULL)),
         CHECK (origin IS NOT NULL OR record IS NOT NULL)
       )
    """)
    op.execute("""
       CREATE INDEX disposal_review_origin ON disposal_review(origin,source_revision)
    """)
    op.execute("""
       CREATE INDEX disposal_review_record ON disposal_review(record)
    """)
    op.execute("ALTER VIEW data_case_exclusion RENAME TO intake_case_exclusion")
    op.execute("""
       CREATE VIEW data_case_exclusion AS
        SELECT case_id,actor FROM intake_case_exclusion
        UNION ALL
        SELECT r.id,e.actor FROM disposal_review r
         JOIN data_case_event e ON e.case_id=r.id AND e.kind='received'
         WHERE e.actor IS NOT NULL
        UNION ALL
        SELECT r.id,e.actor FROM disposal_review r JOIN data_case c ON c.id=r.id
         JOIN disposal_action a ON a.record=r.record
         JOIN data_case_event e ON e.operation=a.operation
         WHERE c.source_state IN ('special_review','erasure') AND e.case_id<>r.id
           AND e.kind='resolved' AND e.actor IS NOT NULL
           AND a.kind IN ('request_special','approve')
    """)
    op.execute("""
      CREATE TABLE disposal_limit(
        record uuid PRIMARY KEY REFERENCES disposal_case,
        facet text NOT NULL,
        value text NOT NULL,
        CHECK((facet='disable' AND value='all')
          OR (facet='reading' AND value IN ('text','pages','table'))
          OR (facet='purpose' AND value IN
              ('test','delegation','session','incubation','platform','processing')))
      )
    """)
    op.execute("""
      CREATE INDEX disposal_by_edition ON disposal_target(edition,record)
    """)
    op.execute("""
      CREATE VIEW edition_limit AS
        SELECT t.edition,t.record,l.facet,l.value
          FROM disposal_target t JOIN disposal_limit l ON l.record=t.record
          JOIN disposal_case d ON d.id=t.record WHERE d.state='restricted'
    """)
    op.execute("ALTER VIEW indexable_text RENAME TO approved_index_source")
    op.execute("""
      CREATE VIEW indexable_text AS
        SELECT i.* FROM approved_index_source i WHERE NOT EXISTS(
           SELECT FROM edition_limit l WHERE l.edition=i.version
             AND l.facet='reading' AND l.value='text')
    """)
    _publication("indexable_text")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
      SELECT EXISTS(SELECT FROM disposal_review)
        OR EXISTS(SELECT FROM disposal_limit)
        OR EXISTS(SELECT FROM user_data_run_grant_item
            WHERE revoked_at IS NOT NULL OR cardinality(revoked_readings)>0)
    """)
    ):
        raise RuntimeError("cannot discard restrictions or retired grant entries")
    _publication("approved_index_source")
    op.execute("DROP VIEW indexable_text")
    op.execute("ALTER VIEW approved_index_source RENAME TO indexable_text")
    op.execute("DROP VIEW edition_limit")
    op.execute("DROP INDEX disposal_by_edition")
    op.execute("DROP TABLE disposal_limit")
    op.execute("DROP VIEW data_case_exclusion")
    op.execute("ALTER VIEW intake_case_exclusion RENAME TO data_case_exclusion")
    op.execute("DROP TABLE disposal_review")
    op.execute("""
        ALTER TABLE user_data_run_grant_item
          DROP CONSTRAINT grant_restriction_check,
          DROP COLUMN revoked_at, DROP COLUMN revoke_record,
          DROP COLUMN revoked_readings
    """)
    _policy(False)
