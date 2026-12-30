"""Keep original display evidence and project each old decision in target order."""

from alembic import op

revision = "20261231_0044"
down_revision = "20261231_0043"


def upgrade() -> None:
    op.execute("ALTER TABLE user_data_display_decision ADD COLUMN outcomes jsonb")
    op.execute("""
        UPDATE user_data_display_decision SET outcomes = (
            SELECT jsonb_agg(CASE WHEN preview->'changes' @> jsonb_build_array(pin)
                                  THEN 'changed' ELSE 'unchanged' END ORDER BY pos)
            FROM jsonb_array_elements(preview->'request'->'targets')
                 WITH ORDINALITY AS selected(pin, pos)
        )
    """)
    op.execute("""
        ALTER TABLE user_data_display_decision
        ALTER COLUMN outcomes SET NOT NULL,
        ADD CONSTRAINT ck_display_outcomes CHECK (
            jsonb_array_length(outcomes)
                = jsonb_array_length(preview->'request'->'targets')
        )
    """)


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT EXISTS(SELECT FROM user_data_display_decision "
            "WHERE preview ? 'checks')"
        )
        .scalar_one()
    ):
        raise RuntimeError("per-version display decisions must be retained")
    op.drop_column("user_data_display_decision", "outcomes")
