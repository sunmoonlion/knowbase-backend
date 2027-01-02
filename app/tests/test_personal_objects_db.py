"""Personal graph decisions may only use live, personally held evidence."""

import asyncio
from datetime import date
from uuid import uuid4

from disposal_support import restrict
from intake_support import place_file
from original_sample import report_origin
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_assertions_db import graph
from test_object_identities_db import accept, choice, compare, file_case
from test_object_web_db import RECORDS, ROOT, use_library
from test_user_data import CSV
from test_user_resolution_db import world as world
from web_transfer import upload_entry

from app.domain.user_library import Description

PERSONAL = ROOT + "/personal"


async def board(client, **params):
    response = await client.get(PERSONAL, params=params)
    assert response.status_code == 200, response.text[:240]
    assert "no-store" in response.headers["cache-control"]
    return response.json()


async def test_no_implicit_personal_graph_or_foreign_evidence(
    api, db, world, monkeypatch
):
    client, state = use_library(api, world, monkeypatch)
    blank = await board(client)
    assert not blank["items"] and blank["next_cursor"] is None
    assert (await client.post(PERSONAL, json={"owner": "bob"})).status_code == 422
    assert (await client.get(f"{PERSONAL}/operations/{uuid4()}")).status_code == 404
    source = await upload_entry(client)
    pin = dict(material=source["material"]["material_id"], version=1)
    assert (await board(client, **pin))["items"] == []
    state["user"] = "bob"
    assert (await client.get(PERSONAL, params=pin)).status_code == 404
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


TERM = dict(since="2026-03-01T00:00:00+08:00", ending="ongoing", precision="day")


def decide(row, action, **args):
    sheet = row["sheet"]
    return dict(
        operation=str(uuid4()),
        material=sheet["material"],
        version=sheet["version"],
        candidate=row.get("candidate"),
        action=action,
        expected=row.get("revision", 0),
        digest=row.get("digest", sheet["digest"]),
        **args,
    )


def link(obj):
    return dict(
        target={k: obj[k] for k in ("authority", "domain", "identity")},
        role="about",
        term=TERM if obj["domain"] else dict(TERM, since="2026-03-01T00:00:00Z"),
    )


async def submit(client, body, status=200):
    result = await client.post(PERSONAL, json=body)
    assert result.status_code == status, result.text[:250]
    return result.json()


