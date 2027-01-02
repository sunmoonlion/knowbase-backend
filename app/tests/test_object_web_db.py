"""A customer's graph must be derived only from the current, permitted evidence."""

from types import SimpleNamespace

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_assertions_db import (
    another_basis,
    applied,
    decide_both,
    dispatch,
    graph,
    prepare,
    read,
    submit,
    verdict,
)
from test_user_resolution_db import world as world

from app.domain.public_access import PublicGate
from app.interfaces.endpoints import object_web
from app.interfaces.endpoints.user_library_routes import get_user_library_service

ROOT = "/api/web/v1/library/objects"
RECORDS = ROOT + "/registry/records"
RELATIONS = ROOT + "/registry/assertions"


def use_library(api, world, monkeypatch):
    client, state, s = api
    s.api.dependency_overrides[get_user_library_service] = lambda: world.lib

    async def check(_):
        return SimpleNamespace(subject=state["user"])

    monkeypatch.setattr(object_web, "recheck_web_access", check)
    monkeypatch.setattr(
        object_web,
        "public_gate",
        lambda _: PublicGate(qualification="listed", qualified=frozenset({"alice"})),
    )
    return client, state


async def test_unpublished_or_revoked_evidence_never_changes_public_counts(
    api, editor, db, world, registry, monkeypatch
):
    c, actor = editor
    u, state = use_library(api, world, monkeypatch)
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    before = (await u.get(RECORDS, params={"q": "同名"})).json()
    assert len(before["items"]) == 2 and all(
        it["relations"] == 0 for it in before["items"]
    )
    assert (await u.get(ROOT)).json() == [
        {
            "domain": "registry",
            "entities": [
                {"code": "instrument", "name": "证券"},
                {"code": "issuer", "name": "发行主体"},
            ],
        }
    ]
    company = RECORDS + "/" + p["statement"]["target"]
    before_detail = (await u.get(company)).json()
    assert before_detail["names"][0]["version"] == 1
    assert "operation" not in str(before_detail) and "pending" not in str(before_detail)
    query = {"identity": p["statement"]["target"], "direction": "in"}
    pending = await applied(c, await submit(c, p))
    link = RELATIONS + "/" + pending["assertion"]
    assert (await u.get(link)).status_code == 404
    assert (await u.get(RELATIONS, params=query)).json()["items"] == []
    assert (await u.get(company)).json() == before_detail
    assert (await u.get(RECORDS, params={"q": "同名"})).json() == before
    prepare(actor, "reviewer")
    own = await read(c, reviewer, source)
    approved = await applied(c, await verdict(c, reviewer, pending, own))
    assert (await u.get(company)).json() == before_detail
    assert (await u.get(link)).status_code == 404
    await dispatch(db, approved)
    card = (await u.get(company)).json()
    assert card["relations"] == 1
    detail = (await u.get(link)).json()
    assert detail["caption"] == "由其发行" and len(detail["evidence"]) == 1
    for private in (
        "reason",
        "history",
        "operation",
        "assignment",
        "own",
        "pending",
        "adopted",
        "reader",
        "proposal",
    ):
        assert private not in str(detail)
    assert (await u.get(RELATIONS, params=query | {"direction": "out"})).json()[
        "items"
    ] == []
    assert len((await u.get(RELATIONS, params=query)).json()["items"]) == 1
    assert (await u.get(link, params={"at": "2024-12-31T15:59:59Z"})).status_code == 404
    _, review = await another_basis(editor, world, writer, reviewer, p)
    assert (await u.get(company)).json() == card and (
        await u.get(link)
    ).json() == detail
    await dispatch(db, review)
    assert len((await u.get(link)).json()["evidence"]) == 2
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[2]")
    assert (await u.get(link)).json() == detail
    state["user"] = "bob"
    assert (await u.get(ROOT)).json() == []
    assert (await u.get(company)).status_code == 404
    assert (await u.get(link)).status_code == 404
    assert (await u.get(RELATIONS, params=query)).json()["items"] == []
    state["user"] = "alice"
    await applied(c, await verdict(c, reviewer, approved, action="withdraw"))
    assert (await u.get(link)).status_code == 404
    assert (await u.get(company)).json() == before_detail
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1,2]")
    assert (await u.get(ROOT)).json() == []
    assert (await u.get(RECORDS)).json()["items"] == []
    assert (await u.get(company)).status_code == 404


