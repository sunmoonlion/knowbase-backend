"""Pin each access review to the source case, its revision and one version."""

import sqlalchemy as sa

from alembic import op

revision = "20270101_0075"
down_revision = "20270101_0074"


def _states(extra: str, duties: str) -> None:
    op.execute(f"""
        ALTER TABLE data_case
          DROP CONSTRAINT data_case_source_state_check,
          DROP CONSTRAINT data_case_duty_check,
          ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN (
            'failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
            'artifact_unreadable','legacy_binding_missing','reconciliation_required',
            'origin_review','reading_quality','member_review'{extra})),
          ADD CONSTRAINT data_case_duty_check CHECK ({duties})
    """)


def upgrade() -> None:
    _states(
        ",'access_review'",
        """
        CASE WHEN source_state='access_review' THEN duty='knowbase.audit'
             ELSE duty='knowbase.intake' END
    """,
    )
    op.execute("""
        CREATE TABLE access_referral (
            id uuid PRIMARY KEY,
            parent_id uuid NOT NULL REFERENCES data_case(id),
            parent_revision bigint NOT NULL CHECK(parent_revision > 0),
            version_id uuid NOT NULL REFERENCES user_data_version(id),
            UNIQUE(parent_id,parent_revision)
        )
    """)
    op.execute("""
        CREATE VIEW data_case_exclusion AS
          WITH links AS (
            SELECT c.id, r.parent_id FROM data_case c JOIN access_referral r
              ON c.source_state='access_review' AND c.source_id=r.id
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


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM access_referral)
            OR EXISTS(SELECT FROM data_case WHERE source_state='access_review')
    """)
    ):
        raise RuntimeError("cannot discard access review evidence")
    op.execute("DROP VIEW data_case_exclusion")
    op.execute("DROP TABLE access_referral")
    _states("", "duty='knowbase.intake'")
