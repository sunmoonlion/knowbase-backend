"""Separate the handoff, issuer's publication and knowledge version."""

import hashlib
import json

from sqlalchemy import text

from alembic import op

revision = "20261231_0048"
down_revision = "20261231_0047"

RULES = {
    "periodic": {
        "label": "定期披露",
        "description": "按发布主体、文种、报告期和形态核实同一报告，披露日只校核版本。",
        "fields": [
            "issuer",
            "subject",
            "document_type",
            "period_start",
            "period_end",
            "edition",
        ],
        "calendar": ["period_start", "period_end"],
    },
    "publication": {
        "label": "独立编号的正式发布",
        "description": "以发布主体在本编号体系内不复用的原始编号、文种和形态核对。",
        "fields": ["issuer", "publication", "document_type", "edition"],
    },
    "bulletin": {
        "label": "按场次发布的资料",
        "description": "核对发布主体、市场、表种、业务日及场次。",
        "fields": ["issuer", "market", "series", "business_date", "session"],
        "calendar": ["business_date"],
    },
    "response": {
        "label": "按原请求留存的私人回复",
        "description": "仅识别本次交接的私人副本，不证明跨请求的同源、事实或许可。",
        "fields": ["handoff"],
    },
}
SOURCE = "knowbase.publication"


def upgrade() -> None:
    db = op.get_bind()
    snapshot = json.dumps(
        RULES, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    db.execute(
        text("""
        INSERT INTO semantic_source(source,revision,snapshot,digest)
        VALUES (:source,'1',CAST(:snapshot AS jsonb),:digest)
    """),
        dict(
            source=SOURCE,
            snapshot=snapshot,
            digest=hashlib.sha256(snapshot.encode()).hexdigest(),
        ),
    )
    for code, rule in RULES.items():
        db.execute(
            text("""
            INSERT INTO semantic_concept(source,revision,code,kind,label,attributes)
            VALUES (:source,'1',:code,'knowledge_type',:label,CAST(:data AS jsonb))
        """),
            dict(source=SOURCE, code=code, label=rule["label"], data=json.dumps(rule)),
        )
        db.execute(
            text("""
            INSERT INTO semantic_label(source,revision,code,normalized)
            VALUES (:source,'1',:code,:label)
        """),
            dict(source=SOURCE, code=code, label=rule["label"]),
        )
    op.execute("""
        CREATE TABLE knowledge_arrival (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            owner varchar(255) NOT NULL,
            realm varchar(64) NOT NULL,
            handoff uuid NOT NULL,
            request varchar(64) NOT NULL,
            policy varchar(64) NOT NULL,
            source_key varchar(64),
            business_key varchar(64),
            origin_revision varchar(200),
            decision varchar(16) NOT NULL,
            reason varchar(64) NOT NULL,
            evidence jsonb NOT NULL,
            sha256 varchar(64) NOT NULL,
            object_key text NOT NULL,
            version_id uuid REFERENCES user_data_version(id),
            prior uuid REFERENCES knowledge_arrival(id),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_arrival_operation UNIQUE(realm,handoff,request),
            CONSTRAINT ck_arrival_decision CHECK(
                (decision='review' AND version_id IS NULL)
                OR (decision='legacy' AND version_id IS NOT NULL)
                OR (decision IN ('new','forward','correction')
                    AND source_key IS NOT NULL AND business_key IS NOT NULL
                    AND origin_revision IS NOT NULL AND version_id IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_arrival_handoff ON knowledge_arrival(realm,handoff)
        WHERE reason <> 'handoff_conflict'
    """)
    for name in ("business_key", "source_key"):
        op.execute(f"""
            CREATE UNIQUE INDEX uq_arrival_{name}
            ON knowledge_arrival(realm,{name},origin_revision)
            WHERE decision IN ('new','correction')
        """)
    op.execute("CREATE INDEX ix_arrival_version ON knowledge_arrival(version_id)")
    op.execute("""
        CREATE INDEX ix_arrival_review ON knowledge_arrival(decision,created_at,id)
    """)
    # No guessed issuer, correction, transfer or acquisition. The historic
    # version UUID is a local migration reference, never a live caller receipt.
    op.execute("""
        INSERT INTO knowledge_arrival
            (owner,realm,handoff,request,policy,decision,reason,evidence,sha256,
             object_key,version_id,created_at)
        SELECT i.owner_subject,'history',v.id,v.sha256,'history','legacy',
               'origin_unverified',jsonb_build_object(
                   'origin',i.content_origin,'provenance',i.provenance,
                   'disclosed_on',v.disclosed_on,'source_url',v.source_url),
               v.sha256,v.object_key,v.id,v.created_at
        FROM user_data_item i JOIN user_data_version v ON i.id=v.item_id
        WHERE i.content_origin IN ('disclosure','collected')
    """)
    op.drop_index("uq_user_data_item_public_document", table_name="user_data_item")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("""
        SELECT EXISTS(SELECT FROM knowledge_arrival WHERE decision <> 'legacy')
    """).scalar_one():
        raise RuntimeError("preserve delivery receipts and origin evidence")
    op.execute("""
        CREATE UNIQUE INDEX uq_user_data_item_public_document
        ON user_data_item
            ((provenance ->> 'channel'), (provenance ->> 'channel_doc_id'))
        WHERE owner_subject = 'public:disclosure'
    """)
    op.drop_table("knowledge_arrival")
    for table in ("semantic_label", "semantic_concept", "semantic_source"):
        db.execute(
            text(f"DELETE FROM {table} WHERE source=:source AND revision='1'"),
            dict(source=SOURCE),
        )
