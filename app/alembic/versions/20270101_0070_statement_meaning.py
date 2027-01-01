"""Index approved references without rewriting historical receipts or values."""

from alembic import op

revision = "20270101_0070"
down_revision = "20270101_0069"


def upgrade() -> None:
    op.execute("""
        CREATE INDEX standard_work_meaning ON standard_work
            ((receipt->'meaning'->>'version')) WHERE kind='draft'
    """)
    op.create_index("ix_user_data_fact_rule", "user_data_fact", ["rule"])
    # NOT VALID preserves unbound evidence, including its original digest.
    op.execute("""
        ALTER TABLE standard_work ADD CONSTRAINT standard_draft_reference CHECK(
            kind<>'draft' OR (
                jsonb_typeof(receipt->'meaning')='object'
                AND (receipt->'meaning') ?& ARRAY[
                  'version','publication','digest','role','dimensions'])
            IS TRUE) NOT VALID
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM standard_work
                 WHERE kind='draft' AND receipt->'meaning'->>'version' IS NOT NULL)
            THEN RAISE EXCEPTION 'Keep statement meaning evidence'; END IF;
        END $$;
    """)
    op.execute("ALTER TABLE standard_work DROP CONSTRAINT standard_draft_reference")
    op.drop_index("ix_user_data_fact_rule", table_name="user_data_fact")
    op.drop_index("standard_work_meaning", table_name="standard_work")
