"""Public graph views and decisions respect the current edition and domain."""

from uuid import NAMESPACE_URL, uuid4, uuid5

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_edition_selection_db import deliver
from test_object_identities_db import publish
from test_object_rules_db import BASE, DOMAIN, assign
from test_user_resolution_db import world as world

RECORDS = f"{BASE}/{DOMAIN}/records"
ASSERTIONS = f"{BASE}/{DOMAIN}/assertions"


async def test_object_records_and_assertions_require_current_domain(editor, db):
    client, actor = editor
    for route in (RECORDS, ASSERTIONS):
        assert (await client.get(route)).status_code == 403
    await assign(db, actor, "editor")
    for route in (RECORDS, ASSERTIONS):
        board = await client.get(route)
        assert board.status_code == 200, board.text
        assert board.json()["items"] == []
        assert (await client.get(f"{route}/{uuid4()}")).status_code == 404
    assert (
        await client.post(ASSERTIONS, json={"owner": "customer"})
    ).status_code == 422
    assert not await sql(db, "SELECT count(*) FROM graph_operation")
    assert not await sql(db, "SELECT count(*) FROM outbox_message")
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


SOURCES = f"{BASE}/{DOMAIN}/sources"
READS = f"{BASE}/{DOMAIN}/source-reads"


def prepare(actor, subject):
    actor.subject = subject
    actor.app = "knowbase"
    actor.surface = "admin"
    actor.actor_id = uuid5(NAMESPACE_URL, subject)
    actor.session_epoch = 1


async def open_reader(editor, world, monkeypatch):
    from app.interfaces.endpoints import governed_editions

    client, actor = editor

    async def live(_):
        return actor

    monkeypatch.setattr(governed_editions, "recheck_admin_access", live)
    client._transport.app.dependency_overrides[
        governed_editions.get_user_library_service
    ] = lambda: world.lib
    return client


def opening(assignment, source, **changes):
    return (
        dict(
            operation=str(uuid4()),
            field="original",
            pin=source["edition"],
            part=0,
            assignment=assignment,
            arrival=source["arrival"],
        )
        | changes
    )


async def read(client, assignment, source):
    r = await client.post(
        SOURCES + "/" + source["edition"] + "/read", json=opening(assignment, source)
    )
    assert r.status_code == 200, r.text
    assert r.json()["content"]
    return r.json()["operation"]


async def test_proof_cannot_cross_assignment_or_be_replayed(
    editor, world, db, monkeypatch, registry
):
    client, actor = editor
    assert (await client.get(SOURCES)).status_code == 403
    writer, reviewer, _ = await publish(editor, db)
    _, v, _ = await deliver(world, 1)
    await open_reader(editor, world, monkeypatch)
    prepare(actor, "writer")
    board = await client.get(SOURCES, params={"q": "600519"})
    assert board.status_code == 200, board.text
    (source,) = board.json()["items"]
    assert source["edition"] == v.id
    url = SOURCES + "/" + v.id + "/read"
    body = opening(writer, source)
    for changes in (
        {"arrival": str(uuid4())},
        {"pin": str(uuid4())},
        {"assignment": reviewer},
        {"part": 1234},
    ):
        assert (await client.post(url, json=body | changes)).status_code in (404, 409)
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    result = await client.post(url, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["content"]
    assert (await client.post(url, json=body)).status_code == 409
    lookup = READS + "/" + body["operation"]
    assert (await client.get(lookup)).json()["content"] is None
    prepare(actor, "reviewer")
    assert (await client.get(lookup)).status_code == 404
    prepare(actor, "writer")
    from app.interfaces.endpoints import governed_editions

    async def revoke(_):
        await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1]")
        return actor

    monkeypatch.setattr(governed_editions, "recheck_admin_access", revoke)
    assert (await client.post(url, json=opening(writer, source))).status_code == 404
    assert (await client.get(SOURCES)).json()["items"] == []
    assert (await client.get(lookup)).json()["content"] is None
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")
    assert not await sql(db, "SELECT count(*) FROM graph_operation")


