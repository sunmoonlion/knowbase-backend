"""Pin the evidence for a governed record to its exact published file and row."""

import hashlib
import json

from sqlalchemy import text

from alembic import op

revision = "20270101_0073"
down_revision = "20270101_0072"

SOURCE = "knowbase.member"
# These are identities of observations, not a template imposed on input files.
RULES = {
    "quotation": {
        "label": "单次报价",
        "description": "按原始报价方、品种等级、市场、时点、场次和计价口径核实。同一组合多笔须有原始编号。价格和行序不作身份依据。",
        "number_scope": ["originator", "market", "instant", "session"],
        "publications": ["bulletin", "series"],
        "roles": {
            "originator": "原始报价方",
            "market": "市场",
            "object": "品种",
            "grade": "规格等级",
            "instant": "报价时点",
            "session": "场次",
            "basis": "计价口径",
        },
        "match": {
            "bulletin": {"market": "market"},
            "series": {"object": "object", "basis": "basis"},
        },
    },
    "measurement": {
        "label": "单次观测",
        "description": "按原始观测方、对象、指标、时点和观测口径核实。瞬时与时段观测分列。同一组合多笔须有原始编号。",
        "number_scope": ["originator", "instant", "metric", "basis"],
        "publications": ["observation", "series"],
        "roles": {
            "originator": "观测站或原始观测方",
            "object": "观测对象",
            "metric": "指标",
            "instant": "观测时点",
            "basis": "观测口径",
        },
        "match": {
            "series": {"object": "object", "metric": "metric", "basis": "basis"},
            "observation": {
                "object": "object",
                "metric": "metric",
                "basis": "basis",
                "instant": "observed_at",
            },
        },
    },
}


def _states(extra: str, event: str) -> None:
    op.execute(f"""
        ALTER TABLE data_case_event DROP CONSTRAINT data_case_event_kind_check,
        ADD CONSTRAINT data_case_event_kind_check CHECK (kind IN (
            'received','claim','assign','revoked','resolved','returned','supplemented'{event}))
    """)
    op.execute(f"""
        ALTER TABLE data_case DROP CONSTRAINT data_case_source_state_check,
        ADD CONSTRAINT data_case_source_state_check CHECK (source_state IN (
            'failed','ragflow_parse_failed','ragflow_config_error','external_api_error',
            'artifact_unreadable','legacy_binding_missing','reconciliation_required',
            'origin_review','reading_quality'{extra}))
    """)


