"""Restrict automatic acquisition to the owner's selected upload, under the live setting."""

from alembic import op

revision = "20270101_0064"
down_revision = "20270101_0063"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION organization_match() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM 1 FROM organization_setting s
            JOIN user_data_version v ON v.id=NEW.version_id
            JOIN user_data_holding h ON h.id=NEW.holding_id AND h.subject=s.owner
            JOIN user_data_item i ON i.id=v.item_id AND h.item_id=i.id
           WHERE s.owner=NEW.owner AND s.revision=NEW.setting AND s.ended_at IS NULL
             AND i.owner_subject=s.owner AND h.basis='upload'
             AND ((s.scope->>'material') IS NULL OR
                  s.scope->>'material'=v.item_id::text)
           FOR SHARE OF s;
          IF NOT FOUND THEN RETURN NULL; END IF;
          RETURN NEW;
        END $$;
    """)
    op.execute("""
        CREATE TRIGGER organization_match BEFORE INSERT ON organization_work
        FOR EACH ROW WHEN (NEW.setting IS NOT NULL)
        EXECUTE FUNCTION organization_match()
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE organization_setting IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM organization_setting WHERE ended_at IS NULL
                    AND scope->>'material' IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot expand an active organization scope';
          END IF;
        END $$;
    """)
    op.execute("DROP TRIGGER organization_match ON organization_work")
    op.execute("DROP FUNCTION organization_match()")