async def graph(editor, db, world, monkeypatch):
    from test_object_identities_db import accept, choice, compare, drain, load
    from test_object_rules_db import RULE, allow, change, command, post

    client, actor = editor
    await open_reader(editor, world, monkeypatch)
    await allow(db)
    writer = await assign(db, actor, "writer")
    rule = RULE | {
        "identifiers": [
            *RULE["identifiers"],
            dict(
                RULE["identifiers"][0],
                namespace="registration",
                entity="issuer",
                field="subject",
            ),
        ],
        "attributes": [
            *RULE["attributes"],
            dict(code="balance", name="期末值", source="issuer", value="fact"),
        ],
    }
    await post(client, await command(client, change(writer, rule=rule)))
    reviewer = await assign(db, actor, "reviewer")
    p = await post(client, await command(client, change(reviewer, 1, "publish")))
    await deliver(world, 1)
    await drain(db)
    ids = {}
    for item in (await load(client))["items"]:
        key = item["candidate"]
        prepare(actor, "writer")
        await accept(client, choice(writer, await compare(client, key), label="同名"))
        prepare(actor, "reviewer")
        ack = await accept(
            client, choice(reviewer, await compare(client, key), "approve")
        )
        ids[item["entity"]] = ack["identity"]
    assert len(set(ids.values())) == 2
    (source,) = (await client.get(SOURCES)).json()["items"]
    claim = dict(
        subject=ids["instrument"],
        target=ids["issuer"],
        predicate="issued_by",
        rule=p["operation"],
        since="2025-01-01T00:00:00+08:00",
        ending="ongoing",
        precision="day",
    )
    prepare(actor, "writer")
    proof = await read(client, writer, source)
    proposed = dict(
        read=proof, line=1, assignment=writer, stance="supports", statement=claim
    )
    return writer, reviewer, proposed, source


async def submit(client, proposal, **changes):
    resp = await client.post(ASSERTIONS + "/preview", json=proposal)
    assert resp.status_code == 200, resp.text
    view = resp.json()
    return (
        dict(
            proposal,
            action="submit",
            operation=str(uuid4()),
            expected=view["revision"],
            reason="核对发行依据",
            digest=view["digest"],
        )
        | changes
    )