def upgrade() -> None:
    db = op.get_bind()
    data = json.dumps(RULES, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    args = dict(
        source=SOURCE, snapshot=data, digest=hashlib.sha256(data.encode()).hexdigest()
    )
    db.execute(
        text("""
        INSERT INTO semantic_source(source,revision,snapshot,digest)
        VALUES (:source,'1',CAST(:snapshot AS jsonb),:digest)
    """),
        args,
    )
    db.execute(
        text("""
        INSERT INTO semantic_concept(source,revision,code,kind,label,attributes)
        SELECT source,revision,t.key,'record_type',t.value->>'label',t.value
        FROM semantic_source CROSS JOIN LATERAL jsonb_each(snapshot) t
        WHERE source=:source AND revision='1'
    """),
        args,
    )
    db.execute(
        text("""
        INSERT INTO semantic_label(source,revision,code,normalized)
        SELECT source,revision,code,label FROM semantic_concept
        WHERE source=:source AND revision='1'
    """),
        args,
    )
    _states(",'member_review'", ",'deferred'")
    op.execute("""
        CREATE TABLE knowledge_fact (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            realm text NOT NULL,
            source text NOT NULL,
            policy text NOT NULL,
            kind text NOT NULL,
            descriptor text NOT NULL CHECK (descriptor ~ '^[a-f0-9]{64}$'),
            identity text NOT NULL CHECK (identity ~ '^[a-f0-9]{64}$'),
            native text CHECK (native ~ '^[a-f0-9]{64}$'),
            terms jsonb NOT NULL CHECK (jsonb_typeof(terms)='object'),
            FOREIGN KEY(source,policy,kind) REFERENCES semantic_concept(source,revision,code),
            UNIQUE(realm,identity),
            UNIQUE(realm,native)
        )
    """)
    op.execute("CREATE INDEX member_dimensions ON knowledge_fact(realm,descriptor)")
    op.execute("""
        CREATE TABLE knowledge_member_review (
            operation uuid PRIMARY KEY REFERENCES data_case_event(operation),
            case_id uuid NOT NULL REFERENCES data_case(id),
            arrival uuid NOT NULL REFERENCES knowledge_arrival(id),
            version_id uuid NOT NULL REFERENCES user_data_version(id),
            request text NOT NULL CHECK (request ~ '^[a-f0-9]{64}$'),
            confirmed boolean NOT NULL,
            policy text NOT NULL,
            digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
            mapping jsonb NOT NULL CHECK (jsonb_typeof(mapping)='object'),
            receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt)='object'),
            UNIQUE(operation,version_id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX confirmed_member_version ON knowledge_member_review(version_id)
        WHERE confirmed
    """)
    op.execute("""
        CREATE INDEX member_history ON knowledge_member_review(case_id)
    """)
    op.execute("""
        CREATE TABLE knowledge_member (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            operation uuid NOT NULL,
            version_id uuid NOT NULL,
            fact_id uuid NOT NULL REFERENCES knowledge_fact(id),
            sheet integer NOT NULL CHECK (sheet>=0),
            position integer NOT NULL CHECK (position>1),
            evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence)='object'),
            observed_at timestamptz NOT NULL,
            previous uuid,
            UNIQUE(id,fact_id),
            FOREIGN KEY (previous,fact_id) REFERENCES knowledge_member(id,fact_id),
            FOREIGN KEY (operation,version_id)
              REFERENCES knowledge_member_review(operation,version_id),
            UNIQUE(version_id,fact_id),
            UNIQUE(version_id,sheet,position)
        )
    """)
    op.execute(
        "CREATE INDEX prior_member ON knowledge_member(previous) WHERE previous IS NOT NULL"
    )
    op.execute("CREATE INDEX fact_evidence ON knowledge_member(fact_id,version_id)")
    op.execute("""
        CREATE FUNCTION queue_member_review(only_id uuid) RETURNS void
        LANGUAGE sql SET search_path FROM CURRENT AS $$
        WITH opened AS (
            INSERT INTO data_case(source_id,source_state,received_at)
            SELECT a.id,'member_review',a.created_at FROM knowledge_arrival a
            JOIN user_data_version v ON v.id=a.version_id
            WHERE (only_id IS NULL OR a.id=only_id)
              AND a.realm='disclosure' AND a.owner='public:disclosure'
              AND a.decision IN ('new','correction') AND split_part(v.media_type,';',1)
                IN ('text/csv','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
              AND EXISTS (SELECT FROM semantic_concept c WHERE c.source='knowbase.member'
                AND c.revision='1' AND c.attributes->'publications' ? (a.evidence#>>'{origin,kind}'))
            RETURNING id,revision,duty
        )
        INSERT INTO data_case_event(case_id,revision,duty,kind)
          SELECT id,revision,duty,'received' FROM opened
        $$
    """)
    op.execute("""
        CREATE FUNCTION queue_member_arrival() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          PERFORM queue_member_review(NEW.id);
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER member_review_received AFTER INSERT ON knowledge_arrival
        FOR EACH ROW WHEN (NEW.decision IN ('new','correction'))
        EXECUTE FUNCTION queue_member_arrival()
    """)
    op.execute("SELECT queue_member_review(NULL)")


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_arrival,data_case IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .exec_driver_sql("""
        SELECT EXISTS(SELECT FROM data_case WHERE source_state='member_review'
                        AND (revision<>1 OR assignee IS NOT NULL OR closed_at IS NOT NULL))
            OR EXISTS(SELECT FROM knowledge_member_review)
            OR EXISTS(SELECT FROM knowledge_fact)
    """)
        .scalar_one()
    ):
        raise RuntimeError("Retain record decisions and assignments")
    op.execute("DROP TRIGGER member_review_received ON knowledge_arrival")
    op.execute("DROP FUNCTION queue_member_arrival(),queue_member_review(uuid)")
    op.execute("""
       DELETE FROM data_case_event e USING data_case c WHERE e.case_id=c.id
       AND c.source_state='member_review' AND e.kind='received'
    """)
    op.execute("DELETE FROM data_case WHERE source_state='member_review'")
    _states("", "")
    op.execute("DROP TABLE knowledge_member,knowledge_member_review,knowledge_fact")
    for table in ("semantic_label", "semantic_concept", "semantic_source"):
        op.get_bind().execute(
            text(f"DELETE FROM {table} WHERE source=:source AND revision='1'"),
            dict(source=SOURCE),
        )
