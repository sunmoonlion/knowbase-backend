"""An owner proposes a disclosure. Only an independent review creates a public basis."""

from alembic import op

revision = "20270102_0086"
down_revision = "20270102_0085"


def _queue(enable: bool) -> None:
    state = ",'contribution_review'" if enable else ""
    duty = (
        "WHEN source_state='contribution_review' THEN duty='knowbase.contribution'"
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
            'evidence_review','restriction_review','restore_review','special_review',
            'erasure','retention_review'{state})),
          ADD CONSTRAINT data_case_duty_check CHECK (CASE
            WHEN source_state='access_review' THEN duty='knowbase.audit'
            WHEN source_state='evidence_review' THEN duty='knowbase.evidence_review'
            WHEN source_state='restriction_review' THEN duty='knowbase.restrict'
            WHEN source_state='restore_review' THEN duty='knowbase.restore_data'
            WHEN source_state='special_review' THEN duty='knowbase.special_review'
            WHEN source_state='erasure' THEN duty='knowbase.erase'
            WHEN source_state='retention_review' THEN duty='knowbase.erase'
            {duty} ELSE duty='knowbase.intake' END)
    """)


def upgrade() -> None:
    _queue(True)
    op.execute("""
      CREATE TABLE contribution_copy(
        id uuid PRIMARY KEY, application uuid NOT NULL, author text NOT NULL,
        edition uuid NOT NULL REFERENCES user_data_version(id),
        holding uuid NOT NULL REFERENCES user_data_holding(id),
        permission text NOT NULL CHECK(permission IN ('creator','license','unknown')),
        evidence text NOT NULL, source_pin text NOT NULL,
        disclosure jsonb NOT NULL CHECK(jsonb_typeof(disclosure)='object'),
        digest text NOT NULL CHECK(digest ~ '^[a-f0-9]{64}$'),
        UNIQUE(application,id)
      )
    """)
    op.execute("CREATE INDEX contribution_edition ON contribution_copy(edition)")
    op.execute(
        "CREATE INDEX contribution_author ON contribution_copy(author,application)"
    )
    op.execute("""
      CREATE TABLE contribution_step(
        operation uuid PRIMARY KEY, application uuid NOT NULL,
        revision integer NOT NULL CHECK(revision>0),
        copy_id uuid NOT NULL, signature text NOT NULL,
        action text NOT NULL CHECK(action IN
          ('save','submit','return','reject','approve','withdraw','cancel')),
        case_id uuid REFERENCES data_case(id), feedback jsonb,
        at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE(application,revision),
        FOREIGN KEY(application,copy_id) REFERENCES contribution_copy(application,id),
        CHECK ((action IN ('return','approve','reject'))=(feedback IS NOT NULL)),
        CHECK (action NOT IN ('submit','return','approve','reject')
            OR case_id IS NOT NULL)
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX contribution_case_decision ON contribution_step(case_id)
        WHERE action IN ('return','approve','reject','withdraw')
    """)
    op.execute("""
      CREATE VIEW current_contribution AS
      SELECT x.*,p.author,p.edition,p.holding,p.permission,p.evidence,p.source_pin,
        p.disclosure,p.digest
        FROM (SELECT DISTINCT ON (application) * FROM contribution_step
          ORDER BY application,revision DESC) x
        JOIN contribution_copy p ON p.id=x.copy_id
    """)
    op.execute("""
      CREATE TABLE contribution_event(
        operation uuid PRIMARY KEY REFERENCES contribution_step(operation),
        basis uuid NOT NULL, sequence integer NOT NULL CHECK(sequence IN (1,2)),
        UNIQUE(basis,sequence)
      )
    """)
    op.execute("ALTER VIEW data_case_exclusion RENAME TO governance_case_exclusion")
    op.execute("""
      CREATE VIEW data_case_exclusion AS
      SELECT case_id, actor FROM governance_case_exclusion
      UNION ALL
      SELECT s.case_id, u.id FROM contribution_step s
        JOIN contribution_copy p ON p.id=s.copy_id
        JOIN auth_user u ON u.subject=p.author AND u.surface='admin'
        WHERE s.action='submit'
    """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS(SELECT FROM contribution_copy)
          OR EXISTS(SELECT FROM data_case WHERE source_state='contribution_review') THEN
          RAISE EXCEPTION 'cannot erase a contribution or its review';
        END IF;
      END $$
    """)
    op.execute("DROP VIEW data_case_exclusion")
    op.execute("ALTER VIEW governance_case_exclusion RENAME TO data_case_exclusion")
    op.execute("DROP VIEW current_contribution")
    op.execute("DROP TABLE contribution_event,contribution_step,contribution_copy")
    _queue(False)
