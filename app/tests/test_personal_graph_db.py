"""A personal graph is projected only from the viewer's currently usable evidence."""

from uuid import uuid4

from disposal_support import restrict
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_identities_db import publish
from test_organized_objects_db import ready
from test_personal_objects_db import PERSONAL, TERM, board, submit
from test_personal_relations_db import connection, enable, focus, name
from test_user_resolution_db import world as world

RECORDS = PERSONAL + "/graph/records"
LINKS = PERSONAL + "/graph/assertions"


async def get(client, path=RECORDS, **params):
    response = await client.get(path, params=params)
    assert response.status_code == 200, response.text[:180]
    assert "no-store" in response.headers["cache-control"]
    return response.json()


async def test_personal_directory_is_not_a_picker_or_a_public_count(
    api, db, monkeypatch
):

    client, state, services = api
    blank = dict(items=[], entities=[], next_cursor=None)
    assert await get(client) == blank
    assert (await client.get(f"{RECORDS}/{uuid4()}")).status_code == 404
    a = await name(client, "药材", "白芍")
    b = await name(client, "方剂", "白芍")
    key = a["identity"]
    c = await name(client, "备注", key)
    listing = await get(client)
    assert listing["entities"] == sorted(["药材", "方剂", "备注"])
    sheets = {
        r["target"]["identity"]: r["sheet"]["updated"]
        for r in (await board(client))["items"]
        if r["target"]
    }
    assert set(sheets) == {key, b["identity"], c["identity"]}
    assert {n["identity"]: n["updated"] for n in listing["items"]} == sheets
    expected = sorted(sorted(sheets), key=sheets.__getitem__, reverse=True)
    assert [n["identity"] for n in listing["items"]] == expected
    anchor = listing["items"][expected.index(key)]
    assert [n["identity"] for n in (await get(client, q=key))["items"]] == [
        key,
        c["identity"],
    ]
    assert len((await get(client, q="白"))["items"]) == 2
    assert (await get(client, q="白", entity="药材"))["items"] == [anchor]
    assert not (await get(client, at="2001-01-01T00:00:00Z"))["items"]
    profile = await get(client, f"{RECORDS}/{key}")
    assert profile == dict(anchor, names=[])
    assert not (await get(client, LINKS, identity=key))["items"]
    from app.infrastructure.repositories import personal_graph

    monkeypatch.setattr(personal_graph, "LIMIT", 1)
    page = await get(client)
    cursor = page["next_cursor"]
    assert (await get(client, cursor=cursor))["items"] == listing["items"][1:2]
    assert (
        await client.get(RECORDS, params=dict(cursor=cursor, q="白"))
    ).status_code == 409
    state["user"] = "bob"
    assert await get(client, q="白") == blank
    assert (await client.get(f"{RECORDS}/{key}")).status_code == 404
    assert not (await get(client, LINKS, identity=key))["items"]
    assert (await client.get(RECORDS, params=dict(cursor=cursor))).status_code == 409
    state["user"] = "alice"
    (row,) = (await board(client, identity=key))["items"]
    await restrict(db, services.library, row["sheet"]["material"])
    assert (await client.get(RECORDS, params=dict(cursor=cursor))).status_code == 409
    assert (await client.get(f"{RECORDS}/{key}")).status_code == 404
    assert "药材" not in (await get(client))["entities"]
    assert await sql(db, "select count(*) from graph_personal_event") == 3
    assert not await sql(db, "select count(*) from user_data_read")


