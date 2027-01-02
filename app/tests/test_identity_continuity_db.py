"""Prove continuity from independent evidence, without inferring it from a name."""

from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_identity_corrections_db import setup_case
from test_library_web_http import api as api
from test_object_assertions_db import another_edition, decide_both, dispatch, prepare
from test_object_identities_db import (
    IDENTITIES,
    accept,
    amend,
    choice,
    compare,
    drain,
    load,
)
from test_object_web_db import RECORDS, RELATIONS
from test_user_resolution_db import world as world


async def setup(editor, api, db, world, monkeypatch):
    user, writer, reviewer, key, claim, source = await setup_case(
        api, editor, db, world, monkeypatch
    )
    c, actor = editor
    edge = await decide_both(c, actor, reviewer, source, claim)
    await dispatch(db, edge)
    prepare(actor, "writer")
    await another_edition(world, db)
    (item,) = [
        it
        for it in (await load(c, {"status": "pending"}))["items"]
        if it["entity"] == "instrument"
    ]
    return user, writer, reviewer, key, claim["statement"], item["candidate"]


async def test_change_code_keeps_old_period_and_links_on_the_same_identity(
    editor, api, db, world, monkeypatch, registry
):
    user, writer, reviewer, key, claim, second = await setup(
        editor, api, db, world, monkeypatch
    )
    c, actor = editor
    identity = claim["subject"]
    case = await compare(c, second)
    assert "impact" not in case and not case["references"] and case["matched"] is None
    preview = await compare(c, second, identity=identity)
    assert "impact" in preview and preview["digest"] != case["digest"]
    plan = preview["impact"]
    assert plan["kind"] == "attach" and plan["current"]["identity"] == identity
    assert (
        plan["current"]["identifier"] == "600519.SH"
        and case["identifier"] == "600888.SH"
    )
    (link,) = plan["links"]
    assert link["target"] == claim["target"]
    start = "2026-01-01T00:00:00+08:00"
    body = amend(writer, preview, label="新名", since=start)
    await accept(c, body)
    prepare(actor, "reviewer")
    pending = await compare(c, second)
    assert pending["impact"] == plan
    decision = choice(reviewer, pending, "approve")
    ack = await accept(c, decision)
    assert ack["identity"] == identity and await accept(c, decision) == ack
    await drain(db)
    existing = await compare(c, key)
    assert existing["impact"]["kind"] == "correct"
    assert existing["impact"]["names"][0]["operation"] == ack["operation"]
    assert set(existing["impact"]["references"]) == {
        body["operation"],
        ack["operation"],
    }
    url = RECORDS + "/" + identity
    old = (await user.get(url, params={"at": "2025-12-31T23:59:59+08:00"})).json()
    now = (await user.get(url, params={"at": start})).json()
    assert old["identifier"] == "600519.SH" and now["identifier"] == "600888.SH"
    assert old["label"] == "同名" and now["label"] == "新名"
    assert old["identity"] == now["identity"] == identity
    assert {n["identifier"] for n in now["names"]} == {"600519.SH", "600888.SH"}
    for query in ("600519.SH", "新名", "600888.SH"):
        (found,) = (
            await user.get(RECORDS, params=dict(q=query, entity="instrument"))
        ).json()["items"]
        assert found["identity"] == identity
    (entry,) = (await user.get(RELATIONS, params={"identity": identity})).json()[
        "items"
    ]
    assert (
        entry["assertion"] == link["assertion"]
        and entry["subject_name"]["label"] == "新名"
    )
    assert await sql(db, "SELECT count(*) FROM graph_identity") == 2


async def effects(db):
    return await sql(
        db,
        """SELECT ARRAY[
        (SELECT count(*) FROM graph_operation),
        (SELECT count(*) FROM graph_identity),
        (SELECT count(*) FROM graph_identity_event),
        (SELECT count(*) FROM outbox_message),
        (SELECT count(*) FROM user_data_read),
        (SELECT count(*) FROM user_data_run_grant),
        (SELECT count(*) FROM organization_work)]""",
    )


async def test_only_live_matching_type_and_current_preview_can_be_used(
    editor, api, db, world, monkeypatch, registry
):
    _, writer, reviewer, key, claim, second = await setup(
        editor, api, db, world, monkeypatch
    )
    c, actor = editor
    before = await effects(db)
    url = IDENTITIES + "/" + second
    for identity in (claim["target"], str(uuid4())):
        assert (await c.get(url, params={"identity": identity})).status_code == 404
    assert (
        await c.get(IDENTITIES + "/" + key, params={"identity": claim["subject"]})
    ).status_code == 409
    case = await compare(c, second)
    preview = await compare(c, second, identity=claim["subject"])
    op = preview["impact"]["current"]["operation"]
    proposal = amend(writer, preview)
    for attempt in (
        choice(writer, case, basis=op),
        choice(writer, preview, basis=op),
        dict(proposal, impact="4" * 64),
        dict(proposal, claim=dict(proposal["claim"], basis=uuid4().hex)),
        dict(proposal, digest=case["digest"]),
    ):
        assert (await c.post(IDENTITIES, json=attempt)).status_code == 409
    assert (
        await c.post(IDENTITIES, json=dict(proposal, identity=claim["subject"]))
    ).status_code == 422
    assert await effects(db) == before
    await accept(c, proposal)
    pending = await compare(c, second)
    assert (
        await c.post(IDENTITIES, json=choice(writer, pending, "approve"))
    ).status_code == 403
    assert (
        await c.post(IDENTITIES, json=choice(writer, pending, "withdraw"))
    ).status_code == 409
    prepare(actor, "reviewer")
    approve = choice(reviewer, pending, "approve")
    await accept(c, choice(reviewer, await compare(c, key), "withdraw"))
    before = await effects(db)
    stale = await compare(c, second)
    assert "impact" not in stale and stale["status"] == "submitted"
    for body in (approve, choice(reviewer, stale, "approve")):
        assert (await c.post(IDENTITIES, json=body)).status_code == 409
    assert (await c.get(url, params=dict(identity=claim["subject"]))).status_code == 409
    assert await effects(db) == before
    await accept(c, choice(reviewer, stale, "return"))
    assert (await c.get(url, params=dict(identity=claim["subject"]))).status_code == 404
    assert (await compare(c, second))["status"] == "returned"
