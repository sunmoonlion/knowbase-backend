"""Share only a confirmed edition. A received share never grants unrestricted access."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_facts_db import world as world
from web_transfer import upload_entry

from app.infrastructure.models.auth import AuthUser

pytestmark = pytest.mark.asyncio
SHARES = WEB + "/shares"


async def accounts(api):
    _, _, services = api
    async with services.db() as session, session.begin():
        for actor in ("alice", "bob", "carol", "dave"):
            session.add(
                AuthUser(
                    subject=actor,
                    username=actor + "-web",
                    issuer="https://identity.test",
                    surface="web",
                    organization="test",
                    active=True,
                )
            )


async def household(api):
    await accounts(api)
    client, _, _ = api
    e = await upload_entry(client, "study.csv")
    source = dict(
        holding=e["holding_id"], material=e["material"]["material_id"], version=1
    )
    return source


def request(services, source, account="bob-web", **overrides):
    terms = dict(
        readings=["original"],
        use="read",
        until=(services.clock.now + timedelta(days=3)).isoformat(),
        onward=False,
    )
    return dict(
        action="share", source=source, recipient=account, terms=terms | overrides
    )


async def plan(client, data):
    r = await client.post(SHARES + "/preview", json=data)
    assert r.status_code == 200, r.text
    result = r.json()
    return dict(
        operation=str(uuid4()), request=data, preview=result["preview"], confirmed=True
    )


async def send(client, data):
    op = await plan(client, data)
    r = await client.post(SHARES, json=op)
    assert r.status_code == 200, r.text
    return r.json()


async def test_only_recipient_can_open_the_shared_version_and_no_new_right_by_default(
    api, db
):
    c, state, services = api
    source = await household(api)
    path = f"{SHARES}/sources/{source['material']}/1"
    options = await c.get(path)
    assert options.status_code == 200, options.text
    assert options.json()["source"] == source
    body = request(services, source)
    dry = await c.post(SHARES + "/preview", json=body)
    assert dry.status_code == 200, dry.text
    view = dry.json()
    assert view["title"] == "study.csv" and not view["terms"]["onward"]
    assert "alice" not in dry.text
    assert not await sql(db, "SELECT count(*) FROM knowledge_share")
    assert (await c.post(SHARES, json=body)).status_code == 422
    cmd = dict(
        operation=str(uuid4()), request=body, preview=view["preview"], confirmed=True
    )
    r = await asyncio.gather(c.post(SHARES, json=cmd), c.post(SHARES, json=cmd))
    assert all(item.status_code == 200 for item in r), r[0].text
    assert r[0].json() == r[1].json()
    grant = r[0].json()["authorization"]
    proof = SHARES + "/receipts/" + cmd["operation"]
    assert (await c.get(proof)).json() == r[0].json()
    assert (
        await c.post(SHARES, json=dict(cmd, request=dict(body, recipient="carol-web")))
    ).status_code == 409
    path = f"{SHARES}/{grant}"
    state["user"] = "carol"
    assert (await c.get(path)).status_code == 404
    state["user"] = "bob"
    assert (await c.get(proof)).status_code == 404
    seen = await c.get(path)
    assert seen.status_code == 200 and seen.json()["title"] == "study.csv"
    assert not any(s in seen.text for s in ("alice", "holding", "carol"))
    assert (await c.get(f"{WEB}/materials/{source['material']}")).status_code == 404
    read = await c.post(path + "/read", json=dict(revision=1, kind="original"))
    assert read.status_code == 200, read.text
    assert read.json()["version_no"] == 1 and read.json()["rows"]
    assert (await c.get(path + "/download", params=dict(revision=1))).status_code == 403
    child = request(services, dict(authorization=grant, revision=1), "carol-web")
    assert (await c.post(SHARES + "/preview", json=child)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM knowledge_share") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_holding") == 1


def ref(receipt):
    return {key: receipt[key] for key in ("authorization", "revision")}


def action(receipt, change, **options):
    return dict(action=change, **ref(receipt), **options)


async def test_parent_narrow_and_withdraw_stop_descendants_not_other_sources(api, db):
    c, state, svc = api
    source = await household(api)
    url = f"{WEB}/materials/{source['material']}/removal"
    initial = (await c.get(url)).json()
    direct = await send(c, request(svc, source, "carol-web"))
    root = await send(c, request(svc, source, use="download", onward=True))
    state["user"] = "bob"
    loop = request(svc, ref(root), "alice-web")
    assert (await c.post(SHARES + "/preview", json=loop)).status_code == 403
    b = await send(c, request(svc, ref(root), "carol-web", use="download", onward=True))
    state["user"] = "carol"
    await send(c, request(svc, ref(b), "dave-web"))
    p = f"{SHARES}/{b['authorization']}"
    downloaded = await c.get(p + "/download", params={"revision": 1})
    assert downloaded.status_code == 200, downloaded.text
    assert (
        await sql(
            db,
            "SELECT count(*) FROM user_data_read WHERE id=:id",
            id=downloaded.headers["X-Read-Id"],
        )
        == 1
    )
    state["user"] = "alice"
    t = request(
        svc, source, onward=True, until=(svc.clock.now + timedelta(hours=3)).isoformat()
    )["terms"]
    cmd = await plan(c, action(root, "narrow", terms=t))
    changed = await c.post(SHARES, json=cmd)
    assert changed.status_code == 200, changed.text
    narrow = changed.json()
    assert narrow["impact"] == dict(
        affected=2, delivered=1, downloads=1, independent=False
    )
    state["user"] = "carol"
    assert (await c.get(p + "/download", params={"revision": 1})).status_code == 409
    assert (await c.get(p + "/download", params={"revision": 2})).status_code == 403
    assert (await c.get(p)).json()["terms"]["use"] == "read"
    read = dict(kind="original", revision=2)
    assert (await c.post(p + "/read", json=read)).status_code == 200
    state["user"] = "alice"
    withdrawn = await send(c, action(narrow, "withdraw"))
    assert withdrawn["impact"]["delivered"] == 2
    assert (await c.get(SHARES + "/receipts/" + root["operation"])).json() == root
    assert (await c.post(SHARES, json=cmd)).json() == narrow
    state["user"] = "carol"
    state["user"] = "bob"
    issued = await c.get(
        WEB + "/authorizations", params={"view": "issued", "kind": "sharing"}
    )
    assert (
        issued.status_code == 200
        and "study.csv" not in issued.text
        and source["material"] not in issued.text
    )
    assert (await c.get(p)).json()["title"] is None
    state["user"] = "carol"
    closed = (await c.get(p)).json()
    assert closed["state"] == "ended" and not closed["title"] and not closed["terms"]
    assert (await c.post(p + "/read", json=read)).status_code == 409
    personal = SHARES + "/" + direct["authorization"]
    assert (
        await c.post(personal + "/read", json=dict(read, revision=1))
    ).status_code == 200
    assert await sql(db, "SELECT count(*) FROM current_share WHERE NOT ended") == 1
    state["user"] = "alice"
    current = (await c.get(url)).json()
    assert "sharing" in current["versions"][0]["effects"]
    assert (
        await c.post(url, json=dict(operation=str(uuid4()), preview=initial["preview"]))
    ).status_code == 409
    assert (
        await c.post(url, json=dict(operation=str(uuid4()), preview=current["preview"]))
    ).status_code == 200
    assert (await c.get(f"{SHARES}/sources/{source['material']}/1")).status_code == 404
    state["user"] = "carol"
    assert (
        await c.post(personal + "/read", json=dict(read, revision=1))
    ).status_code == 200


async def test_revoke_between_blob_and_delivery_and_only_one_mutation_wins(
    api, db, monkeypatch
):
    c, state, svc = api
    source = await household(api)
    grant = await send(c, request(svc, source, use="download", onward=True))
    path = f"{SHARES}/{grant['authorization']}"
    stop = await plan(c, action(grant, "withdraw"))
    state["user"] = "bob"
    started, finish = asyncio.Event(), asyncio.Event()
    get = svc.library.objects.get

    async def slow(key):
        data = await get(key)
        started.set()
        await asyncio.wait_for(finish.wait(), 10)
        return data

    monkeypatch.setattr(svc.library.objects, "get", slow)
    download = asyncio.create_task(c.get(path + "/download", params=dict(revision=1)))
    await asyncio.wait_for(started.wait(), 10)
    state["user"] = "alice"
    try:
        replies = await asyncio.gather(
            c.post(SHARES, json=stop),
            c.post(SHARES, json=dict(stop, operation=str(uuid4()))),
        )
        assert sorted(r.status_code for r in replies) == [200, 409]
    finally:
        finish.set()
    r = await download
    assert r.status_code == 409, r.text
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    assert await sql(db, "SELECT count(*) FROM knowledge_share") == 2


async def test_expiry_masks_titles_and_scope_in_received_authorizations(api, db):
    c, state, svc = api
    source = await household(api)
    body = request(svc, source)
    cmd = await plan(c, body)
    assert (await c.post(SHARES, json=dict(cmd, confirmed=1))).status_code == 422
    assert (await c.post(SHARES, json=dict(cmd, confirmed=False))).status_code == 422
    await sql(db, "UPDATE auth_user SET active=false WHERE subject='bob'")
    assert (await c.post(SHARES, json=cmd)).status_code == 403
    assert not await sql(db, "SELECT count(*) FROM knowledge_share")
    await sql(db, "UPDATE auth_user SET active=true WHERE subject='bob'")
    g = await send(c, body)
    query = dict(kind="sharing", authorization_id=g["authorization"], view="issued")
    url = WEB + "/authorizations"
    issued = await c.get(url, params=query)
    assert issued.status_code == 200, issued.text
    assert issued.json()["items"][0]["state"] == "active"
    state["user"] = "bob"
    assert (await c.get(url, params=query)).json()["items"] == []
    query.update(view="received")
    received = await c.get(url, params=query)
    assert received.json()["items"][0]["name"] == "study.csv"
    assert "alice" not in received.text
    path = f"{SHARES}/{g['authorization']}"
    svc.clock.now += timedelta(days=3)
    detail = await c.get(path)
    assert detail.json()["state"] == "expired" and "study.csv" not in detail.text
    assert (
        await c.post(path + "/read", json=dict(revision=1, kind="original"))
    ).status_code == 403
    page = await c.get(url, params=query)
    assert page.json()["items"][0]["state"] == "expired"
    assert "study.csv" not in page.text and source["material"] not in page.text
    state["user"] = "carol"
    assert (await c.get(url, params=query)).json()["items"] == []
    state["user"] = "alice"
    assert (await c.get(SHARES + "/receipts/" + g["operation"])).json() == g
    assert await sql(db, "SELECT count(*) FROM knowledge_share") == 1


async def test_reference_delivery_recovers_by_operation_only_and_skips_old_revision(
    api, db, monkeypatch
):
    from test_reading_correction_db import Inbox
    from test_standard_publication_db import message, runtime, step

    from app.infrastructure.messaging import reading_inbox
    from app.infrastructure.repositories.sharing import NOTIFY

    c, state, svc = api
    svc.clock.now = await sql(db, "SELECT clock_timestamp()")
    source = await household(api)
    g = await send(c, request(svc, source))
    box = Inbox()
    monkeypatch.setattr(reading_inbox, "service_client", lambda *_: box)
    event = g["operation"]
    first = await message(db, NOTIFY)
    assert first is not None
    box.drop = True
    with pytest.raises(TimeoutError):
        await runtime(db).consume(first)
    assert await sql(db, "SELECT notice FROM knowledge_share") == "queued"
    await step(db, NOTIFY)
    assert box.calls == [("GET", event), ("POST", event), ("GET", event)]
    path = SHARES + "/" + g["authorization"]
    assert (await c.get(path)).json()["notice"] == "received"
    changed = await send(
        c,
        action(
            g,
            "narrow",
            terms=request(
                svc, source, until=(svc.clock.now + timedelta(hours=1)).isoformat()
            )["terms"],
        ),
    )
    ended = await send(c, action(changed, "withdraw"))
    box.drop = False
    await step(db, NOTIFY)
    await step(db, NOTIFY)
    assert (
        await sql(db, "SELECT notice FROM knowledge_share WHERE revision=2")
        == "outdated"
    )
    assert {op for kind, op in box.calls if kind == "POST"} == {
        event,
        ended["operation"],
    }
    state["user"] = "bob"
    result = (await c.get(path)).json()
    assert result["state"] == "ended" and not result["title"] and not result["notice"]


async def test_assigned_case_joins_only_the_sharing_revision_used_at_delivery(
    api, db, world, monkeypatch
):
    from test_access_review_db import (
        ROOT,
        browser,
        claim_review,
        person,
        problem,
        refer,
    )

    c, state, svc = api
    svc.clock.now = await sql(db, "SELECT clock_timestamp()")
    await accounts(api)
    case, actor, item, _ = await problem(db, world, monkeypatch)
    reviewer = await person(actor)
    review = await refer(db, actor, case)
    await claim_review(reviewer, review)
    monkeypatch.setattr(svc.library, "objects", world.lib.objects)
    source = (await c.get(f"{SHARES}/sources/{item.id}/1")).json()["source"]
    g = await send(c, request(svc, source, use="download"))
    state["user"] = "bob"
    path = f"{SHARES}/{g['authorization']}/download"
    response = await c.get(path, params=dict(revision=1))
    assert response.status_code == 200, response.text
    read = response.headers["X-Read-Id"]
    state["user"] = "alice"
    await send(c, action(g, "withdraw"))
    state["user"] = "bob"
    mine = await c.get(WEB + "/my-reads")
    assert mine.status_code == 200 and "alice" not in mine.text
    [historic] = mine.json()["items"]
    assert historic["reading"]["share"] == g["authorization"]
    assert historic["reading"]["revision"] == 1
    assert historic["reading"]["kind"] == "sharing"
    async with browser(db, reviewer) as staff:
        answer = await staff.post(
            f"{ROOT}/access-reviews/{review}/lookup",
            json=dict(revision=2, by="authorization", match=g["authorization"]),
        )
        assert answer.status_code == 200, answer.text
        trail = answer.json()["items"]
        assert len(trail) == 2 and {i["current"] for i in trail} == {"ended"}
        actual = next(i for i in trail if i["id"] == read)
        assert actual["kind"] == "read" and actual["revision"] == 1
        assert actual["basis"] == "sharing" and not actual["missing"]
        assert "bob" not in answer.text and item.name not in answer.text


async def test_purchase_cannot_be_reshared_or_overridden_by_another_edition(api, db):
    from intake_support import place_file
    from test_user_data import CSV

    c, state, svc = api
    await accounts(api)
    lib = svc.library
    item, v1 = await place_file(
        db, lib, "alice", "sale.csv", CSV, license_="sale", attest=True
    )
    buyer = await lib.purchase("alice", item.id, "bob", "tx-1", resale_allowed=True)
    path = f"{WEB}/materials/{item.id}"
    source = (await c.get(f"{SHARES}/sources/{item.id}/1")).json()["source"]
    grant = await send(c, request(svc, source))
    assert grant["impact"]["independent"]
    await place_file(db, lib, "alice", None, CSV + b"2022,85\n", base=(item.id, 1))
    stop = await plan(c, action(grant, "withdraw"))
    state["user"] = "bob"
    assert (await c.get(f"{SHARES}/sources/{item.id}/1")).status_code == 404
    req = request(svc, dict(source, holding=buyer.id), "carol-web")
    assert (await c.post(SHARES + "/preview", json=req)).status_code == 404
    url = SHARES + "/" + grant["authorization"]
    payload = dict(revision=1, kind="original")
    opened = await c.post(url + "/read", json=payload)
    assert opened.json()["sha256"] == v1.sha256
    assert (
        await c.post(url + "/read", json=dict(payload, version=2))
    ).status_code == 422
    state["user"] = "alice"
    assert (await c.post(SHARES, json=stop)).status_code == 409
    await send(c, action(grant, "withdraw"))
    state["user"] = "bob"
    assert (await c.post(url + "/read", json=payload)).status_code == 409
    assert (await c.get(path + "?version_no=1")).json()["holding_id"] == buyer.id
    assert (await c.get(path + "?version_no=2")).status_code == 404
    assert await sql(db, "SELECT count(*) FROM current_share") == 1


async def test_share_only_a_pinned_reading_not_the_pdf_or_a_different_derivative(
    api, db
):
    import json

    from intake_support import place_file
    from reading_support import choose, claim
    from test_user_facts_db import statements

    from app.domain.processing_order import processing_rules

    c, state, svc = api
    await accounts(api)
    item, edition = await place_file(
        db, svc.library, "alice", "views.pdf", b"%PDF-1.7\n" + b"x" * 100, process=True
    )
    path = f"{SHARES}/sources/{item.id}/1"
    offer = (await c.get(path)).json()
    assert not offer["original_readable"]
    source = offer["source"]
    denied = request(svc, source)
    assert (await c.post(SHARES + "/preview", json=denied)).status_code == 403
    rules = processing_rules(edition.media_type)
    for k, body in (
        ("text", b"separate"),
        ("pages", json.dumps([dict(page=1, text="first")]).encode()),
    ):
        claim_id = (await claim(svc.runs, item.id, k)).id
        await svc.runs.write_rendition("knowfeed", claim_id, k, rules[k], body)
    await svc.library.consent_processing(
        "alice", item.id, 1, await choose(svc.library, "alice", item.id, 1, "table")
    )
    task = await claim(svc.runs, item.id, "table")
    await svc.runs.write_facts(
        "knowfeed", task.id, rules["table"], statements(1500, 300, 1300)
    )
    ready = (await c.get(path)).json()
    assert set(ready["readings"]) == {"original", "text", "pages", "table"}
    for k in ("text", "pages", "table"):
        state["user"] = "alice"
        g = await send(c, request(svc, source, readings=[k]))
        state["user"] = "bob"
        url = SHARES + "/" + g["authorization"]
        assert (await c.get(url)).json()["available"] == [k]
        for other in ("original", "text", "pages", "table"):
            answer = await c.post(url + "/read", json=dict(revision=1, kind=other))
            if other == k:
                assert answer.status_code == 200, answer.text
                assert answer.json()["rows"] and "holding" not in answer.text
                assert answer.json()["sheets"]
            else:
                assert answer.status_code == 403, answer.text
        assert (await c.get(url + "/download?revision=1")).status_code == 403
    assert await sql(db, "SELECT count(*) FROM user_data_read WHERE reader='bob'") == 3


async def test_center_and_resume_resolve_only_the_active_actor_and_original_number(
    api, db, monkeypatch
):
    from types import SimpleNamespace

    from app.application.errors.exceptions import NotFoundError
    from app.infrastructure.repositories import visit_position
    from app.infrastructure.repositories.grant_index import read_grants
    from app.interfaces.http.internal.owner_grants import record

    c, state, svc = api
    svc.clock.now = await sql(db, "SELECT clock_timestamp()")
    source = await household(api)
    share = await send(c, request(svc, source))
    monkeypatch.setattr(
        visit_position, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    selectors = {"shareOperation": share["operation"]}
    location = await visit_position.inspect_position(
        SimpleNamespace(subject="alice"), "consents", selectors
    )
    assert location.item and str(location.item.key) == share["authorization"]
    with pytest.raises(NotFoundError):
        await visit_position.inspect_position(
            SimpleNamespace(subject="bob"), "consents", selectors
        )
    async with db() as session:
        [row] = (await read_grants(session, "alice", svc.clock.now, "active", 5)).items
        assert row.kind == "sharing" and row.action == "inspect"
        assert str(row.item_id) == share["authorization"]
        with pytest.raises(NotFoundError):
            await record("bob", session, row.pin)
        assert not (await read_grants(session, "bob", svc.clock.now, "active", 5)).items
    await send(c, action(share, "withdraw"))
    async with db() as session:
        [row] = (await read_grants(session, "alice", svc.clock.now, "history", 5)).items
        assert row.state == "ended" and row.kind == "sharing"


async def test_before_first_login_do_not_post_again_or_infer_delivery(
    api, db, monkeypatch
):
    from test_reading_correction_db import Inbox
    from test_standard_publication_db import step

    from app.infrastructure.messaging import reading_inbox
    from app.infrastructure.repositories.sharing import NOTIFY

    c, _, svc = api
    svc.clock.now = await sql(db, "SELECT clock_timestamp()")
    source = await household(api)
    g = await send(c, request(svc, source))
    event = g["operation"]

    class Waiting(Inbox):
        async def request_json(self, method, path, *, operation_id, json_body=None):
            row = await super().request_json(
                method, path, operation_id=operation_id, json_body=json_body
            )
            if method == "POST":
                row["state"] = "waiting"
                self.receipts[operation_id] = row
            return row

    box = Waiting()
    monkeypatch.setattr(reading_inbox, "service_client", lambda *_: box)
    await step(db, NOTIFY)
    url = SHARES + "/" + g["authorization"]
    assert (await c.get(url)).json()["notice"] == "waiting"
    assert box.calls == [("GET", event), ("POST", event)]

    async def check():
        async with db() as s:
            return await reading_inbox.check_waiting(s)

    assert await check() == 0
    due = "UPDATE knowledge_share SET check_after=clock_timestamp()"
    await sql(db, due)
    original = box.receipts.pop(event)
    with pytest.raises(ValueError):
        await check()
    assert await check() == 0
    assert (await c.get(url)).json()["notice"] == "waiting"
    box.receipts[event] = original | {"state": "received", "digest": "0" * 64}
    await sql(db, due)
    with pytest.raises(ValueError):
        await check()
    assert (await c.get(url)).json()["notice"] == "waiting"
    box.receipts[event] = original | {"state": "received"}
    await sql(db, due)
    assert sum(await asyncio.gather(check(), check())) == 1
    assert (await c.get(url)).json()["notice"] == "received"
    assert await check() == 0
    assert box.calls[2:] == [("GET", event)] * 3


async def test_unconfirmed_attempt_is_not_posted_again_after_withdrawal(
    api, db, monkeypatch
):
    from test_reading_correction_db import Inbox
    from test_standard_publication_db import message, runtime, step

    from app.infrastructure.messaging import reading_inbox
    from app.infrastructure.repositories.sharing import NOTIFY

    c, _, svc = api
    svc.clock.now = await sql(db, "SELECT clock_timestamp()")
    source = await household(api)
    g = await send(c, request(svc, source))
    box = Inbox()
    monkeypatch.setattr(reading_inbox, "service_client", lambda *_: box)
    event = g["operation"]
    delivery = await message(db, NOTIFY)
    box.drop = True
    with pytest.raises(TimeoutError):
        await runtime(db).consume(delivery)
    del box.receipts[event]
    with pytest.raises(ValueError, match="original delivery"):
        await runtime(db).consume(delivery)
    assert (await c.get(SHARES + "/" + g["authorization"])).json()["notice"] == "queued"
    await send(c, action(g, "withdraw"))
    await step(db, NOTIFY)
    assert (
        await sql(db, "SELECT notice FROM knowledge_share WHERE revision=1")
        == "outdated"
    )
    assert box.calls == [
        ("GET", event),
        ("POST", event),
        ("GET", event),
        ("GET", event),
    ]
