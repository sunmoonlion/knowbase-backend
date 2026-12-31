"""Personal organization starts with an explicit setting or a manual release."""

from alembic import op

revision = "20270101_0063"
down_revision = "20261231_0062"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE organization_setting (
            owner text NOT NULL, revision integer NOT NULL CHECK (revision > 0),
            active_from timestamptz NOT NULL DEFAULT clock_timestamp(),
            ended_at timestamptz, scope jsonb, price jsonb, ceiling numeric(18,6),
            PRIMARY KEY (owner, revision),
            CHECK ((scope IS NULL AND price IS NULL AND ceiling IS NULL) OR
                   (scope IS NOT NULL AND price IS NOT NULL
                      AND ceiling IS NOT NULL AND ceiling>0))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX organization_current ON organization_setting(owner)
        WHERE ended_at IS NULL
    """)
    op.execute("""
        CREATE TABLE organization_work (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), owner text NOT NULL,
            version_id uuid NOT NULL REFERENCES user_data_version(id),
            holding_id uuid NOT NULL REFERENCES user_data_holding(id),
            setting integer, FOREIGN KEY (owner,setting)
               REFERENCES organization_setting(owner,revision),
            UNIQUE(owner,version_id,setting),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            state text NOT NULL DEFAULT 'waiting' CHECK (state IN
              ('waiting','queued','sent','pending','unconfirmed','paused',
                 'failed','ready','stopped')),
            reason text, next_check timestamptz DEFAULT clock_timestamp(),
            revoked_at timestamptz, sent_at timestamptz, request jsonb, price jsonb,
            held numeric(18,6) NOT NULL DEFAULT 0 CHECK(held>=0),
            task_id uuid UNIQUE, read_id uuid UNIQUE, result jsonb, candidates jsonb,
            CHECK(candidates IS NULL OR (state='ready' AND read_id IS NOT NULL)),
            CHECK (setting IS NOT NULL OR request IS NOT NULL),
            CHECK (sent_at IS NULL OR (price IS NOT NULL AND request IS NOT NULL)),
            CHECK (result IS NULL OR task_id IS NOT NULL)
        )
    """)
    op.execute(
        "CREATE INDEX organization_due "
        "ON organization_work(next_check,id) WHERE next_check IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX organization_mine "
        "ON organization_work(owner,created_at DESC,id DESC)"
    )
    op.execute("""
        CREATE TABLE organization_action (
            operation uuid PRIMARY KEY, owner text NOT NULL, signature text NOT NULL,
            action text NOT NULL CHECK(action IN ('enable','disable','manual',
               'withdraw','adopt','edit','discard')),
            work uuid REFERENCES organization_work(id),
               position integer CHECK(position>=0),
            revision integer NOT NULL CHECK(revision>=0),
            adopted jsonb, at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(work,position),
            CHECK ((action IN ('enable','disable'))=(work IS NULL)),
            CHECK ((action IN ('adopt','edit','discard'))=(position IS NOT NULL)),
            CHECK ((action IN ('adopt','edit'))=(adopted IS NOT NULL))
        )
    """)
    # Observe the acquisition in its own transaction, never a later text or index event.
    op.execute("""
        CREATE FUNCTION organization_acquired() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO organization_work(owner,version_id,holding_id,setting)
            SELECT h.subject,v.id,h.id,s.revision
              FROM user_data_item i
              JOIN user_data_version v ON v.item_id=i.id
              JOIN user_data_holding h ON h.item_id=i.id
               AND (h.version_no IS NULL OR h.version_no=v.version_no)
              JOIN organization_setting s ON s.owner=h.subject
               AND s.ended_at IS NULL AND s.scope->>'source'=i.content_origin
             WHERE i.id=NEW.item_id AND i.current_version=v.version_no
               AND ((TG_TABLE_NAME='user_data_version' AND v.id=NEW.id)
                 OR (TG_TABLE_NAME='user_data_holding' AND h.id=NEW.id))
               AND h.ended_at IS NULL AND i.disabled_at IS NULL AND i.deleted_at IS NULL
               AND greatest(v.created_at,h.created_at)>=s.active_from
               AND NOT EXISTS (
                 SELECT FROM user_data_holding prev WHERE prev.item_id=i.id
                  AND prev.subject=h.subject AND prev.id<>h.id
                  AND (prev.version_no IS NULL OR prev.version_no=v.version_no)
                  AND greatest(v.created_at,prev.created_at)<s.active_from)
            ON CONFLICT(owner,version_id,setting) DO NOTHING;
          RETURN NEW;
        END $$;
    """)
    for table in ("user_data_holding", "user_data_version"):
        op.execute(f"""
            CREATE TRIGGER organization_acquired AFTER INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION organization_acquired()
        """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE organization_setting,organization_work,organization_action "
        "IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT FROM organization_setting)
             OR EXISTS(SELECT FROM organization_work)
             OR EXISTS(SELECT FROM organization_action) THEN
            RAISE EXCEPTION 'cannot discard organization approvals, usage or decisions';
          END IF;
        END $$;
    """)
    for table in ("user_data_holding", "user_data_version"):
        op.execute(f"DROP TRIGGER organization_acquired ON {table}")
    op.execute("DROP FUNCTION organization_acquired()")
    for table in ("organization_action", "organization_work", "organization_setting"):
        op.drop_table(table)
