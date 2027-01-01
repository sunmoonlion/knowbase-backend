"""Record author-only assignments separately from immutable method receipts."""

from sqlalchemy import text

from alembic import op

revision = "20270101_0074"
down_revision = "20270101_0073"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE personal_method_classification (
            operation uuid PRIMARY KEY,
            holding_id uuid NOT NULL REFERENCES personal_method(id),
            origin_id uuid NOT NULL REFERENCES personal_method_origin(id),
            request_digest varchar(71) NOT NULL,
            revision int NOT NULL,
            classification_revision int NOT NULL REFERENCES classification_release(revision),
            affiliations jsonb NOT NULL,
            paths jsonb NOT NULL,
            created_at timestamptz NOT NULL,
            CONSTRAINT uq_method_classification UNIQUE (holding_id, revision),
            CONSTRAINT ck_method_classification CHECK (
                revision > 0 AND request_digest ~ '^sha256:[0-9a-f]{64}$'
                AND jsonb_typeof(affiliations) = 'object'
                AND jsonb_typeof(paths) = 'array')
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE personal_method_classification IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(text("SELECT 1 FROM personal_method_classification LIMIT 1")):
        raise RuntimeError("Method classification receipts exist")
    op.drop_table("personal_method_classification")