async def test_one_hop_and_exact_evidence_recheck_both_ends(
    api, db, monkeypatch, editor, registry
):
    client, state, services = api
    enable(monkeypatch)
    work = await ready(db, api, monkeypatch)
    _, _, rule = await publish(editor, db)
    a = await name(client, "证券", "同名")
    b = await name(client, "issuer", "同名")
    src, dst = a["identity"], b["identity"]
    (proposal,) = (await board(client, **focus(work)))["items"]
    assert all(n["relations"] == 0 for n in (await get(client))["items"])
    key = proposal["candidate"]
    await submit(client, connection(proposal, rule, a, b))
    (current,) = (await board(client, **focus(work)))["items"]
    query = dict(identity=src, candidate=key, revision=1)
    assert (await board(client, **query))["items"] == [current]
    assert (await client.get(PERSONAL, params=dict(candidate=key))).status_code == 404
    assert (
        await client.get(PERSONAL, params=dict(query, identity=uuid4()))
    ).status_code == 404
    assert (
        await client.get(PERSONAL, params=dict(query, revision=2))
    ).status_code == 404
    assert [n["relations"] for n in (await get(client))["items"]] == [1, 1]
    assert (await get(client, f"{RECORDS}/{src}"))["relations"] == 1
    (link,) = (await get(client, LINKS, identity=src, direction="out"))["items"]
    assert (link["subject"], link["target"], link["assertion"], link["revision"]) == (
        src,
        dst,
        key,
        1,
    )
    assert (
        link["subject_name"]["identifier"] == src
        and link["target_name"]["identifier"] == dst
    )
    assert (
        link["predicate"] == "issued_by" and link["rule"] == rule and "text" not in link
    )
    assert (await get(client, LINKS, identity=dst, direction="in", at=TERM["since"]))[
        "items"
    ] == [link]
    assert not (await get(client, LINKS, identity=src, direction="in"))["items"]
    assert not (await get(client, LINKS, identity=dst, predicate="other"))["items"]
    state["user"] = "bob"
    assert (await client.get(PERSONAL, params=query)).status_code == 404
    assert not (await get(client, LINKS, identity=src))["items"]
    state["user"] = "alice"
    await submit(
        client, connection(current, rule, a, b, term=dict(TERM, ending="unknown"))
    )
    assert (await client.get(PERSONAL, params=query)).status_code == 404
    assert not (await get(client, LINKS, identity=src, at=TERM["since"]))["items"]
    query["revision"] = 2
    (edge,) = (await board(client, **query))["items"]
    assert edge["last"]["revision"] == 2
    (anchor,) = [
        r
        for r in (await board(client, identity=dst))["items"]
        if not r.get("connection")
    ]
    await restrict(db, services.library, anchor["sheet"]["material"])
    assert not (await get(client, LINKS, identity=src))["items"]
    assert (await client.get(PERSONAL, params=query)).status_code == 404
    assert (await get(client, f"{RECORDS}/{src}"))["relations"] == 0
    assert (await client.get(f"{RECORDS}/{dst}")).status_code == 404
    assert await sql(db, "select count(*) from graph_personal_event") == 4
    assert await sql(db, "select count(*) from user_data_read") == 1


async def test_public_names_need_a_personal_link_and_keep_their_own_counts(
    editor, db, world, monkeypatch, api, registry
):
    from test_object_assertions_db import graph
    from test_object_web_db import RECORDS as PUBLIC
    from test_object_web_db import use_library
    from test_personal_objects_db import decide, link

    client, state = use_library(api, world, monkeypatch)
    await graph(editor, db, world, monkeypatch)
    public = await get(client, PUBLIC)
    material, _ = await world.report("alice", 2025, show=False)
    pin = dict(material=material.id, version=1)
    a, b = (await board(client, **pin))["items"]
    assert (await get(client, q="同名"))["items"] == []
    for row in (a, b):
        obj = row["clue"]["suggestion"]
        await submit(client, decide(row, "link", **link(obj)))
        hits = (await get(client, q=obj["identifier"]))["items"]
        (hit,) = [n for n in hits if n["namespace"] == obj["namespace"]]
        assert hit["identity"] == obj["identity"]
        assert hit["domain"] == obj["domain"] and hit["relations"] == 0
        profile = await get(client, RECORDS + "/" + obj["identity"])
        assert any(n["identifier"] == obj["identifier"] for n in profile["names"])
    assert len(hits) == 2
    assert (
        a["clue"]["suggestion"]["identifier"] == b["clue"]["suggestion"]["identifier"]
    )
    shared = (await get(client, q="同名"))["items"]
    assert [n["identity"] for n in shared] == sorted(
        row["clue"]["suggestion"]["identity"] for row in (a, b)
    )
    assert shared[0]["updated"] == shared[1]["updated"]
    assert await get(client, PUBLIC) == public
    # Reusing a public identity as the operation of a private creation must
    # never merge the new name, timeline or reverse lookup with that object.
    from test_organized_objects_db import attach

    blank = await board(client, **pin)
    request = dict(attach(blank), operation=shared[0]["identity"])
    await submit(client, request, 409)
    assert await sql(db, "select count(*) from graph_personal_event") == 2
    assert (await get(client))["items"] == shared
    state["user"] = "bob"
    assert not (await get(client, q="同名"))["items"]
    state["user"] = "alice"
    await restrict(db, world.lib, material.id)
    assert not (await get(client, q="同名"))["items"]
    assert await get(client, PUBLIC) == public
