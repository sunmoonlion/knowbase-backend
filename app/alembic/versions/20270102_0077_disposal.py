"""Replace unscoped deletion events with versioned case and decision evidence."""

import sqlalchemy as sa

from alembic import op

revision = "20270102_0077"
down_revision = "20270101_0076"


def upgrade() -> None:
    op.execute("""
      CREATE TABLE disposal_case(
        id uuid PRIMARY KEY,
        subject varchar(255) NOT NULL,
        item_id uuid REFERENCES user_data_item,
        kind text NOT NULL CHECK(kind IN ('prior','recycle','restriction','special')),
        state text NOT NULL CHECK(state IN
          ('reconcile','recycled','restored','held','clearing','cleared','retained',
           'stopped','restricted','review','approved','returned')),
        revision bigint NOT NULL CHECK(revision>0),
        started timestamptz NOT NULL,
        due timestamptz,
        policy_days integer CHECK(policy_days>0),
        holdings uuid[] NOT NULL DEFAULT '{}',
        folders uuid[] NOT NULL DEFAULT '{}',
        CHECK(item_id IS NOT NULL OR kind='prior'),
        CHECK((kind='prior')=(state='reconcile') OR kind='prior' AND revision>1),
        CHECK(due IS NULL OR due>=started)
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX current_recycling ON disposal_case(item_id)
        WHERE kind='recycle' AND state IN ('recycled','held','clearing','stopped')
    """)
    op.execute("""
      CREATE INDEX recycling_queue ON disposal_case(subject,started DESC,id DESC)
    """)
    op.execute("""
      CREATE INDEX disposal_due ON disposal_case(due,id)
        WHERE due IS NOT NULL AND state IN ('recycled','held')
    """)
    op.execute("""
      CREATE TABLE disposal_target(
        record uuid REFERENCES disposal_case,
        edition uuid REFERENCES user_data_version,
        version_no integer NOT NULL CHECK(version_no>0),
        object_key text NOT NULL,
        digest text NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
        PRIMARY KEY (record,edition),
        UNIQUE(record,version_no)
      )
    """)
    op.execute("""
      CREATE TABLE disposal_action(
        operation uuid PRIMARY KEY,
        record uuid NOT NULL REFERENCES disposal_case,
        revision bigint NOT NULL CHECK(revision>0),
        actor varchar(255) NOT NULL,
        duty text NOT NULL,
        kind text NOT NULL,
        state text NOT NULL,
        at timestamptz NOT NULL,
        signature text CHECK(signature ~ '^[0-9a-f]{64}$'),
        evidence jsonb NOT NULL DEFAULT '{}',
        UNIQUE(record,revision),
        CHECK(signature IS NOT NULL OR duty='prior')
      )
    """)
    # A historic "done" or a missing original never authorizes recovery or erasure.
    op.execute("""
      INSERT INTO disposal_case (id,subject,item_id,kind,state,revision,started)
        SELECT id,subject,item_id,'prior','reconcile',1,requested_at
          FROM user_data_deletion
    """)
    op.execute("""
      INSERT INTO disposal_action(operation,record,revision,actor,duty,kind,state,at,
                                  evidence)
        SELECT id,id,1,actor,'prior',action,'reconcile',requested_at,
               jsonb_build_object('reason',reason,'state',state,
                                  'pending',pending,'done_at',done_at)
          FROM user_data_deletion
    """)
    op.execute("""
      INSERT INTO disposal_target(record,edition,version_no,object_key,digest)
        SELECT c.id,v.id,v.version_no,v.object_key,v.sha256
          FROM disposal_case c JOIN user_data_version v ON v.item_id=c.item_id
    """)
    op.drop_table("user_data_deletion")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM disposal_case WHERE kind!='prior' OR revision<>1)
          OR EXISTS(SELECT FROM disposal_action WHERE duty!='prior')
    """)
    ):
        raise RuntimeError("disposal decisions must be retained")
    op.execute("""
      CREATE TABLE user_data_deletion(
         id uuid PRIMARY KEY, subject varchar(255) NOT NULL,
         item_id uuid REFERENCES user_data_item, action varchar(16) NOT NULL,
         reason varchar(80) NOT NULL, actor varchar(255) NOT NULL,
         requested_at timestamptz NOT NULL, state varchar(16) NOT NULL,
         pending jsonb DEFAULT '[]'::jsonb NOT NULL, done_at timestamptz,
         CONSTRAINT ck_user_data_deletion_action
           CHECK(action IN ('relation','disable','purge')),
         CONSTRAINT ck_user_data_deletion_state CHECK(state IN ('processing','done'))
      )
    """)
    op.create_index(
        "ix_user_data_deletion_subject",
        "user_data_deletion",
        ["subject", "requested_at"],
    )
    op.execute("""
      INSERT INTO user_data_deletion
        SELECT c.id,c.subject,c.item_id,a.kind,a.evidence->>'reason',a.actor,
               c.started,a.evidence->>'state',a.evidence->'pending',
               (a.evidence->>'done_at')::timestamptz
          FROM disposal_case c JOIN disposal_action a ON a.record=c.id
    """)
    for table in ("disposal_action", "disposal_target", "disposal_case"):
        op.drop_table(table)
