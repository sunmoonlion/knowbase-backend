"""Freeze concrete editions and persist every item of a clearance before I/O."""

import sqlalchemy as sa

from alembic import op

revision = "20270102_0079"
down_revision = "20270102_0078"

# All these writers can race with the review done by a different transaction.
_LINKS = {
    "user_data_holding": "item",
    "user_data_use": "item",
    "user_data_run_grant_item": "item",
    "library_reading_mark": "item",
    "library_favorite": "material",
    "user_data_version": "new_version",
    "user_data_rendition": "edition",
    "knowledge_member": "edition",
    "knowledge_arrival": "edition",
    "reading_attempt": "edition",
    "organization_work": "edition",
    "private_evidence": "edition",
}


def upgrade() -> None:
    op.execute("""
      ALTER TABLE disposal_case ADD COLUMN review_at timestamptz
    """)
    op.execute("""
      CREATE TABLE disposal_step(
         operation uuid PRIMARY KEY DEFAULT gen_random_uuid(),
         record uuid NOT NULL, edition uuid NOT NULL,
         FOREIGN KEY(record,edition) REFERENCES disposal_target(record,edition),
         part text NOT NULL CHECK(part IN ('relations','original','text','pages',
              'facts','derivatives','cache','index','supply')),
         source uuid NOT NULL,
         UNIQUE(record,edition,part,source),
         basis text[] NOT NULL DEFAULT '{}',
         state text NOT NULL CHECK(state IN ('waiting','executing','unknown',
            'released','cleared','retained','failed','stopped')),
         attempt uuid, attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0),
         tag text, due timestamptz, updated timestamptz NOT NULL,
         CHECK ((attempt IS NULL)=(attempts=0)),
         CHECK (part IN ('index','supply') OR source=edition)
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX disposal_reserved ON disposal_step(edition)
        WHERE part='original' AND state NOT IN ('retained','stopped')
    """)
    op.execute("""
      CREATE INDEX disposal_dispatch ON disposal_step(due,record)
        WHERE due IS NOT NULL
    """)
    op.execute("""
      CREATE TABLE disposal_step_event(
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        operation uuid NOT NULL REFERENCES disposal_step,
        attempt uuid, state text NOT NULL, finding text NOT NULL,
        at timestamptz NOT NULL
      )
    """)
    op.execute("""
      CREATE INDEX disposal_history ON disposal_step_event(operation,id DESC)
    """)
    op.execute("""
      CREATE VIEW retiring_edition AS
       SELECT edition,record,state FROM disposal_step
        WHERE part='original' AND state NOT IN ('retained','stopped')
    """)
    op.execute("""
      CREATE FUNCTION disposal_reference() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE material uuid; n integer;
      BEGIN
        CASE TG_ARGV[0]
        WHEN 'item' THEN material:=NEW.item_id; n:=NEW.version_no;
        WHEN 'material' THEN material:=NEW.material_id; n:=NEW.version_no;
        WHEN 'new_version' THEN material:=NEW.item_id;
        WHEN 'edition' THEN
          SELECT v.item_id,v.version_no INTO material,n FROM user_data_version v
           WHERE v.id=NEW.version_id;
        END CASE;
        IF material IS NULL THEN RETURN NEW; END IF;
        PERFORM 1 FROM user_data_item WHERE id=material FOR UPDATE;
        IF EXISTS(SELECT FROM retiring_edition e
          JOIN user_data_version v ON v.id=e.edition
          WHERE v.item_id=material AND
             ((n IS NULL AND e.state<>'cleared') OR v.version_no=n)) THEN
          RAISE EXCEPTION 'version retirement already started'
            USING ERRCODE='23514',CONSTRAINT='disposal_reference';
        END IF;
        RETURN NEW;
      END $$
    """)
    for table, key in _LINKS.items():
        op.execute(f"""
          CREATE TRIGGER disposal_reference BEFORE INSERT ON {table}
          FOR EACH ROW EXECUTE FUNCTION disposal_reference('{key}')
        """)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM disposal_step) OR
               EXISTS(SELECT FROM disposal_case WHERE review_at IS NOT NULL)
    """)
    ):
        raise RuntimeError("cannot discard clearance evidence")
    for table in _LINKS:
        op.execute(f"DROP TRIGGER disposal_reference ON {table}")
    op.execute("DROP FUNCTION disposal_reference()")
    op.execute("DROP VIEW retiring_edition")
    op.drop_table("disposal_step_event")
    op.drop_table("disposal_step")
    op.drop_column("disposal_case", "review_at")
