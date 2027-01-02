"""Graph relations are a decision about two authorized objects, not a text match."""

import asyncio
from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_identities_db import publish
from test_object_web_db import RECORDS
from test_organization_db import act
from test_organized_objects_db import attach, ready
from test_personal_objects_db import PERSONAL, TERM, board, decide, submit
from test_user_resolution_db import world as world
from web_transfer import upload_entry

from app.domain.public_access import PublicGate
from app.interfaces.endpoints import object_web


def enable(monkeypatch):
    monkeypatch.setattr(
        object_web,
        "public_gate",
        lambda _: PublicGate(qualification="listed", qualified=frozenset({"alice"})),
    )


def focus(work, position=3):
    return dict(
        material=work["material"],
        version=work["version"],
        work=work["id"],
        position=position,
    )


async def name(client, entity, label="同名"):
    source = await upload_entry(client, name="anchor.csv")
    page = await board(client, material=source["material"]["material_id"], version=1)
    body = attach(page)
    saved = await submit(client, dict(body, entity=entity, label=label))
    return dict(domain=None, identity=saved["operation"], authority=saved["operation"])


def connection(row, rule, a, b, **changes):
    return (
        decide(
            row,
            "connect",
            domain="registry",
            rule=rule,
            source=a,
            target=b,
            term=TERM,
            predicate="issued_by",
            reason="原行与对象分别核对",
        )
        | changes
    )


async def test_only_person_can_confirm_directed_relation(
    api, db, monkeypatch, editor, registry
):
    client, state, _ = api
    enable(monkeypatch)
    work = await ready(db, api, monkeypatch)
    route = focus(work)
    (row,) = (await board(client, **route))["items"]
    assert row["state"] == "pending" and row["clue"]["value"] == "has"
    assert row["clue"]["citation"]["pair"] == dict(left="A", right="price")
    assert (await client.get(PERSONAL + "/predicates")).json() == []
    await submit(client, attach(row, reason="一个对象"), 422)
    _, _, rule = await publish(editor, db)
    (option,) = (await client.get(PERSONAL + "/predicates")).json()
    assert option["rule"] == rule and option["predicate"] == "issued_by"
    assert option["source"] == "instrument" and option["target"] == "issuer"
    a = await name(client, "证券", "证券一")
    b = await name(client, "issuer", "机构二")
    for side, needed in [("source", a), ("target", b)]:
        params = dict(rule=rule, predicate="issued_by", side=side)
        (pick,) = (await client.get(PERSONAL + "/objects", params=params)).json()[
            "items"
        ]
        assert pick["identity"] == needed["identity"]
    assert (
        await client.get(PERSONAL + "/objects", params=dict(side="source"))
    ).status_code == 404
    before = await sql(db, "SELECT count(*) FROM outbox_message")
    original = (await client.get(RECORDS)).json()
    cmd = connection(row, rule, a, b)
    for bad in (
        dict(source=b, target=a),
        dict(rule=str(uuid4())),
        dict(predicate="missing"),
        dict(term=dict(TERM, since="2025-01-01T00:00:00Z")),
    ):
        await submit(client, cmd | bad, 409)
    await submit(client, dict(cmd, target=dict(b, authority=str(uuid4()))), 404)
    await submit(client, dict(cmd, reason=" "), 422)
    assert not await sql(
        db, "SELECT count(*) FROM graph_personal_event WHERE action='connect'"
    )
    first, repeat = await asyncio.gather(submit(client, cmd), submit(client, cmd))
    assert first == repeat and first["revision"] == 1
    await submit(client, dict(cmd, reason="same operation"), 409)
    (entry,) = (await board(client, **route))["items"]
    assert entry["target"]["identity"] == b["identity"]
    edge = entry["connection"]
    assert (
        edge["origin"]["identity"] == a["identity"] and edge["predicate"] == "issued_by"
    )
    assert entry["state"] == "linked" and entry["reason"] == cmd["reason"]
    for key in (a, b):
        assert (
            entry
            in (await board(client, identity=key["identity"], at=TERM["since"]))[
                "items"
            ]
        )
        assert (
            entry
            not in (
                await board(client, identity=key["identity"], at="2026-01-01T00:00:00Z")
            )["items"]
        )
    assert (await client.get(RECORDS)).json() == original
    state["user"] = "bob"
    assert not (await board(client))["items"]
    assert (await client.get(PERSONAL, params=route)).status_code == 404
    assert (
        await client.get(f"{PERSONAL}/operations/{first['operation']}")
    ).status_code == 404
    assert not (await client.get(PERSONAL + "/predicates")).json()
    state["user"] = "alice"
    assert await sql(db, "SELECT count(*) FROM outbox_message") == before
    assert not await sql(db, "SELECT count(*) FROM graph_verdict")
    await refuses_downgrade(db, "0098", "retain personal object relations")
    await act(client, dict(action="withdraw", operation=str(uuid4()), work=work["id"]))
    await submit(client, connection(entry, rule, a, b), 409)
    assert not any(x.get("connection") for x in (await board(client))["items"])
    assert (
        await client.get(f"{PERSONAL}/operations/{first['operation']}")
    ).json() == first


