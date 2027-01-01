"""An owner can lose an edition without losing the other editions or a purchase."""

from alembic import op

revision = "20270102_0081"
down_revision = "20270102_0080"


def upgrade() -> None:
    op.execute("""
      ALTER TABLE user_data_holding
        ADD COLUMN revoked_versions integer[] NOT NULL DEFAULT '{}'
        CHECK(0 < ALL(revoked_versions)
              AND array_position(revoked_versions,NULL) IS NULL)
    """)

    op.execute("""
       CREATE FUNCTION holding_covers(pinned int, revoked int[], wanted int)
         RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
         SELECT (pinned IS NULL OR pinned=wanted) AND NOT (wanted=ANY(revoked))
       $$
    """)
    op.execute("""
       CREATE VIEW released_owner_edition AS
         SELECT t.edition,t.version_no,d.item_id,d.holdings,a.at
           FROM disposal_case d JOIN disposal_target t ON t.record=d.id
           JOIN disposal_action a ON a.record=d.id AND a.kind='execute'
           WHERE d.kind='special'
    """)


def downgrade() -> None:
    op.execute("""
       DO $$ BEGIN
         IF EXISTS(SELECT FROM user_data_holding WHERE cardinality(revoked_versions)>0)
            OR EXISTS(SELECT FROM disposal_case WHERE kind='special') THEN
           RAISE EXCEPTION 'cannot erase evidence of an individual disposal';
         END IF;
       END $$
    """)
    op.execute("DROP VIEW released_owner_edition")
    op.execute("DROP FUNCTION holding_covers(int,int[],int)")
    op.execute("ALTER TABLE user_data_holding DROP COLUMN revoked_versions")
