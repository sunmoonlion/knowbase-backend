"""Personal graph evidence from an authorized organization is never an approval."""

import asyncio
from uuid import uuid4

from intake_support import place_file
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_organization_db import (
    act,
    due,
    latest,
    organization_answer,
    pump,
    read,
    start_manual,
)
from test_personal_objects_db import PERSONAL, board, decide, link, submit
from web_transfer import upload_entry

from app.infrastructure.repositories import organization_actions


async def ready(db, api, monkeypatch, **kwargs):
    client, _, _ = api
    order, task, request = await start_manual(db, api, monkeypatch, **kwargs)
    await read(client, request)
    organization_answer(monkeypatch, order, task)
    await due(db, order.operation_id)
    await pump(db)
    return await latest(client, str(order.operation_id))


def attach(row, **kwargs):
    return decide(
        row,
        "create",
        label="A",
        entity="机构",
        role="mentions",
        term=dict(since="2026-01-01T00:00:00Z", precision="day", ending="unknown"),
        **kwargs,
    )


async def test_exact_line_must_be_confirmed_then_disappear_when_release_ends(
    api,
    db,
    monkeypatch,
):
    client, state, _ = api
    work = await ready(db, api, monkeypatch)
    assert work["current"] and work["read_id"]
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    route = dict(
        material=work["material"], version=work["version"], work=work["id"], position=1
    )
    (row,) = (await board(client, **route))["items"]
    assert row["state"] == "pending" and row["clue"]["value"] == "A"
    assert row["target"] is None
    quote = row["clue"]["citation"]
    assert quote["reading"] == work["pin"]["reading"] and quote["line"] == 1
    assert quote["text"] == "price A" and quote["read"] == work["read_id"]
    assert quote["work"] == work["id"] and quote["position"] == 1
    await submit(client, attach(row), 422)
    cmd = attach(row, reason="名称见首行")
    await submit(client, dict(cmd, position=0, work=work["id"]), 422)
    state["user"] = "bob"
    assert (await client.get(PERSONAL, params=route)).status_code == 404
    await submit(client, cmd, 404)
    state["user"] = "alice"
    saved, repeat = await asyncio.gather(submit(client, cmd), submit(client, cmd))
    assert saved == repeat
    await refuses_downgrade(db, "0097", "retain organized evidence decisions")
    await submit(client, dict(cmd, reason="changed"), 409)
    (entry,) = (await board(client, **route))["items"]
    assert entry["reason"] == cmd["reason"]
    assert entry["state"] == "linked" and entry["candidate"] == row["candidate"]
    assert (await latest(client, work["id"]))["decisions"] == []
    await act(client, dict(action="withdraw", operation=str(uuid4()), work=work["id"]))
    assert (await client.get(PERSONAL, params=route)).status_code == 404
    await submit(client, attach(entry, reason="撤回后"), 409)
    assert (
        await client.get(f"{PERSONAL}/operations/{saved['operation']}")
    ).json() == saved
    assert not (await client.get(PERSONAL + "/objects")).json()["items"]
    data = await board(client)
    assert not any(r["target"] for r in data["items"])
    assert "price A" not in str(data) and cmd["reason"] not in str(data)
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1
    assert await sql(db, "SELECT count(*) FROM organization_work") == 1
    (stale,) = data["items"]
    assert stale["state"] == "changed"
    released = await submit(client, decide(stale, "unlink"))
    assert (
        await client.get(f"{PERSONAL}/operations/{released['operation']}")
    ).json() == released
    await submit(client, dict(attach(stale, reason="沿旧候选建档"), expected=2), 409)
    assert not (await board(client))["items"]
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 2


