"""Only the current reviewer may close an exception with verified evidence."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from reading_support import choose
from sqlalchemy.exc import DBAPIError
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT as APP
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_origin_review_db import assigned
from test_reading_retry_db import failed
from test_user_facts_db import statements
from test_user_facts_db import world as world

ROOT = "/api/admin/v1/user-data/quality"


async def reviewer(editor, db, monkeypatch):
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    client, identity = editor
    vars(identity).update(actor.model_dump())
    return client, f"{ROOT}/cases/{case}"


async def records(db):
    result: list[int] = []
    for name in (
        "data_case_event",
        "reading_attempt",
        "user_data_rendition",
        "approved_reading",
        "user_data_run_grant",
        "outbox_message",
    ):
        n = await sql(db, f"SELECT count(*) FROM {name}")
        assert isinstance(n, int)
        result.append(n)
    return result


async def test_a_failed_check_cannot_be_signed_off_by_the_assignee(
    editor, db, world, monkeypatch
):
    material, _, _ = await world.publish("600519.SH", 1500, 300, 1300, ok=False)
    demand = str(uuid4())
    ref = f"demand:{demand}:confirmation-id"
    await world.lib.add_public_references("knowfeed", material.id, 1, [("alice", ref)])
    client, url = await reviewer(editor, db, monkeypatch)
    current = await client.get(url, params={"revision": 2})
    assert current.status_code == 200
    item = current.json()
    assert item["checks"][0]["passed"] is False
    assert "BS.TOTAL_ASSETS" in item["fields"]
    assert item["demands"] == [demand] and ref not in current.text
    await world.lib.add_public_references(
        "knowfeed", material.id, 1, [("bob", f"demand:{uuid4()}:private")]
    )
    updated = (await client.get(url, params={"revision": 2})).json()
    assert updated["snapshot"] != item["snapshot"] and len(updated["demands"]) == 2
    before = await records(db)
    body = dict(
        operation=str(uuid4()),
        revision=2,
        source=item["operation"],
        candidate=item["operation"],
        field="BS.TOTAL_ASSETS",
        location="第84页资产负债表",
        reason="复验资产总计",
        snapshot=item["snapshot"],
    )
    response = await client.post(url + "/accept", json=body)
    assert response.status_code == 409, response.text
    assert await records(db) == before
    assert (await client.get(url, params={"revision": 2})).status_code == 200


async def corrected_upload(db, world):
    old = await failed(world, "upload")
    current = await choose(world.lib, "alice", old.material_id, 1, "table")
    await world.lib.consent_processing("alice", old.material_id, 1, current)
    [order] = await world.runs.pending_processing("knowfeed")
    grant = await world.runs.issue_processing("knowfeed", order)
    raw = statements(1000, 600, 900)
    raw.append(replace(raw[3], label="负债和所有者权益总计", row_no=len(raw) + 1))
    table = await world.runs.write_facts("knowfeed", grant.id, order.rule, raw)
    assert table.detail["quality_passed"] is True
    return old, order


async def test_qualified_replacement_closes_only_the_assigned_case(
    editor, db, world, monkeypatch
):
    script = next((APP / "alembic/versions").glob("*_0060_quality_acceptance.py"))

    async def migrate(direction):
        async with db() as session, session.begin():
            await (await session.connection()).run_sync(_run, [script], direction)

    old, new = await corrected_upload(db, world)
    await migrate("downgrade")
    await migrate("upgrade")
    client, url = await reviewer(editor, db, monkeypatch)
    before = await records(db)
    current = await client.get(url, params={"revision": 2})
    assert current.status_code == 200
    item = current.json()
    assert (
        item["operation"] == str(old.operation)
        and not item["public"]
        and not item["retryable"]
    )
    assert item["checks"] == item["evidence"] == []
    assert item.get("candidate") and item["candidate"]["verified"]
    candidate = item["candidate"]
    assert candidate["operation"] == str(new.operation) and candidate["rendition"] == 2
    assert candidate["evidence"] == candidate["checks"] == []
    assert "资产总计" not in current.text and "alice" not in current.text
    body = dict(
        operation=str(uuid4()),
        revision=2,
        source=str(old.operation),
        candidate=str(new.operation),
        field="table",
        location="表格第 2 版回执",
        reason="本人补做后必要检查已通过",
        snapshot=item["snapshot"],
    )
    for changed in (
        dict(source=str(new.operation)),
        dict(candidate=str(old.operation)),
        dict(revision=1),
        dict(field="unexpected"),
        dict(snapshot="0" * 64),
    ):
        assert (
            await client.post(url + "/accept", json=body | changed)
        ).status_code == 409
    for rejected in (
        dict(reason=" "),
        dict(location=""),
        dict(field=""),
        dict(changed=True),
    ):
        assert (
            await client.post(url + "/accept", json=body | rejected)
        ).status_code == 422
    assert (await client.get(ROOT + "/retries/" + str(uuid4()))).status_code == 404
    assert await records(db) == before
    replies = await asyncio.gather(
        *(client.post(url + "/accept", json=body) for _ in range(2))
    )
    assert [x.status_code for x in replies] == [200, 200]
    first = replies[0].json()
    assert replies[1].json() == first
    assert first["revision"] == 3 and first["candidate"] == body["candidate"]
    assert (
        await client.get(ROOT + "/decisions/" + str(body["operation"]))
    ).json() == first
    assert (
        await client.post(url + "/accept", json=body | {"reason": "另一理由"})
    ).status_code == 409
    assert (await client.get(url, params={"revision": 2})).status_code == 404
    before[0] += 1
    assert await records(db) == before
    with pytest.raises(DBAPIError, match="cannot discard reading acceptance evidence"):
        await migrate("downgrade")
    epoch = await sql(db, "SELECT session_epoch FROM auth_user")
    await sql(db, "UPDATE auth_user SET active=false")
    reenabled = await sql(
        db, "UPDATE auth_user SET active=true RETURNING session_epoch"
    )
    assert isinstance(epoch, int) and isinstance(reenabled, int) and reenabled > epoch
    assert (
        await client.get(ROOT + "/decisions/" + str(body["operation"]))
    ).status_code == 404
    assert (await client.post(url + "/accept", json=body)).status_code == 404
    assert await records(db) == before


@pytest.mark.parametrize(
    "change",
    [
        "reassign",
        "revoke",
        "disable",
        "remove",
        "value",
        "raw",
        "pair",
        "rule",
        "receipt",
    ],
)
async def test_acceptance_does_not_survive_changed_evidence(
    db, world, editor, monkeypatch, change
):
    old, new = await corrected_upload(db, world)
    client, url = await reviewer(editor, db, monkeypatch)
    item = (await client.get(url, params={"revision": 2})).json()
    body = dict(
        operation=str(uuid4()),
        revision=2,
        source=str(old.operation),
        candidate=str(new.operation),
        field="table",
        location="表格第 2 版",
        reason="逐项核对",
        snapshot=item["snapshot"],
    )
    statement = {
        "reassign": "UPDATE data_case SET assignee=NULL,"
        "assigned_epoch=NULL,revision=revision+1",
        "revoke": "UPDATE user_data_use SET withdrawn_at=now()",
        "disable": "UPDATE user_data_item SET disabled_at=now()",
        "remove": "UPDATE approved_reading SET current=false",
        "value": "UPDATE user_data_fact SET value=value+1 WHERE code='IS.REVENUE'",
        "pair": "UPDATE user_data_fact_raw SET value=value+1 WHERE ordinal=0",
        "raw": "UPDATE user_data_fact_raw SET value=value+1 WHERE ordinal=0",
        "rule": "UPDATE reading_attempt SET rule='other' "
        "WHERE rendition_id IS NOT NULL",
        "receipt": "UPDATE user_data_rendition SET detail=detail-'quality' "
        "WHERE status='ready'",
    }[change]
    await sql(db, statement)
    if change == "pair":
        await sql(
            db,
            "UPDATE user_data_fact SET value=value+10000 "
            "WHERE code='IS.REVENUE' AND period_end='2025-12-31'",
        )
        refreshed = (await client.get(url, params={"revision": 2})).json()
        assert refreshed["snapshot"] != item["snapshot"]
        assert refreshed["candidate"]["verified"]
    if change in ("raw", "value"):
        refreshed = await client.get(url, params={"revision": 2})
        assert refreshed.json()["candidate"]["verified"] is False
    before = await records(db)
    result = await client.post(url + "/accept", json=body)
    assert result.status_code in (404, 409), result.text
    assert await records(db) == before
    assert await sql(db, "SELECT count(*) FROM data_case WHERE closed_at IS NULL") == 1
    assert (
        await sql(
            db, "SELECT count(*) FROM data_case_event WHERE inspection IS NOT NULL"
        )
        == 0
    )
