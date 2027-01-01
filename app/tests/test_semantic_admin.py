"""Use the fixed catalog from the real vocabulary page without assigning data rights."""

import asyncio

import pytest
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql

from app.domain.semantic_catalog import CatalogConflict
from app.infrastructure.semantic_foundation import approved_index

BASE = "/api/admin/v1/user-data/meanings"


async def install(db):
    async with db() as session, session.begin():
        await approved_index(session, install=True)


async def test_approved_source_bootstrap_is_atomic_and_detects_drift(
    db, tmp_path, monkeypatch
):
    import json

    from app.infrastructure import semantic_foundation as foundation

    data = json.loads(foundation.SLOTS.read_bytes())
    next(iter(data["terms"].values()))["label"] = "Unreviewed"
    other = tmp_path / "slots.json"
    other.write_text(json.dumps(data))
    with monkeypatch.context() as patch:
        patch.setattr(foundation, "SLOTS", other)
        with pytest.raises(CatalogConflict, match="pinned release"):
            await install(db)
    assert (
        await sql(
            db, "select count(*) from semantic_concept where source='knowlab.slot'"
        )
        == 0
    )

    await asyncio.gather(install(db), install(db))
    assert await sql(db, "select count(*) from semantic_use") == 555
    assert await sql(db, "select count(*) from semantic_reference") == 172
    assert await sql(db, "select count(*) from semantic_preset") == 6
    await sql(db, "update semantic_concept set label='changed' where code='IS.REVENUE'")
    with pytest.raises(CatalogConflict):
        await install(db)
    assert (
        await sql(db, "select count(*) from semantic_concept where code='IS.REVENUE'")
        == 1
    )


async def test_public_meaning_and_reference_are_separate_from_planned_use(editor, db):
    client, actor = editor
    await install(db)
    resp = await client.get(BASE, params=dict(label="营业收入"))
    assert resp.status_code == 200, resp.text
    page = resp.json()
    rows = {r["concept"]["code"]: r for r in page["items"]}
    assert set(rows) == {"IS.REVENUE", "IS.BANK_OPERATING_INCOME"}
    general = rows["IS.REVENUE"]
    assert general["source"] == "knowbase.account" and general["revision"] == "2"
    assert general["references"][0]["location"] == "statements-1.合并利润表.营业收入"
    assert len(general["references"][0]["artifact_digest"]) == 64
    assert not rows["IS.BANK_OPERATING_INCOME"]["references"]
    choice = dict(application="knowbench", purpose="data_question", code="IS.REVENUE")
    answer = (await client.get(BASE, params=choice)).json()["items"]
    assert len(answer) == 1 and not answer[0]["references"]
    assert [u["stage"] for u in answer[0]["uses"]] == ["planned"]
    for patch in (
        dict(stage="contract"),
        dict(application="knowbase"),
        dict(purpose="source_mapping"),
        dict(source="knowlab.slot"),
    ):
        assert (await client.get(BASE, params=choice | patch)).json()["items"] == []
    assert (await client.get(BASE, params=dict(label="营收"))).json()["items"] == []
    actor.roles = ("knowbase.standards",)
    found = await client.get(BASE, params=dict(source="knowlab.slot"))
    assert len(found.json()["items"]) == 16
    actor.roles = ("knowbase.intake",)
    assert (await client.get(BASE, params=choice)).status_code == 403
    for table in [
        "user_data_fact",
        "user_data_read",
        "user_data_run_grant",
        "reading_attempt",
        "outbox_message",
    ]:
        assert await sql(db, "select count(*) from " + table) == 0


async def test_filter_and_release_must_survive_paging(editor, db):
    client, _ = editor
    assert (await client.get(BASE)).status_code == 503
    await install(db)
    page = (await client.get(BASE)).json()
    token = page["next_cursor"]
    assert token and page["edition"] == "uses-3"
    more = (await client.get(BASE, params=dict(after=token))).json()
    assert more["items"] and more["items"][0] not in page["items"]
    back = more["previous_cursor"]
    assert back and (await client.get(BASE, params=dict(after=back))).json() == page
    assert (
        await client.get(BASE, params=dict(after=back, stage="planned"))
    ).status_code == 409
    assert (
        await client.get(BASE, params=dict(after=token, application="knowbench"))
    ).status_code == 409
    for invalid in (
        dict(after="not-a-cursor"),
        dict(edition="private"),
        dict(offset=3),
        dict(label="abc\x00"),
        dict(group="a\x00"),
        dict(scope="hidden"),
    ):
        rejected = await client.get(BASE, params=invalid)
        assert rejected.status_code in (404, 422) and "items" not in rejected.json()
    await sql(db, "update semantic_index set digest=repeat('0',64)")
    assert (await client.get(BASE)).status_code == 503


async def test_reference_filter_follows_one_contract_and_its_approved_scope(editor, db):
    client, actor = editor
    await install(db)

    async def fetch(**params):
        reply = await client.get(BASE, params=params)
        assert reply.status_code == 200, reply.text
        assert "no-store" in reply.headers["cache-control"]
        return reply.json()["items"]

    both = await fetch(
        label="营业收入",
        source=["knowbase.document", "knowbase.account"],
        company_types=["bank", "general"],
        statement="income",
    )
    assert len(both) == 2
    [definition] = await fetch(
        label="营业收入", company_types="general", revision="2", kind="account"
    )
    assert definition["concept"]["code"] == "IS.REVENUE"
    [ref] = definition["references"]
    selection = dict(location=ref["location"], artifact_digest=ref["artifact_digest"])
    [hit] = await fetch(**selection, application=["knowbase", "knowlab"])
    assert hit["references"] == [ref]
    assert [(u["purpose"], u["stage"]) for u in hit["uses"]] == [
        ("source_mapping", "contract")
    ]
    for dim in (
        dict(stage="planned"),
        dict(purpose="fact_standardization"),
        dict(application="knowfeed"),
        dict(artifact_digest="f" * 64),
        dict(statement="balance"),
        dict(revision="3"),
    ):
        assert not await fetch(**(selection | dim))
    assert (
        await client.get(BASE, params=dict(artifact_digest="invalid"))
    ).status_code == 422
    actor.roles = ("knowbase.standards", "knowbase.intake")
    denied = await client.get(BASE, params=selection)
    assert denied.status_code == 403 and "digest" not in denied.text