async def test_edit_only_invalidates_its_own_evidence_and_dependent_names(
    api, db, monkeypatch
):
    client, _, services = api
    work = await ready(db, api, monkeypatch)
    route = dict(material=work["material"], version=1, work=work["id"], position=1)
    for pos in (0, 2):
        assert (
            await client.get(PERSONAL, params=dict(route, position=pos))
        ).status_code == 404
    (row,) = (await board(client, **route))["items"]
    await submit(client, attach(row, reason="标识待核"))
    (entry,) = (await board(client, **route))["items"]
    target = entry["target"]
    another = await upload_entry(client, "another.csv")
    other = dict(material=another["material"]["material_id"], version=1)
    body = decide(await board(client, **other), "link", **link(target))
    await submit(client, body)
    assert len((await board(client, identity=target["identity"]))["items"]) == 2
    await act(
        client,
        dict(
            action="edit",
            operation=str(uuid4()),
            work=work["id"],
            position=1,
            revision=0,
            replacement=dict(kind="entity", line=1, value="Issuer A"),
        ),
    )
    await submit(client, attach(entry, reason="上次候选"), 409)
    (updated,) = (await board(client, **route))["items"]
    assert updated["state"] == "pending" and updated["candidate"] != row["candidate"]
    assert (
        updated["clue"]["value"] == "Issuer A"
        and updated["clue"]["citation"]["line"] == 1
    )
    assert not (await board(client, identity=target["identity"]))["items"]
    assert not (await client.get(PERSONAL + "/objects", params={"q": "A"})).json()[
        "items"
    ]
    (stale,) = (await board(client, **other))["items"]
    assert stale["state"] == "changed" and not stale["target"]
    await submit(client, decide(stale, "link", **link(target)), 409)
    await submit(client, dict(body, operation=str(uuid4())), 404)
    await place_file(
        db,
        services.library,
        "alice",
        "document.txt",
        b"other",
        base=(work["material"], 1),
    )
    assert (await client.get(PERSONAL, params=route)).status_code == 404
    await submit(client, attach(updated, reason="已换版"), 409)
    assert "price A" not in str(await board(client))
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 2


async def test_discard_during_review_closes_queued_confirmation(api, db, monkeypatch):
    client, _, _ = api
    work = await ready(db, api, monkeypatch)
    (entry,) = (
        r
        for r in (await board(client, pending=True))["items"]
        if r["clue"]["field"] == "entity"
    )
    count = await sql(db, "SELECT count(*) FROM outbox_message")
    entered = asyncio.Event()
    resume = asyncio.Event()
    change = organization_actions._change

    async def pause(*args, **kwargs):
        result = await change(*args, **kwargs)
        entered.set()
        await resume.wait()
        return result

    monkeypatch.setattr(organization_actions, "_change", pause)
    async with asyncio.timeout(10):
        task = asyncio.create_task(
            act(
                client,
                dict(
                    action="discard",
                    operation=str(uuid4()),
                    work=work["id"],
                    position=1,
                    revision=0,
                ),
            )
        )
        await entered.wait()
        confirm = asyncio.create_task(
            client.post(PERSONAL, json=attach(entry, reason="仍在核对"))
        )
        await asyncio.sleep(0)
        resume.set()
        await task
        assert (await confirm).status_code == 409
    (remaining,) = (await board(client))["items"]
    assert remaining["clue"]["field"] == "relation" and remaining["revision"] == 0
    assert await sql(db, "SELECT count(*) FROM outbox_message") == count
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    assert not await sql(db, "SELECT count(*) FROM graph_operation")
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1


async def test_other_excerpt_cannot_supply_a_matching_line(api, db, monkeypatch):
    client, _, _ = api
    work = await ready(db, api, monkeypatch)
    (entry,) = (
        r
        for r in (await board(client, pending=True))["items"]
        if r["clue"]["field"] == "entity"
    )
    await sql(
        db,
        """
       UPDATE user_data_read SET reading=jsonb_set(reading,'{last}','2')
          WHERE id=:ref RETURNING id
    """,
        ref=work["read_id"],
    )
    assert not (await board(client))["items"]
    assert not (await latest(client, work["id"]))["evidence"]
    await submit(client, attach(entry, reason="片段范围已变"), 409)
    await act(
        client,
        dict(
            action="adopt",
            work=work["id"],
            position=1,
            operation=str(uuid4()),
            revision=0,
        ),
        409,
    )
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    assert not await sql(
        db, "SELECT count(*) FROM organization_action WHERE position IS NOT NULL"
    )
    await act(client, dict(action="withdraw", work=work["id"], operation=str(uuid4())))
