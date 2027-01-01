"""Preserve material identities and evidence when adopting industry codes."""

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db

from app.domain.classification import Definition
from app.domain.semantic_catalog import fingerprint


def migration(connection: Connection, action: str) -> None:
    # Revert dependants before their release table. Each downgrade retains
    # its own evidence checks, including author classification receipts.
    releases = ROOT / "alembic/versions/20261231_0045_classification.py"
    methods = ROOT / "alembic/versions/20270101_0074_method_classification.py"
    steps = {
        "seed": [releases],
        "downgrade": [methods, releases],
        "upgrade": [releases, methods],
    }
    _run(connection, steps[action], action)


async def test_industry_import_and_downgrade(
    db: async_sessionmaker[AsyncSession],
) -> None:
    first = await sql(
        db, "SELECT definition FROM classification_release WHERE revision=1"
    )
    assert isinstance(first, dict)
    assert Definition.model_validate(first).model_dump(mode="json") == first
    assert len(first["industries"]) == 29
    assert [x["label"] for x in first["industries"][20:22]] == ["银行", "非银行金融"]
    assert not any(x["parent"] for x in first["industries"])
    assert all(x["label"] == x["mappings"][0]["name"] for x in first["industries"])
    assert await sql(
        db, "SELECT digest FROM classification_release WHERE revision=1"
    ) == fingerprint(first)
    async with db() as s, s.begin():
        conn = await s.connection()
        await conn.run_sync(migration, "downgrade")
        await s.execute(
            text("""
            INSERT INTO user_data_item
            (id,owner_subject,name,object_key,media_type,size_bytes,sha256,content_origin,
             license,description_status,current_version,vocab_version,industry)
            SELECT uuid_generate_v4(),'alice',name,name,'text/plain',1,repeat('a',64),
                'upload','self','confirmed',1,v,original
            FROM (VALUES ('valid',2,'银行'),('uncertain',1,'银行'),
                         ('unmapped',2,'不存在'),
                         ('empty',2,NULL)) AS old(name,v,original)
        """)
        )
        lookup = text(
            "SELECT id,name,industry,vocab_version,license,current_version,sha256 "
            "FROM user_data_item ORDER BY name"
        )
        before = (await s.execute(lookup)).all()
        await conn.run_sync(migration, "upgrade")
        await conn.run_sync(migration, "seed")
        actual = (
            await s.execute(
                text(
                    "SELECT name,industry,classification_revision,affiliations "
                    "FROM user_data_item ORDER BY name"
                )
            )
        ).all()
        assert actual == [
            ("empty", None, None, {}),
            ("uncertain", None, None, {}),
            ("unmapped", None, None, {}),
            ("valid", first["industries"][20]["code"], 1, {}),
        ]
        assert (
            await s.execute(
                text("SELECT count(*) FROM industry_import WHERE resolved_code IS NULL")
            )
        ).scalar_one() == 2
        await conn.run_sync(migration, "downgrade")
        assert (await s.execute(lookup)).all() == before
        await conn.run_sync(migration, "upgrade")
    assert await sql(db, "SELECT count(*) FROM industry_import") == 3
    async with db() as s, s.begin():
        conn = await s.connection()
        await s.execute(
            text(
                """UPDATE user_data_item SET classification_revision=1,
                    affiliations=jsonb_build_object(CAST(:code AS text), '[]'::jsonb)
                   WHERE name='empty'"""
            ),
            {"code": first["industries"][0]["code"]},
        )
        with pytest.raises(RuntimeError, match="retain"):
            await conn.run_sync(migration, "downgrade")
    assert await sql(db, "SELECT count(*) FROM user_data_item") == 4


async def test_reimport_preserves_manual_release_and_detects_drift(
    db: async_sessionmaker[AsyncSession],
) -> None:
    async with db() as s, s.begin():
        conn = await s.connection()
        await s.execute(
            text("""
            INSERT INTO classification_release(
                revision,operation_id,actor,definition,digest
            )
            SELECT 2,uuid_generate_v4(),'editor',definition,digest
            FROM classification_release WHERE revision=1
        """)
        )
        await conn.run_sync(migration, "seed")
        assert (
            await s.execute(
                text("""
            SELECT revision,actor FROM classification_release ORDER BY revision
        """)
            )
        ).all() == [(1, "system:initial-import"), (2, "editor")]
        with pytest.raises(RuntimeError, match="retain"):
            await conn.run_sync(migration, "downgrade")
        await s.execute(
            text("""
            UPDATE classification_release SET definition='{}' WHERE revision=1
        """)
        )
        with pytest.raises(RuntimeError, match="conflicts"):
            await conn.run_sync(migration, "seed")