async def test_own_change_history_pins_and_concurrent_decisions(
    api, db, world, monkeypatch
):
    client, state = use_library(api, world, monkeypatch)
    source = await upload_entry(client, "my-report.csv")
    material = source["material"]["material_id"]
    pin = dict(material=material, version=1)
    blank = await board(client, **pin)
    before = await sql(db, "SELECT count(*) FROM outbox_message")
    body = decide(
        blank,
        "create",
        role="about",
        term=dict(TERM, since="2026-03-01T00:00:00Z"),
        label="远山",
        entity="机构",
    )
    created, repeat = await asyncio.gather(*(submit(client, body) for _ in range(2)))
    assert repeat == created and created["revision"] == 1
    await submit(client, dict(body, label="另一家"), 409)
    await submit(client, dict(body, owner="alice"), 422)
    history = f"{PERSONAL}/operations/{body['operation']}"
    assert (await client.get(history)).json() == created
    (row,) = (await board(client, **pin))["items"]
    assert row["state"] == "linked" and row["target"]["label"] == "远山"
    assert row["target"]["domain"] is None and row["clue"]["field"] == "title"
    assert (await board(client, identity=created["operation"]))["items"] == [row]
    assert not (await board(client, at="2026-02-02T00:00:00Z"))["items"]
    state["user"] = "bob"
    assert (await client.get(history)).status_code == 404
    assert not (await client.get(PERSONAL + "/objects")).json()["items"]
    await submit(client, decide(row, "unlink"), 404)
    state["user"] = "alice"
    results = await asyncio.gather(
        *(client.post(PERSONAL, json=decide(row, "unlink")) for _ in range(2))
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    (removed,) = (await board(client, **pin))["items"]
    assert removed["state"] == "removed" and removed["revision"] == 2
    assert removed["target"] is None
    assert (await client.get(history)).json() == created
    await submit(client, decide(removed, "link", **link(row["target"])))
    (again,) = (await board(client, **pin))["items"]
    assert again["revision"] == 3 and again["target"] == row["target"]
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 3
    assert await sql(db, "SELECT count(*) FROM outbox_message") == before
    assert not await sql(db, "SELECT count(*) FROM graph_operation")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")
    await refuses_downgrade(db, "0096", "retain personal evidence decisions")
    await restrict(db, world.lib, material)
    assert not (await board(client))["items"]
    assert not (await client.get(PERSONAL + "/objects")).json()["items"]
    await submit(client, decide(again, "unlink"), 404)
    assert (await client.get(history)).json() == created
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 3


async def test_same_name_and_ambiguous_code_need_independent_decisions(
    editor, db, world, monkeypatch, api, registry
):
    client, state = use_library(api, world, monkeypatch)
    await graph(editor, db, world, monkeypatch)
    public = (await client.get(RECORDS)).json()
    material, _ = await world.report("alice", 2025, show=False)
    pin = dict(material=material.id, version=1)
    pending = await board(client, pending=True, **pin)
    a, b = pending["items"]
    assert (
        a["clue"]["suggestion"]["label"] == b["clue"]["suggestion"]["label"] == "同名"
    )
    assert a["clue"]["suggestion"]["entity"] != b["clue"]["suggestion"]["entity"]
    assert not a["target"] and not b["target"]
    originals = (await client.get(PERSONAL + "/objects", params={"q": "同名"})).json()
    assert len(originals["items"]) == 2
    await submit(client, decide(a, "exclude"))
    assert (await board(client, pending=True))["items"] == [b]
    await submit(client, decide(b, "defer"))
    (later,) = (await board(client, pending=True))["items"]
    assert later["candidate"] == b["candidate"] and later["revision"] == 1
    await submit(client, decide(b, "link", **link(b["clue"]["suggestion"])), 409)
    body = decide(later, "link", **link(later["clue"]["suggestion"]))
    await submit(client, dict(body, digest="0" * 64), 409)
    await submit(
        client, dict(body, target=dict(body["target"], authority=str(uuid4()))), 404
    )
    await submit(client, body)
    assert not (await board(client, pending=True))["items"]
    shown = (await board(client))["items"]
    assert [r["state"] for r in shown] == ["excluded", "linked"]
    assert (await client.get(RECORDS)).json() == public
    state["user"] = "bob"
    assert not (await board(client))["items"]
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 3


async def test_clear_approved_identifier_is_time_and_version_specific(
    editor, db, world, monkeypatch, api, registry
):
    client, _ = use_library(api, world, monkeypatch)
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key)))
    actor.subject = "reviewer"
    approved = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    material, _ = await world.report("alice", 2025, show=False)
    await world.report("alice", 2022, show=False)
    pin = dict(material=material.id, version=1)
    (auto,) = (await board(client, **pin))["items"]
    assert (
        auto["state"] == "automatic"
        and auto["target"]["identity"] == approved["identity"]
    ), auto
    assert auto["term"]["ending"] == "known"
    assert len((await board(client, pending=True))["items"]) == 1
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    await submit(client, decide(auto, "unlink"))
    assert (await board(client, **pin))["items"][0]["state"] == "removed"
    assert not (await board(client, identity=approved["identity"]))["items"]
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 1


async def test_bought_and_collected_clues_use_their_own_right_and_original(
    editor, db, world, monkeypatch, api, registry
):
    client, state = use_library(api, world, monkeypatch)
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key)))
    actor.subject = "reviewer"
    approved = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    material, _ = await place_file(
        db,
        world.lib,
        "bob",
        "seller.csv",
        CSV + b"sale",
        license_="sale",
        attest=True,
        confirm=True,
        description=Description(
            subject="600519.SH",
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=date(2026, 3, 28),
        ),
    )
    first = await world.lib.purchase("bob", material.id, "alice", "trial-sale-1")
    second = await world.lib.purchase("bob", material.id, "alice", "trial-sale-2")
    issued = await world.lib.deliver_collected(
        "knowfeed",
        "channel",
        "direct",
        "collection.csv",
        CSV + b"collect",
        [
            dict(
                subject="alice",
                item_ref="direct-1",
                prefill=dict(
                    subject="600519.SH",
                    doc_type="annual_report",
                    period_start="2025-01-01",
                    period_end="2025-12-31",
                    disclosed_on="2026-03-28",
                ),
            )
        ],
        origin=report_origin(handoff=uuid4()),
    )
    rows = (await board(client, identity=approved["identity"]))["items"]
    assert len(rows) == 2 and all(r["state"] == "automatic" for r in rows), rows
    collected = next(
        r for r in rows if r["sheet"]["material"] == issued[0]["material_id"]
    )
    assert collected["clue"]["field"] == "issuer"
    bought = next(r for r in rows if r["sheet"]["material"] == material.id)
    assert bought["sheet"]["holding"] in (first.id, second.id)
    stale = decide(bought, "unlink")
    for number, holding in enumerate((first, second)):
        await sql(
            db,
            "UPDATE user_data_holding SET revoked_versions=ARRAY[1] WHERE id=:key",
            key=holding.id,
        )
        current = (await board(client, identity=approved["identity"]))["items"]
        assert len(current) == 2 - number
    await submit(client, stale, 404)
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    state["user"] = "bob"
    assert (
        await client.get(
            PERSONAL, params={"material": issued[0]["material_id"], "version": 1}
        )
    ).status_code == 404
    state["user"] = "alice"
    await sql(
        db,
        "UPDATE user_data_holding SET revoked_versions=ARRAY[1] "
        "WHERE subject='public:disclosure'",
    )
    assert not (await board(client, identity=approved["identity"]))["items"]
    await submit(client, decide(collected, "unlink"), 409)
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


