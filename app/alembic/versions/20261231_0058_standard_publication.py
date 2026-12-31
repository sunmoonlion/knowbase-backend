"""Pin each release and its per-edition work before any dispatch."""

from alembic import op

revision = "20261231_0058"
down_revision = "20261231_0057"


def _kinds(*, release: bool) -> None:
    decisions = "'review','release','control'" if release else "'review'"
    op.execute(f"""
        ALTER TABLE standard_work
          DROP CONSTRAINT standard_work_kind_check,
          DROP CONSTRAINT standard_work_separation,
          ADD CONSTRAINT standard_work_kind_check
            CHECK(kind IN ('draft','trial',{decisions})),
          ADD CONSTRAINT standard_work_separation CHECK(
            (kind IN ({decisions}))=(verification IS NOT NULL)
            AND (verification IS NULL OR (jsonb_typeof(verification)='object'
              AND verification @> '{{"eligible": true}}')))
    """)


def upgrade() -> None:
    _kinds(release=True)
    # A version has one predecessor, one published draft and immutable trial
    # evidence. The rule body lives only in that draft's immutable receipt.
    op.execute("""
        CREATE TABLE standard_revision_log(
          operation uuid PRIMARY KEY REFERENCES standard_work(operation),
          serial bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
          previous varchar(80) NOT NULL UNIQUE CHECK(btrim(previous)<>'')
        )
    """)
    op.execute("""
        CREATE TABLE standard_publication(
          operation uuid PRIMARY KEY REFERENCES standard_revision_log(operation),
          change uuid UNIQUE NOT NULL REFERENCES standard_work(operation),
          review uuid UNIQUE NOT NULL REFERENCES standard_work(operation),
          last_control uuid UNIQUE REFERENCES standard_work(operation),
          reversed_by uuid UNIQUE REFERENCES standard_revision_log(operation),
          paused boolean NOT NULL DEFAULT false
        )
    """)
    # Keep proof of work through source erasure. Store only identifiers and
    # digests here. The operator must still have access to read the original.
    op.execute("""
        CREATE TABLE standard_recalculation(
          id uuid PRIMARY KEY,
          publication uuid NOT NULL REFERENCES standard_publication(operation),
          version_id uuid NOT NULL,
          reading varchar(16) NOT NULL CHECK(reading='table'),
          prior uuid NOT NULL,
          original_digest char(64) NOT NULL,
          table_digest char(64) NOT NULL,
          rows_digest char(64) NOT NULL,
          description_digest char(64) NOT NULL,
          state text NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','sent','applied','failed','superseded')),
          message uuid UNIQUE,
          retry uuid UNIQUE REFERENCES standard_work(operation),
          result uuid,
          reason text,
          completed_at timestamptz,
          UNIQUE(publication,version_id,reading),
          CHECK((state='applied')=(result IS NOT NULL)),
          CHECK(state='superseded' OR (state='pending')=(message IS NULL)),
          CHECK((state IN ('failed','superseded'))=(reason IS NOT NULL)),
          CHECK((state IN ('applied','failed','superseded'))=(completed_at IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE standard_restoration(
          operation uuid NOT NULL REFERENCES standard_revision_log(operation),
          version_id uuid NOT NULL,
          prior uuid NOT NULL,
          replacement uuid,
          outcome text NOT NULL CHECK(outcome IN ('restore','waiting','keep')),
          CHECK((outcome='waiting')=(replacement IS NULL)),
          CHECK(replacement IS NULL OR (outcome='keep')=(prior=replacement)),
          PRIMARY KEY(operation,version_id)
        )
    """)
    op.execute("""
        CREATE INDEX pending_recalculation
          ON standard_recalculation(publication,state,id)
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE standard_work,standard_publication,standard_recalculation,
          standard_revision_log,standard_restoration
          IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM standard_work WHERE kind IN ('release','control'))
            OR EXISTS (SELECT FROM standard_revision_log)
          THEN RAISE EXCEPTION 'cannot discard published mapping or batch';
          END IF;
        END $$;
    """)
    op.execute("DROP TABLE standard_recalculation")
    op.execute("DROP TABLE standard_restoration")
    op.execute("DROP TABLE standard_publication")
    op.execute("DROP TABLE standard_revision_log")
    _kinds(release=False)
