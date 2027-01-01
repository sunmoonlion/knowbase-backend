"""Keep duties separate across renewed applications on the same record."""

import sqlalchemy as sa

from alembic import op

revision = "20270102_0082"
down_revision = "20270102_0081"


def policy(*, renew: bool) -> None:
    exclusion = (
        """c.source_state IN ('restriction_review','special_review','erasure')
            AND c.duty<>a.duty AND a.kind IN
             ('request_special','approve','execute','resume','return_special')"""
        if renew
        else """c.source_state IN ('special_review','erasure')
            AND a.kind IN ('request_special','approve')"""
    )
    op.execute(f"""
       CREATE OR REPLACE VIEW data_case_exclusion AS
        SELECT case_id,actor FROM intake_case_exclusion
        UNION ALL
        SELECT r.id,e.actor FROM disposal_review r
         JOIN data_case_event e ON e.case_id=r.id AND e.kind='received'
         WHERE e.actor IS NOT NULL
        UNION ALL
        SELECT r.id,e.actor FROM disposal_review r JOIN data_case c ON c.id=r.id
         JOIN disposal_action a ON a.record=r.record
         JOIN data_case_event e ON e.operation=a.operation
         WHERE {exclusion} AND e.case_id<>r.id
           AND e.kind='resolved' AND e.actor IS NOT NULL
    """)


def upgrade() -> None:
    policy(renew=True)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
       SELECT EXISTS(SELECT FROM disposal_action WHERE kind IN ('expired','resume'))
    """)
    ):
        raise RuntimeError("renewed decisions require record-wide recusal")
    policy(renew=False)
