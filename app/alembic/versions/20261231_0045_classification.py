"""Import the documented research-industry vocabulary, never infer service coverage."""

import hashlib
import json

from sqlalchemy import text

from alembic import op

revision = "20261231_0045"
down_revision = "20261231_0044"

# Frozen evidence from document vocabulary v2. The order assigns initial codes only.
_NAMES = (
    "石油石化、煤炭、有色金属、电力及公用事业、钢铁、基础化工、建筑、建材、轻工制造、"
    "机械、电力设备、国防军工、汽车、商贸零售、消费者服务、家电、纺织服装、医药、"
    "食品饮料、农林牧渔、银行、非银行金融、房地产、交通运输、电子元器件、通信、"
    "计算机、传媒、综合"
).split("、")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def seed() -> None:
    db = op.get_bind()
    meaning = {
        "description": "按经营活动划分的行业。服务对象与研究对象分别取值，互不推断。"
    }
    source = {
        "original": "Wind 研报平台",
        "document_version": 2,
        "names": _NAMES,
        "industry": meaning,
    }
    encoded = _json(source)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    db.execute(
        text("""
        INSERT INTO semantic_source(source,revision,snapshot,digest)
        VALUES ('knowbase.classification','1',CAST(:data AS jsonb),:digest)
        ON CONFLICT DO NOTHING
    """),
        {"data": encoded, "digest": digest},
    )
    db.execute(
        text("""
        INSERT INTO semantic_concept(source,revision,code,kind,label,attributes)
        VALUES ('knowbase.classification','1','industry','dimension','行业',
                CAST(:data AS jsonb))
        ON CONFLICT DO NOTHING
    """),
        {"data": _json(meaning)},
    )
    db.exec_driver_sql("""
        INSERT INTO semantic_label(source,revision,code,normalized)
        VALUES ('knowbase.classification','1','industry','行业') ON CONFLICT DO NOTHING
    """)
    definition = {
        "program": 1,
        "term": {
            "source": "knowbase.classification",
            "revision": "1",
            "code": "industry",
            "digest": digest,
        },
        "industries": [
            {
                "code": f"ind_{i:04d}",
                "label": name,
                "parent": None,
                "active": True,
                "meaning": f"首版投研分类中「{name}」所指行业。",
                "boundary": "沿用原研报行业边界，未提供更细的划分依据。",
                "mappings": [
                    {
                        "provider": "Wind",
                        "name": name,
                        "catalog": "研报平台",
                        "revision": "knowbase.document:2",
                        "basis": "原资料词表第 2 版行业清单",
                        "external_code": None,
                        "scope": "original",
                    }
                ],
            }
            for i, name in enumerate(_NAMES, 1)
        ],
        "specialties": [],
    }
    raw = _json(definition)
    pin = hashlib.sha256(raw.encode()).hexdigest()
    db.execute(
        text("""
        INSERT INTO classification_release(revision,actor,definition,digest)
        VALUES (1,'system:initial-import',CAST(:definition AS jsonb),:digest)
        ON CONFLICT DO NOTHING
    """),
        {"definition": raw, "digest": pin},
    )
    row = db.exec_driver_sql("""
        SELECT s.snapshot,s.digest,c.attributes,c.kind,c.label,r.definition,r.digest
        FROM semantic_source s JOIN semantic_concept c USING(source,revision)
        CROSS JOIN classification_release r
        WHERE s.source='knowbase.classification' AND s.revision='1'
            AND c.code='industry' AND r.revision=1
    """).one()
    if tuple(row) != (source, digest, meaning, "dimension", "行业", definition, pin):
        raise RuntimeError("classification import conflicts with archived evidence")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE classification_release(
            revision integer PRIMARY KEY CHECK (revision>0),
            operation_id uuid UNIQUE,
            actor varchar(255) NOT NULL,
            released_at timestamptz NOT NULL DEFAULT now(),
            digest varchar(64) NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
            definition jsonb NOT NULL CHECK (jsonb_typeof(definition)='object'),
            CHECK ((revision=1)=(operation_id IS NULL))
        )
    """)
    seed()
    op.execute("""
        CREATE TABLE classification_grant(
            subject varchar(255) NOT NULL,
            industry varchar(16) NOT NULL
                CHECK(industry='*' OR industry ~ '^ind_[a-z0-9]{4,12}$'),
            can_edit boolean NOT NULL, can_publish boolean NOT NULL,
            PRIMARY KEY(subject,industry)
        )
    """)
    op.execute("""
        CREATE TABLE classification_change(
            operation_id uuid PRIMARY KEY,
            draft uuid NOT NULL,
            version integer NOT NULL CHECK(version>0),
            base integer NOT NULL REFERENCES classification_release(revision),
            actor varchar(255) NOT NULL,
            scope varchar(16) NOT NULL,
            request_digest varchar(64) NOT NULL,
            node jsonb NOT NULL CHECK(jsonb_typeof(node)='object'),
            place_before varchar(16),
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(draft,version)
        )
    """)
    op.execute("""
        ALTER TABLE classification_release
        ADD COLUMN change_id uuid UNIQUE REFERENCES classification_change(operation_id),
        ADD COLUMN preview varchar(64)
    """)
    op.execute("""
        CREATE TABLE classification_notice(
            revision integer NOT NULL REFERENCES classification_release(revision),
            app varchar(16) NOT NULL
                CHECK(app IN ('knowbench','knowlab','knowfeed','knowmart')),
            sequence bigint NOT NULL DEFAULT 0 CHECK(sequence>=0),
            applied integer REFERENCES classification_release(revision),
            indexed integer REFERENCES classification_release(revision),
            checked_at timestamptz,
            issue varchar(32),
            PRIMARY KEY(revision,app),
            CHECK(applied<=revision AND (indexed IS NULL OR
                 (applied IS NOT NULL AND indexed<=applied)))
        )
    """)
    op.execute("""
        INSERT INTO classification_notice(revision,app)
        VALUES(1,'knowbench'),(1,'knowlab'),(1,'knowfeed'),(1,'knowmart')
    """)
    op.execute("""
        ALTER TABLE user_data_item
        ADD COLUMN classification_revision integer
            REFERENCES classification_release(revision),
        ADD COLUMN affiliations jsonb NOT NULL DEFAULT '{}'
            CHECK(jsonb_typeof(affiliations)='object')
    """)
    op.execute("""
        CREATE TABLE industry_import(
            item_id uuid PRIMARY KEY REFERENCES user_data_item(id) ON DELETE CASCADE,
            original_name varchar(16) NOT NULL,
            vocab_version integer,
            resolved_code varchar(16)
        )
    """)
    op.execute("""
        INSERT INTO industry_import(item_id,original_name,vocab_version,resolved_code)
        SELECT i.id,i.industry,i.vocab_version,node->>'code'
        FROM user_data_item i LEFT JOIN (
            SELECT jsonb_array_elements(definition->'industries') AS node
            FROM classification_release WHERE revision=1
        ) seeded ON i.vocab_version=2 AND i.industry=node->>'label'
        WHERE i.industry IS NOT NULL
    """)
    op.execute("""
        UPDATE user_data_item i
        SET industry=m.resolved_code,
            classification_revision=CASE WHEN m.resolved_code IS NOT NULL THEN 1 END
        FROM industry_import m WHERE i.id=m.item_id
    """)
    op.execute("""
        ALTER TABLE user_data_item ADD CONSTRAINT ck_item_classification_ref CHECK (
            (industry IS NULL OR industry ~ '^ind_[a-z0-9]{4,12}$') AND
            (classification_revision IS NOT NULL OR
                (industry IS NULL AND affiliations='{}'))
        )
    """)


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("""
        SELECT EXISTS (SELECT FROM classification_release WHERE revision<>1)
        OR EXISTS (SELECT FROM classification_change)
        OR EXISTS (SELECT FROM classification_grant)
        OR EXISTS (SELECT FROM classification_notice WHERE sequence>0)
        OR EXISTS (
            SELECT FROM user_data_item i LEFT JOIN industry_import m ON m.item_id=i.id
            WHERE i.affiliations <> '{}' OR i.industry IS DISTINCT FROM m.resolved_code
               OR i.classification_revision IS DISTINCT FROM
                    (CASE WHEN m.resolved_code IS NOT NULL THEN 1 END)
        )
    """)
        .scalar_one()
    ):
        raise RuntimeError("retain adopted classifications and release evidence")
    op.drop_constraint("ck_item_classification_ref", "user_data_item", type_="check")
    op.execute("""
        UPDATE user_data_item i SET industry=m.original_name
        FROM industry_import m WHERE m.item_id=i.id
    """)
    op.drop_table("industry_import")
    op.drop_column("user_data_item", "affiliations")
    op.drop_column("user_data_item", "classification_revision")
    op.drop_table("classification_notice")
    op.drop_column("classification_release", "change_id")
    op.drop_table("classification_change")
    op.drop_table("classification_grant")
    op.drop_table("classification_release")
    op.execute("""
        DELETE FROM semantic_label WHERE source='knowbase.classification'
            AND revision='1' AND code='industry' AND normalized='行业'
    """)
    op.execute("""
        DELETE FROM semantic_concept WHERE source='knowbase.classification'
            AND revision='1' AND code='industry'
    """)
    op.execute("""
        DELETE FROM semantic_source
        WHERE source='knowbase.classification' AND revision='1'
    """)
