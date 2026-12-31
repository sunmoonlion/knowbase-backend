"""Freeze the seven attribute bindings without rewriting adopted catalog revisions."""

import json

from sqlalchemy import text

from alembic import op

revision = "20261231_0046"
down_revision = "20261231_0045"

SNAPSHOT = {
    "institution": {
        "label": "来源机构",
        "description": "发布研究报告的机构，按原署名记录。",
        "usage": {
            "code": "institution",
            "applies_to": "research",
            "operator": "substring",
            "max_items": 1,
            "max_text": 100,
            "choices": [],
        },
    },
    "analysts": {
        "label": "研究员",
        "description": "在研究报告中署名的研究人员，可有多人。",
        "usage": {
            "code": "analysts",
            "applies_to": "research",
            "operator": "includes",
            "max_items": 20,
            "max_text": 100,
            "choices": [],
        },
    },
    "rating": {
        "label": "评级",
        "description": "报告给研究对象的评级，保留原评语。",
        "usage": {
            "code": "rating",
            "applies_to": "research",
            "operator": "equal",
            "max_items": 1,
            "max_text": 100,
            "choices": [],
        },
    },
    "market": {
        "label": "市场",
        "description": "报告研究对象所在的证券市场。",
        "usage": {
            "code": "market",
            "applies_to": "research",
            "operator": "equal",
            "max_items": 1,
            "max_text": 100,
            "choices": [
                {"code": "cn", "label": "A股"},
                {"code": "hk", "label": "港股"},
                {"code": "us", "label": "美股"},
                {"code": "other", "label": "其他"},
            ],
        },
    },
    "depth": {
        "label": "深度",
        "description": "报告在其研究范围内的分析深度。",
        "usage": {
            "code": "depth",
            "applies_to": "research",
            "operator": "equal",
            "max_items": 1,
            "max_text": 100,
            "choices": [
                {"code": "deep", "label": "深度"},
                {"code": "regular", "label": "一般"},
            ],
        },
    },
    "frequency": {
        "label": "更新频率",
        "description": "同系列研究报告的更新周期。",
        "usage": {
            "code": "frequency",
            "applies_to": "research",
            "operator": "equal",
            "max_items": 1,
            "max_text": 100,
            "choices": [
                {"code": "daily", "label": "日"},
                {"code": "weekly", "label": "周"},
                {"code": "monthly", "label": "月"},
                {"code": "quarterly", "label": "季"},
                {"code": "yearly", "label": "年"},
                {"code": "irregular", "label": "不定期"},
            ],
        },
    },
    "forecast": {
        "label": "盈利预测",
        "description": "报告披露的盈利预测事项，可同时涉及多种事项。",
        "usage": {
            "code": "forecast",
            "applies_to": "research",
            "operator": "includes",
            "max_items": 20,
            "max_text": 100,
            "choices": [
                {"code": "initiation", "label": "首次覆盖"},
                {"code": "rating_change", "label": "评级变动"},
                {"code": "estimate_change", "label": "预测变动"},
            ],
        },
    },
}
DIGEST = "3a8b4771cc1eb2d5313492a22dd77836d6cb38a09f83ed40f8de7df8dc3b51f3"


def upgrade() -> None:
    db = op.get_bind()
    db.execute(
        text("""
        INSERT INTO semantic_source(source,revision,snapshot,digest)
        VALUES ('knowbase.attributes','1',CAST(:data AS jsonb),:digest)
    """),
        {"data": json.dumps(SNAPSHOT), "digest": DIGEST},
    )
    for code, item in SNAPSHOT.items():
        db.execute(
            text("""
            INSERT INTO semantic_concept(source,revision,code,kind,label,attributes)
            VALUES ('knowbase.attributes','1',:code,'dimension',:label,
                    CAST(:data AS jsonb))
        """),
            {"code": code, "label": item["label"], "data": json.dumps(item)},
        )
        db.execute(
            text("""
            INSERT INTO semantic_label(source,revision,code,normalized)
            VALUES ('knowbase.attributes','1',:code,:label)
        """),
            {"code": code, "label": item["label"]},
        )


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("""
        SELECT EXISTS(SELECT FROM classification_release
                      WHERE definition ? 'dimensions')
            OR EXISTS(SELECT FROM classification_change
                      WHERE node->>'kind'='dimension')
    """).scalar_one():
        raise RuntimeError(
            "keep dimension revisions for adopted rules and draft receipts"
        )
    db.exec_driver_sql(
        "DELETE FROM semantic_label WHERE source='knowbase.attributes' AND revision='1'"
    )
    db.exec_driver_sql(
        "DELETE FROM semantic_concept "
        "WHERE source='knowbase.attributes' AND revision='1'"
    )
    db.exec_driver_sql(
        "DELETE FROM semantic_source "
        "WHERE source='knowbase.attributes' AND revision='1'"
    )