async def test_creating_from_the_unmatched_token_does_not_replace_its_own_evidence(
    api,
    db,
    world,
    monkeypatch,
):
    client, _ = use_library(api, world, monkeypatch)
    item, _ = await world.report("alice", 2025, show=False)
    pin = dict(material=item.id, version=1)
    (pending,) = (await board(client, **pin))["items"]
    term = dict(TERM, since="2026-03-01T00:00:00Z")
    created = await submit(
        client,
        decide(
            pending,
            "create",
            label=pending["clue"]["value"],
            entity="发行方",
            term=term,
            role="source",
        ),
    )
    (first,) = (await board(client, **pin))["items"]
    assert first["state"] == "linked" and first["candidate"] == pending["candidate"]
    assert first["target"]["identity"] == created["operation"]
    second, _ = await world.report("alice", 2024, show=False)
    other = dict(material=second.id, version=1)
    (matches,) = (await board(client, **other))["items"]
    assert (
        matches["state"] == "pending"
        and matches["clue"]["suggestion"] == first["target"]
    )
    await submit(client, decide(matches, "link", **link(first["target"])))
    assert len((await board(client, identity=created["operation"]))["items"]) == 2
    await restrict(db, world.lib, item.id)
    assert not (await board(client, identity=created["operation"]))["items"]
    assert not (await client.get(PERSONAL + "/objects")).json()["items"]
    rows = (await board(client, **other))["items"]
    assert all(not row["target"] for row in rows)
    assert any(row["state"] == "changed" for row in rows)
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 2


async def test_personal_decisions_change_the_owner_preview_and_clear_by_edition(
    api,
    db,
    world,
    monkeypatch,
):
    from disposal_support import request_clear
    from test_library_web_http import WEB

    from app.infrastructure.repositories.clearance_steps import advance

    client, _ = use_library(api, world, monkeypatch)
    item, _ = await world.report("alice", 2025, show=False)
    review = f"{WEB}/materials/{item.id}/removal"
    before = (await client.get(review)).json()
    (row,) = (await board(client, material=item.id, version=1))["items"]
    body = decide(
        row,
        "create",
        label="独立标签",
        entity="机构",
        role="about",
        term=dict(TERM, since="2026-03-01T00:00:00Z"),
    )
    await submit(client, body)
    after = (await client.get(review)).json()
    assert before["preview"] != after["preview"]
    blocked = await client.post(
        review, json=dict(operation=str(uuid4()), preview=before["preview"])
    )
    assert blocked.status_code == 409
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 1
    order = await request_clear(db, world, item)
    assert not (await board(client))["items"]
    await advance(db, world.lib.objects, world.lib.now())
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:key", key=order.record)
        == "cleared"
    )
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")
    assert (
        await client.get(f"{PERSONAL}/operations/{body['operation']}")
    ).status_code == 404
    await submit(client, body, 404)
    assert not await sql(db, "SELECT count(*) FROM graph_personal_event")


async def test_new_edition_does_not_move_the_previous_personal_decision(
    api, db, world, monkeypatch
):
    client, _ = use_library(api, world, monkeypatch)
    item, _ = await world.report("alice", 2025, show=False)
    pin = dict(material=item.id, version=1)
    (first,) = (await board(client, **pin))["items"]
    chosen = await submit(client, decide(first, "exclude"))
    await place_file(db, world.lib, "alice", None, CSV + b"new", base=(item.id, 1))
    (prior,) = (await board(client, **pin))["items"]
    assert prior["state"] == "excluded" and prior["last"] == chosen
    (new,) = (await board(client, material=item.id, version=2))["items"]
    assert new["candidate"] != first["candidate"] and new["state"] == "pending"
    assert not new["last"]
    await submit(client, dict(decide(first, "defer"), version=2), 409)
    assert await sql(db, "SELECT count(*) FROM graph_personal_event") == 1