async def test_exclusive_periods_are_checked_across_authorized_editions(
    api, db, monkeypatch, editor, registry
):
    from intake_support import place_file
    from test_index_reader_db import deliver_text
    from test_object_rules_db import change, command, post

    client, _, services = api
    enable(monkeypatch)
    first = await ready(db, api, monkeypatch)
    data = b"price A\nprice C"
    sheet, version = await place_file(
        db, services.library, "alice", "second.txt", data, process=True
    )
    await deliver_text(services, data)
    second = await ready(
        db,
        api,
        monkeypatch,
        selection=dict(
            material=str(sheet.id), version=1, original=version.sha256, first=1, last=1
        ),
    )
    _, reviewer, rule = await publish(editor, db)
    a = await name(client, "证券", "起点")
    b = await name(client, "issuer", "同名")
    c = await name(client, "发行主体", "同名")

    async def one(work):
        (row,) = (await board(client, **focus(work)))["items"]
        return row

    since = "2026-04-01T00:00:00+08:00"
    await submit(
        client,
        connection(
            await one(first), rule, a, b, term=dict(TERM, until=since, ending="known")
        ),
    )
    await submit(
        client, connection(await one(second), rule, a, c, term=dict(TERM, since=since))
    )
    prior, current = await one(first), await one(second)
    assert prior["state"] == current["state"] == "linked"
    at = (await board(client, identity=a["identity"], at=since))["items"]
    assert [i for i in at if i.get("connection")] == [current]
    assert prior["target"]["identity"] != current["target"]["identity"]
    await submit(client, connection(current, rule, a, c))
    await submit(client, connection(current, rule, a, b), 409)
    assert (await one(first))["state"] == (await one(second))["state"] == "conflict"
    at = (await board(client, identity=a["identity"], at=since))["items"]
    assert [i["state"] for i in at if i.get("connection")] == ["linked"]
    waiting = await board(client, pending=True)
    assert sum(r["state"] == "conflict" for r in waiting["items"]) == 2
    await act(
        client, dict(action="withdraw", operation=str(uuid4()), work=second["id"])
    )
    kept = await one(first)
    assert kept == prior
    admin, _ = editor
    await post(admin, await command(admin, change(reviewer, 2, "retire")))
    assert not (await client.get(PERSONAL + "/predicates")).json()
    assert (await one(first)) == prior
    await submit(client, connection(prior, rule, a, b), 409)
    await submit(client, decide(prior, "unlink", reason="已核原期限"))
    assert (await one(first))["state"] == "removed"
    assert not await sql(db, "SELECT count(*) FROM graph_verdict")
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2


async def test_personal_counterpart_cannot_change_a_public_graph_or_survive_lost_rights(
    api, db, monkeypatch, editor, registry, world
):
    from disposal_support import restrict
    from test_object_assertions_db import decide_both, dispatch, graph
    from test_object_web_db import RELATIONS

    client, state, services = api
    enable(monkeypatch)
    work = await ready(db, api, monkeypatch)
    route = focus(work)
    person = await name(client, "发行主体", "私人发行人")
    (own,) = (await board(client, identity=person["identity"]))["items"]
    _, reviewer, claim, source = await graph(editor, db, world, monkeypatch)
    admin, actor = editor
    confirmed = await decide_both(admin, actor, reviewer, source, claim)
    await dispatch(db, confirmed)
    monkeypatch.setattr(
        object_web,
        "public_gate",
        lambda _: PublicGate(
            qualification="listed", qualified=frozenset({"alice", "bob"})
        ),
    )
    rule = claim["statement"]["rule"]
    cards = (await client.get(RECORDS)).json()
    query = dict(identity=claim["statement"]["subject"])
    results = (await client.get(RELATIONS, params=query)).json()
    assert len(results["items"]) == 1
    choices = await client.get(
        PERSONAL + "/objects",
        params=dict(rule=rule, predicate="issued_by", side="source"),
    )
    (public,) = choices.json()["items"]
    a = {k: public[k] for k in person}
    (row,) = (await board(client, **route))["items"]
    await submit(client, connection(row, rule, a, person))
    (mixed,) = (await board(client, **route))["items"]
    assert (
        mixed["state"] == "conflict"
        and mixed["target"]["identity"] == person["identity"]
    )
    for user in ("alice", "bob"):
        state["user"] = user
        assert (await client.get(RECORDS)).json() == cards
        assert (await client.get(RELATIONS, params=query)).json() == results
    assert not (await board(client, **query))["items"]
    assert not (
        await client.get(PERSONAL + "/objects", params={"q": "私人发行人"})
    ).json()["items"]
    state["user"] = "alice"
    await restrict(db, services.library, own["sheet"]["material"])
    (hidden,) = (await board(client, **route))["items"]
    assert hidden["state"] == "changed" and "私人发行人" not in str(hidden)
    assert not hidden.get("connection") and not hidden["target"]
    await submit(client, connection(mixed, rule, a, person), 409)
    assert (await client.get(RELATIONS, params=query)).json() == results
    assert (await client.get(RECORDS)).json() == cards
