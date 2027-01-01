"""Keep private content out of the approval record and record each authorized part."""

import sqlalchemy as sa

from alembic import op

revision = "20270101_0076"
down_revision = "20270101_0075"


def _policy(*, enabled: bool) -> None:
    state = ",'evidence_review'" if enabled else ""
    duty = (
        "WHEN source_state='evidence_review' THEN duty='knowbase.evidence_review'"
        if enabled
        else ""
    )
    links = "UNION ALL SELECT id,parent_id FROM private_evidence" if enabled else ""
    op.execute(f"""
        ALTER TABLE data_case
          DROP CONSTRAINT data_case_source_state_check,
          DROP CONSTRAINT data_case_duty_check,
          ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN (
            'failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
            'artifact_unreadable','legacy_binding_missing','reconciliation_required',
            'origin_review','reading_quality','member_review','access_review'{state})),
          ADD CONSTRAINT data_case_duty_check CHECK (
            CASE WHEN source_state='access_review' THEN duty='knowbase.audit'
              {duty}
              ELSE duty='knowbase.intake' END)
    """)
    op.execute(f"""
        CREATE OR REPLACE VIEW data_case_exclusion AS
          WITH links AS (
            SELECT c.id, r.parent_id FROM data_case c JOIN access_referral r
              ON c.source_state='access_review' AND c.source_id=r.id
            {links}
          ), involved AS (
            SELECT id,assignee AS actor FROM data_case WHERE assignee IS NOT NULL
            UNION ALL
            SELECT case_id,actor FROM data_case_event WHERE actor IS NOT NULL
            UNION ALL
            SELECT case_id,next_actor FROM data_case_event WHERE next_actor IS NOT NULL
          )
          SELECT l.id AS case_id, p.actor FROM links l
            JOIN involved p ON p.id=l.parent_id
          UNION ALL
          SELECT l.id, e.actor FROM links l JOIN data_case_event e
            ON e.case_id=l.id AND e.kind='received'
          UNION ALL
          SELECT l.parent_id, e.next_actor FROM links l JOIN data_case_event e
            ON e.case_id=l.id AND e.next_actor IS NOT NULL
    """)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE private_evidence(
          id uuid PRIMARY KEY REFERENCES data_case(id),
          parent_id uuid NOT NULL REFERENCES data_case(id) CHECK (id<>parent_id),
          parent_revision bigint NOT NULL CHECK(parent_revision>0),
          applicant uuid NOT NULL REFERENCES auth_user(id),
          applicant_epoch bigint NOT NULL,
          version_id uuid NOT NULL REFERENCES user_data_version(id),
          application jsonb NOT NULL CHECK(jsonb_typeof(application)='object'),
          submitted timestamptz NOT NULL DEFAULT clock_timestamp(),
          decision jsonb CHECK(jsonb_typeof(decision)='object'),
          decided_at timestamptz,
          expires_at timestamptz,
          ended_at timestamptz,
          end_operation uuid UNIQUE,
          end_actor uuid REFERENCES auth_user(id),
          end_reason text
            CHECK(end_reason IN ('revoked','completed','withdrawn','risk')),
          CHECK ((decision IS NULL)=(decided_at IS NULL)),
          CHECK (coalesce(decision->>'outcome'='approve',false)
             =(expires_at IS NOT NULL)),
          CHECK (expires_at>decided_at AND expires_at<=decided_at+interval '1 hour'),
          CHECK ((ended_at IS NULL)=(end_reason IS NULL)),
          CHECK ((end_actor IS NULL)=(end_operation IS NULL)),
          CHECK ((end_operation IS NOT NULL)=coalesce(end_reason<>'revoked',false))
        )
    """)
    op.execute(
        "CREATE INDEX evidence_origin ON private_evidence"
        "(parent_id,parent_revision,submitted DESC,id DESC)"
    )
    op.execute(
        "CREATE INDEX evidence_applicant ON private_evidence(applicant) "
        "WHERE ended_at IS NULL"
    )
    op.execute("""
        CREATE TABLE evidence_access(
          operation uuid PRIMARY KEY,
          request_id uuid NOT NULL REFERENCES private_evidence(id),
          approval uuid NOT NULL REFERENCES data_case_event(operation),
          actor uuid NOT NULL REFERENCES auth_user(id),
          action text NOT NULL CHECK(action IN ('view','export')),
          field text NOT NULL
            CHECK(field IN ('original','source','text','pages','table')),
          part integer NOT NULL CHECK(part>=0 AND (action='view' OR part=0)),
          size integer NOT NULL CHECK(size>=0),
          more boolean NOT NULL,
          at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute(
        "CREATE INDEX evidence_history ON evidence_access"
        "(request_id,at DESC,operation DESC)"
    )
    _policy(enabled=True)
    op.execute("""
        CREATE FUNCTION end_case_evidence() RETURNS trigger
          LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          UPDATE private_evidence SET ended_at=clock_timestamp(),end_reason='revoked'
          WHERE parent_id=NEW.id AND ended_at IS NULL
            AND (decision IS NULL OR expires_at>clock_timestamp());
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER evidence_assignment_changed AFTER UPDATE ON data_case
        FOR EACH ROW WHEN (OLD.duty='knowbase.intake' AND
          (OLD.revision IS DISTINCT FROM NEW.revision
           OR OLD.closed_at IS DISTINCT FROM NEW.closed_at
           OR OLD.assignee IS DISTINCT FROM NEW.assignee
           OR OLD.assigned_epoch IS DISTINCT FROM NEW.assigned_epoch))
        EXECUTE FUNCTION end_case_evidence()
    """)
    op.execute("""
        CREATE FUNCTION release_evidence_review() RETURNS trigger
          LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          WITH done AS (
            UPDATE data_case SET closed_at=NEW.ended_at, revision=revision+1
            WHERE id=NEW.id AND closed_at IS NULL AND source_state='evidence_review'
            RETURNING id, revision, duty, assignee
          )
          INSERT INTO data_case_event(case_id,revision,kind,duty,previous_actor)
          SELECT id,revision,'revoked',duty,assignee FROM done;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER evidence_withdrawn AFTER UPDATE OF ended_at ON private_evidence
        FOR EACH ROW WHEN (OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL
          AND NEW.decision IS NULL)
        EXECUTE FUNCTION release_evidence_review()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM private_evidence) OR
          EXISTS (SELECT FROM data_case WHERE source_state='evidence_review')
    """)
    ):
        raise RuntimeError("cannot discard evidence requests or access records")
    op.execute("DROP TRIGGER evidence_assignment_changed ON data_case")
    op.execute("DROP FUNCTION end_case_evidence()")
    op.execute("DROP TRIGGER evidence_withdrawn ON private_evidence")
    op.execute("DROP FUNCTION release_evidence_review()")
    _policy(enabled=False)
    op.execute("DROP TABLE evidence_access")
    op.execute("DROP TABLE private_evidence")