async def applied(client, body):
    r = await client.post(ASSERTIONS, json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def details(client, result):
    info = await client.get(ASSERTIONS + "/" + result["assertion"])
    assert info.status_code == 200, info.text
    return info.json()


async def verdict(client, assignment, result, read_id=None, action="approve"):
    view = await details(client, result)
    return dict(
        action=action,
        operation=str(uuid4()),
        assertion=result["assertion"],
        support=result["support"],
        expected=view["revision"],
        assignment=assignment,
        reason="按来源复核",
        digest=view["digest"],
    ) | (
        {} if action == "withdraw" else dict(proposal=result["operation"], read=read_id)
    )


async def dispatch(db, *receipts):
    from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
    from app.infrastructure.messaging.durable_tasks import DurableTasks

    worker = DurableTasks(db, handlers=get_delivery_handlers())
    for receipt in receipts:
        key = await sql(
            db,
            """SELECT id FROM outbox_message WHERE topic='assertion.adopt.v1'
          AND payload->>'operation'=:operation""",
            operation=receipt["operation"],
        )
        assert key
        assert await worker.consume(key)
        assert not await worker.consume(key)


async def test_visible_names_read_checked_independent_review_and_withdraw(
    editor, world, db, registry, monkeypatch
):
    import asyncio

    from test_drop_legacy_data_db import refuses_downgrade

    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    claim = p["statement"]
    subject, target = claim["subject"], claim["target"]
    row = await c.get(RECORDS, params={"q": "同名"})
    assert row.status_code == 200, row.text
    found = row.json()["items"]
    assert {o["identity"] for o in found} == {subject, target}
    assert all(o["relations"] == 0 for o in found)
    scope = RECORDS + "/" + subject
    detail = (await c.get(scope)).json()
    assert detail["names"][0]["edition"] == source["edition"]
    assert (
        await c.get(scope, params={"at": "2024-12-31T15:59:59Z"})
    ).status_code == 404
    for patch in (
        {"statement": dict(claim, subject=target, target=subject)},
        {"line": 1000},
        {"statement": dict(claim, since="2025-01-01T10:30:00Z")},
    ):
        assert (
            await c.post(ASSERTIONS + "/preview", json=p | patch)
        ).status_code == 409
    assert not await sql(db, "SELECT count(*) FROM graph_assertion")
    body = await submit(c, p)
    receipt = await applied(c, body)
    assert (await applied(c, body)) == receipt
    assert (
        await c.post(ASSERTIONS, json=dict(body, reason="另一决定"))
    ).status_code == 409
    assert (
        await c.get(BASE + "/identity-receipts/" + receipt["operation"])
    ).status_code == 404
    assert (
        await c.post(ASSERTIONS, json=await verdict(c, writer, receipt, p["read"]))
    ).status_code == 403
    prepare(actor, "reviewer")
    assert (
        await c.post(ASSERTIONS, json=await verdict(c, reviewer, receipt, p["read"]))
    ).status_code == 404
    own = await read(c, reviewer, source)
    request = await verdict(c, reviewer, receipt, own)
    replies = await asyncio.gather(
        *(
            c.post(ASSERTIONS, json=dict(request, operation=str(uuid4())))
            for _ in range(2)
        )
    )
    assert sorted(r.status_code for r in replies) == [200, 409]
    approved = next(r.json() for r in replies if r.status_code == 200)
    assert (await details(c, approved))["state"] == "updating"
    assert (await c.get(scope)).json()["relations"] == 0
    await dispatch(db, approved)
    assert (await c.get(scope)).json()["relations"] == 1
    assert (await c.get(RECORDS + "/" + target)).json()["relations"] == 1
    assert (await details(c, approved))["state"] == "active"
    assert (
        await c.get(ASSERTIONS, params={"identity": target, "direction": "out"})
    ).json()["items"] == []
    url = BASE + "/assertion-receipts/" + approved["operation"]
    assert (await c.get(url)).json()["adopted"] == 2
    prepare(actor, "writer")
    assert (await c.get(url)).status_code == 404
    withdrawal = await applied(c, await verdict(c, writer, approved, action="withdraw"))
    assert (await c.get(scope)).json()["relations"] == 0
    await dispatch(db, withdrawal)
    assert (await details(c, withdrawal))["state"] == "inactive"
    assert (await c.post(ASSERTIONS + "/preview", json=p)).status_code == 409
    await refuses_downgrade(db, "0094", "retain assertion evidence")
    assert await sql(db, "SELECT count(*) FROM graph_verdict") == 3
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


async def decide_both(c, actor, reviewer, source, p, *, review="approve"):
    prepare(actor, "writer")
    submitted = await applied(c, await submit(c, p))
    prepare(actor, "reviewer")
    own = await read(c, reviewer, source)
    return await applied(c, await verdict(c, reviewer, submitted, own, review))


async def another_basis(editor, world, writer, reviewer, p):
    c, actor = editor
    _, version, _ = await deliver(world, 2)
    prepare(actor, "writer")
    (new,) = (await c.get(SOURCES, params={"edition": version.id})).json()["items"]
    second = await decide_both(
        c, actor, reviewer, new, dict(p, read=await read(c, writer, new))
    )
    return version, second


async def test_two_sources_latest_authority_removed_no_reversion(
    editor, world, db, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    first = await decide_both(c, actor, reviewer, source, p)
    version, second = await another_basis(editor, world, writer, reviewer, p)
    assert first["assertion"] == second["assertion"]
    assert second["revision"] == 4
    await dispatch(db, second, first)
    detail = await details(c, second)
    assert (detail["adopted"], detail["basis"], detail["state"]) == (4, 2, "active")
    action = await verdict(c, reviewer, first, action="withdraw")
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[2]")
    assert (await c.post(ASSERTIONS, json=action)).status_code == 409
    remaining = await details(c, second)
    assert remaining["revision"] == 4 and remaining["basis"] == 1
    assert version.id not in str(remaining)
    assert remaining["state"] == "active"
    last = await applied(c, await verdict(c, reviewer, first, action="withdraw"))
    assert last["revision"] == 5
    assert (await details(c, last))["state"] == "inactive"
    scope = RECORDS + "/" + p["statement"]["subject"]
    assert (await c.get(scope)).json()["relations"] == 0
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1,2]")
    assert (await c.get(scope)).status_code == 404
    assert (await c.get(ASSERTIONS + "/" + last["assertion"])).status_code == 404
    assert (await c.get(ASSERTIONS)).json()["items"] == []
    assert (await c.get(RECORDS, params={"q": "同名"})).json()["items"] == []
    await dispatch(db, last)
    assert (await c.get(RECORDS)).json()["items"] == []


async def test_counterevidence_and_supplement_stay_independent(
    editor, world, db, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    first = await decide_both(c, actor, reviewer, source, p)
    await dispatch(db, first)
    _, version, _ = await deliver(world, 2)
    prepare(actor, "writer")
    (new,) = (await c.get(SOURCES, params={"edition": version.id})).json()["items"]
    p2 = dict(p, read=await read(c, writer, new), stance="disputes")
    returned = await decide_both(c, actor, reviewer, new, p2, review="return")
    assert (await details(c, first))["state"] == "active"
    prepare(actor, "writer")
    assert (await c.post(ASSERTIONS + "/preview", json=p2)).status_code == 409
    objection = await decide_both(
        c, actor, reviewer, new, dict(p2, replaces=returned["support"])
    )
    assert (await details(c, first))["state"] == "conflict"
    assert (await c.get(RECORDS + "/" + p["statement"]["target"])).json()[
        "relations"
    ] == 0
    await dispatch(db, objection)
    assert (await details(c, first))["state"] == "conflict"
    last = await applied(c, await verdict(c, reviewer, objection, action="withdraw"))
    assert (await details(c, last))["state"] == "active"
    assert (await details(c, last))["basis"] == 1


async def another_edition(world, db):
    code = "600888.SH"
    from datetime import date

    from original_sample import report_origin
    from test_object_identities_db import drain

    from app.domain.user_library import Description

    _, edition, _ = await world.lib.deliver_public_with_receipt(
        "knowfeed",
        "channel",
        "source-2",
        "report.csv",
        b"Issued by,Registered\n600888,600519\n",
        Description(
            subject=code,
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=date(2026, 6, 20),
        ),
        origin=report_origin(code),
    )
    await drain(db)
    return edition


async def other_objects(editor, world, db, writer, reviewer):
    from test_object_identities_db import accept, choice, compare, load

    c, actor = editor
    edition = await another_edition(world, db)
    ids = {}
    for item in (await load(c, {"q": "600888.SH"}))["items"]:
        key = item["candidate"]
        prepare(actor, "writer")
        await accept(c, choice(writer, await compare(c, key), label="分公司"))
        prepare(actor, "reviewer")
        ack = await accept(c, choice(reviewer, await compare(c, key), "approve"))
        ids[item["entity"]] = ack["identity"]
    (sample,) = (await c.get(SOURCES, params={"edition": edition.id})).json()["items"]
    prepare(actor, "writer")
    return ids, sample, await read(c, writer, sample)


async def test_two_instruments_one_company_then_exclusive_conflict(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    other, new, proof = await other_objects(editor, world, db, writer, reviewer)
    claim = p["statement"]
    company = RECORDS + "/" + claim["target"]
    first = await decide_both(c, actor, reviewer, source, p)
    second = await decide_both(
        c,
        actor,
        reviewer,
        new,
        dict(p, read=proof, statement=dict(claim, subject=other["instrument"])),
    )
    await dispatch(db, first, second)
    assert (await c.get(company)).json()["relations"] == 2
    links = (
        await c.get(ASSERTIONS, params={"identity": claim["target"], "direction": "in"})
    ).json()["items"]
    assert {r["subject_name"]["identifier"] for r in links} == {
        "600519.SH",
        "600888.SH",
    }
    assert all(r["target_name"]["namespace"] == "registration" for r in links)
    op = dict(
        p,
        read=proof,
        statement=dict(
            claim, target=other["issuer"], since="2026-01-01T00:00:00+08:00"
        ),
    )
    prepare(actor, "writer")
    preview = (await c.post(ASSERTIONS + "/preview", json=op)).json()
    assert preview["conflicts"] == [first["assertion"]]
    assert preview["subject"]["namespace"] == "ticker"
    assert preview["target"]["identifier"] == "600888.SH"
    third = await decide_both(c, actor, reviewer, new, op)
    await dispatch(db, third)
    assert (await c.get(company)).json()["relations"] == 1
    earlier = (await c.get(company, params={"at": "2025-12-31T15:59:59Z"})).json()
    assert earlier["relations"] == 2
    current = await c.get(
        ASSERTIONS, params={"at": "2025-12-31T16:00:00Z", "state": "conflict"}
    )
    assert {i["assertion"] for i in current.json()["items"]} == {
        first["assertion"],
        third["assertion"],
    }
    await applied(c, await verdict(c, reviewer, third, action="withdraw"))
    assert (await c.get(company)).json()["relations"] == 2


async def test_exact_table_source_period_and_current_approval(
    editor, db, world, registry, monkeypatch
):
    from test_object_rules_db import allow
    from test_user_facts_db import World

    c, actor = editor
    await allow(db, "cninfo")
    writer, reviewer, p, _ = await graph(editor, db, world, monkeypatch)
    fact_world = World(db)
    _, version, table = await fact_world.publish("600799.SH", 1500, 300, 1500)
    await open_reader(editor, fact_world, monkeypatch)
    (source,) = (await c.get(SOURCES, params={"edition": version.id})).json()["items"]
    pin = next(x for x in source["readings"] if x["field"] == "table")
    assert pin["pin"] == str(table.id)

    async def use(grant):
        res = await c.post(
            SOURCES + "/" + source["edition"] + "/read",
            json=opening(grant, source, field="table", pin=pin["pin"]),
        )
        assert res.status_code == 200, res.text
        return res.json()["operation"]

    read_id = await use(writer)
    resp = await c.get(READS + "/" + read_id + "/facts", params={"assignment": writer})
    assert resp.status_code == 200, resp.text
    options = resp.json()
    current = next(
        v for v in options if v["code"] == "IS.REVENUE" and v["period"] == "2025-12-31"
    )
    last = next(
        v for v in options if v["code"] == "IS.REVENUE" and v["period"] == "2024-12-31"
    )
    assert current["line"] != last["line"] and current["amount"] == last["amount"]
    statement = dict(
        p["statement"],
        subject=p["statement"]["target"],
        target=None,
        predicate="balance",
        fact=current["fact"],
    )
    body = dict(p, statement=statement, read=read_id, line=current["line"])
    wrong = dict(body, line=last["line"])
    assert (await c.post(ASSERTIONS + "/preview", json=wrong)).status_code == 409
    proposed = await applied(c, await submit(c, body))
    prepare(actor, "reviewer")
    granted = await applied(
        c, await verdict(c, reviewer, proposed, await use(reviewer))
    )
    await dispatch(db, granted)
    assert (await details(c, granted))["standard"] == current
    await sql(
        db,
        "UPDATE approved_reading SET current=false WHERE rendition_id=:pin",
        pin=table.id,
    )
    assert (await c.get(ASSERTIONS + "/" + granted["assertion"])).status_code == 404
    assert (await c.get(ASSERTIONS)).json()["items"] == []


async def test_extra_approval_waiting_for_projection_preserves_prior_proof(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    before = dict(p, statement=dict(p["statement"], since="1989-01-01T00:00:00+08:00"))
    out = await c.post(ASSERTIONS + "/preview", json=before)
    assert out.status_code == 409
    first = await decide_both(c, actor, reviewer, source, p)
    await dispatch(db, first)
    _, second = await another_basis(editor, world, writer, reviewer, p)
    detail = await details(c, second)
    assert (detail["state"], detail["basis"], detail["adopted"]) == ("active", 2, 2)
    await dispatch(db, second)
    assert (await details(c, second))["adopted"] == 4


async def test_closed_public_scope_stops_both_lists_and_each_decision(
    editor, db, world, registry, monkeypatch
):
    from app.domain.public_access import PublicGate
    from app.interfaces.endpoints import object_admin

    c, actor = editor
    _, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    pending = await applied(c, await submit(c, p))
    prepare(actor, "reviewer")
    body = await verdict(c, reviewer, pending, await read(c, reviewer, source))
    monkeypatch.setattr(
        object_admin, "public_gate", lambda _: PublicGate(enabled=False)
    )
    for path in (
        SOURCES,
        RECORDS,
        RECORDS + "/" + p["statement"]["target"],
        ASSERTIONS,
        ASSERTIONS + "/" + pending["assertion"],
        f"{BASE}/{DOMAIN}/identities",
    ):
        assert (await c.get(path)).status_code == 403, path
    assert (await c.post(ASSERTIONS, json=body)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM graph_verdict") == 1


async def test_mandate_revoked_during_assertion_check_is_not_an_approval(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    _, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    pending = await applied(c, await submit(c, p))
    prepare(actor, "reviewer")
    body = await verdict(c, reviewer, pending, await read(c, reviewer, source))
    check = registry.request_json

    async def revoke(*args, **kwargs):
        await sql(db, "DELETE FROM graph_mandate WHERE subject='reviewer'")
        return await check(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", revoke)
    assert (await c.post(ASSERTIONS, json=body)).status_code == 403
    assert (await c.get(RECORDS)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM graph_verdict") == 1
    assert not await sql(
        db, "SELECT count(*) FROM outbox_message WHERE topic='assertion.adopt.v1'"
    )
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


async def test_attribute_has_its_own_rule_zone_and_uncertain_end_is_not_infinite(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    statement = p["statement"]
    issuer = statement["target"]
    claim = dict(
        statement, subject=issuer, target=None, predicate="place", ending="unknown"
    )
    for value in (
        dict(kind="boolean", value="true"),
        dict(kind="number", value="123.00"),
    ):
        wrong = dict(p, statement=claim | {"value": value})
        response = await c.post(ASSERTIONS + "/preview", json=wrong)
        assert response.status_code == (409 if value["kind"] == "boolean" else 422)
    actual = claim | {"value": dict(kind="text", value="杭州")}
    event = await decide_both(c, actor, reviewer, source, dict(p, statement=actual))
    await dispatch(db, event)
    result = await details(c, event)
    assert result["value"] == actual["value"]
    assert result["zone"] == "Asia/Shanghai"
    profile = (await c.get(RECORDS + "/" + issuer)).json()
    assert profile["relations"] == 0 and profile["names"][0]["zone"] == "Asia/Shanghai"
    at = {"at": "2025-08-01T00:00:00+08:00"}
    assert (await c.get(ASSERTIONS, params=at)).json()["items"] == []
    assert (
        await c.get(ASSERTIONS + "/" + event["assertion"], params=at)
    ).status_code == 404


async def test_blank_line_cannot_support_an_assertion(
    editor, db, world, monkeypatch, registry
):
    import test_edition_selection_db as delivery

    monkeypatch.setattr(delivery, "CSV", b"year,revenue\n  \t\n2023,10\n")
    c, _ = editor
    _, _, proposed, _ = await graph(editor, db, world, monkeypatch)
    blank = await c.post(ASSERTIONS + "/preview", json=dict(proposed, line=2))
    assert blank.status_code == 409
    actual = await c.post(ASSERTIONS + "/preview", json=dict(proposed, line=3))
    assert actual.status_code == 200 and actual.json()["position"]["line"] == 3
    assert not await sql(db, "SELECT count(*) FROM graph_verdict")
