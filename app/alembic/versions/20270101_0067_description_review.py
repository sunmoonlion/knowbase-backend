"""Record reviewed description changes against the material's own revision."""

from alembic import op

revision = "20270101_0067"
down_revision = "20270101_0065"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_data_item ADD COLUMN description_revision integer
            NOT NULL DEFAULT 0 CHECK(description_revision>=0)
    """)
    op.execute("""
        UPDATE user_data_item i SET description_revision=d.changes FROM (
            SELECT item_id,count(*) AS changes FROM user_data_material_log
            WHERE what='description' GROUP BY item_id
        ) d WHERE i.id=d.item_id
    """)
    op.execute("""
        ALTER TABLE user_data_material_log ADD COLUMN review jsonb,
            ADD CONSTRAINT description_review_evidence CHECK (
                review IS NULL OR (what='description'
                  AND review->>'operation'=id::text
                  AND review->>'material_id'=item_id::text
                  AND (review->>'revision')::integer>0
                  AND (review->>'version')::integer>0
                  AND review->>'digest' ~ '^[a-f0-9]{64}$'
                ) IS TRUE
            )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_reviewed_description
            ON user_data_material_log(item_id,((review->>'revision')::integer))
            WHERE review IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM user_data_material_log WHERE review IS NOT NULL)
            THEN RAISE EXCEPTION 'keep reviewed description evidence'; END IF;
        END $$
    """)
    op.drop_column("user_data_material_log", "review")
    op.drop_column("user_data_item", "description_revision")
