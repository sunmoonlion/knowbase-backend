"""Retain the first publication policy. Bind explicitly related releases separately."""

import hashlib
import json

from sqlalchemy import text

from alembic import op

revision = "20270101_0072"
down_revision = "20270101_0071"

SOURCE = "knowbase.publication"
FIRST = "584d0834a406e7a95f51eac43feeeadf5dfccba068a1c80fcae5f2e063badfe6"


def _encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def upgrade() -> None:
    db = op.get_bind()
    rules = db.execute(
        text("""
        SELECT snapshot FROM semantic_source WHERE source=:source
          AND revision='1' AND digest=:first FOR SHARE
    """),
        dict(source=SOURCE, first=FIRST),
    ).scalar_one()
    if hashlib.sha256(_encode(rules).encode()).hexdigest() != FIRST:
        raise RuntimeError("Check the original publication rules")
    rules["publication"]["relations"] = True
    rules["observation"] = {
        "label": "独立发布的观测",
        "description": "按发布方、观测对象、指标、带时区的观测时点和口径比较。保留原时区，按同一时刻核实。读数不参与识别。",
        "fields": ["issuer", "object", "metric", "observed_at", "basis"],
        "instants": ["observed_at"],
    }
    rules["series"] = {
        "label": "独立发布的序列",
        "description": "按发布方、正式编号、对象、指标、频率和口径识别。成员随发布修订留存，普通查询不建项。",
        "fields": ["issuer", "publication", "object", "metric", "frequency", "basis"],
    }
    snapshot = _encode(rules)
    db.execute(
        text("""
        INSERT INTO semantic_source(source,revision,snapshot,digest)
        VALUES (:source,'2',CAST(:snapshot AS jsonb),:digest)
    """),
        dict(
            source=SOURCE,
            snapshot=snapshot,
            digest=hashlib.sha256(snapshot.encode()).hexdigest(),
        ),
    )
    db.execute(
        text("""
        INSERT INTO semantic_concept(source,revision,code,kind,label,attributes)
        SELECT source,revision,t.key,'knowledge_type',t.value->>'label',t.value
        FROM semantic_source CROSS JOIN LATERAL jsonb_each(snapshot) t
        WHERE source=:source AND revision='2'
    """),
        dict(source=SOURCE),
    )
    db.execute(
        text("""
        INSERT INTO semantic_label(source,revision,code,normalized)
        SELECT source,revision,code,label FROM semantic_concept
        WHERE source=:source AND revision='2'
    """),
        dict(source=SOURCE),
    )
    op.execute("""
        ALTER TABLE knowledge_arrival
          ADD COLUMN related uuid REFERENCES knowledge_arrival(id),
          ADD CONSTRAINT ck_distinct_publication CHECK (
            related IS NULL OR (related<>id AND related IS DISTINCT FROM prior))
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_arrival IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .exec_driver_sql("""
        SELECT EXISTS(SELECT FROM knowledge_arrival WHERE policy='2' OR related IS NOT NULL)
    """)
        .scalar_one()
    ):
        raise RuntimeError("Retain the publication rule and evidence")
    op.execute("ALTER TABLE knowledge_arrival DROP COLUMN related")
    for table in ("semantic_label", "semantic_concept", "semantic_source"):
        op.get_bind().execute(
            text(f"DELETE FROM {table} WHERE source=:source AND revision='2'"),
            dict(source=SOURCE),
        )
