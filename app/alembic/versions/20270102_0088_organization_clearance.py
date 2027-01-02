"""Clear adopted content by edition, retaining the decision and erasure receipt."""

from alembic import op

revision = "20270102_0088"
down_revision = "20270102_0087"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE organization_action
          DROP CONSTRAINT organization_action_check2,
          ADD COLUMN cleared_by uuid REFERENCES disposal_step(operation),
          ADD CONSTRAINT organization_decision_content CHECK (
            num_nonnulls(adopted,cleared_by)=
              CASE WHEN action IN ('adopt','edit') THEN 1 ELSE 0 END)
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE organization_action IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM organization_action WHERE cleared_by IS NOT NULL) THEN
            RAISE EXCEPTION 'Preserve cleared organization decisions';
          END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE organization_action
          DROP CONSTRAINT organization_decision_content,
          DROP COLUMN cleared_by,
          ADD CONSTRAINT organization_action_check2
            CHECK ((action IN ('adopt','edit'))=(adopted IS NOT NULL))
    """)