async def test_no_public_scope_yields_no_suggestions(api):
    client, _, _ = api
    async with client:
        page = await client.get(ROOT)
        assert page.status_code == 200
        assert page.json() == []
        assert "no-store" in page.headers["cache-control"]
        other = await client.get(ROOT + "/registry/records")
        assert other.status_code == 200 and other.json()["items"] == []


async def test_one_exact_line_no_replay_and_revocation_during_read(
    api, editor, db, world, registry, monkeypatch
):
    import asyncio
    from uuid import uuid4

    c, actor = editor
    u, state = use_library(api, world, monkeypatch)
    _, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    approved = await decide_both(c, actor, reviewer, source, p)
    await dispatch(db, approved)
    link = RELATIONS + "/" + approved["assertion"]
    item = (await u.get(link)).json()
    loc = item["evidence"][0]
    assert loc["id"] != p["read"] and p["read"] not in str(item)
    cmd = dict(operation=str(uuid4()), digest=item["digest"], support=loc["id"])
    path = link + "/read"
    lookup = ROOT + "/reads/" + cmd["operation"]
    assert (await u.post(path, json=cmd | {"line": 2})).status_code == 422
    assert (await u.post(path, json=cmd | {"digest": "0" * 64})).status_code == 409
    assert (await u.post(path, json=cmd | {"support": str(uuid4())})).status_code == 404
    assert (await u.get(lookup)).status_code == 404
    calls = await asyncio.gather(u.post(path, json=cmd), u.post(path, json=cmd))
    assert sorted(r.status_code for r in calls) == [200, 409]
    receipt = next(r.json() for r in calls if r.status_code == 200)
    assert receipt["content"] == "year,revenue"
    assert (await u.get(lookup)).json() == receipt | {"content": None}
    state["user"] = "bob"
    assert (await u.get(lookup)).status_code == 404
    state["user"] = "alice"

    async def revoked(_):
        await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1]")
        return SimpleNamespace(subject="alice")

    async def switched(_):
        return SimpleNamespace(subject="bob")

    for check, code in ((switched, 403), (revoked, 404)):
        monkeypatch.setattr(object_web, "recheck_web_access", check)
        denied = await u.post(path, json=dict(cmd, operation=str(uuid4())))
        assert denied.status_code == code and "year,revenue" not in denied.text
    assert (await u.get(lookup)).json() == receipt | {"content": None}
    assert (await u.get(link)).status_code == 404
    assert (
        await sql(db, "SELECT count(*) FROM user_data_read WHERE reader='alice'") == 1
    )
    assert not await sql(
        db,
        "SELECT count(*) FROM user_data_read WHERE reading::text LIKE '%year,revenue%'",
    )


async def test_partial_withdrawal_exposes_current_revision_without_prior_evidence(
    api, editor, db, world, registry, monkeypatch
):
    c, actor = editor
    u, _ = use_library(api, world, monkeypatch)
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    first = await decide_both(c, actor, reviewer, source, p)
    _, second = await another_basis(editor, world, writer, reviewer, p)
    await dispatch(db, first, second)
    link = RELATIONS + "/" + first["assertion"]
    before = (await u.get(link)).json()
    assert [v["id"] for v in before["evidence"]] == [
        second["support"],
        first["support"],
    ]
    drop = await applied(c, await verdict(c, reviewer, first, action="withdraw"))
    current = (await u.get(link)).json()
    assert [v["id"] for v in current["evidence"]] == [second["support"]]
    assert current["revision"] == drop["revision"] == 5
    assert current["updated"] == drop["recorded"]
    assert current["digest"] != before["digest"]
    assert first["support"] not in str(current)
    await dispatch(db, drop)
    assert (await u.get(link)).json() == current
    assert (
        await u.get(RELATIONS, params={"identity": p["statement"]["subject"]})
    ).json()["items"][0]["revision"] == drop["revision"]
