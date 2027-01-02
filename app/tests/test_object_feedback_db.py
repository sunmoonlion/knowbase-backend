"""Owner feedback points to one public statement and never adjudicates it."""

from uuid import uuid4

import pytest
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_assertions_db import decide_both, dispatch, graph
from test_object_rules_db import BASE, DOMAIN, assign
from test_object_web_db import RELATIONS, ROOT, use_library
from test_reading_correction_db import inbox as inbox
from test_user_resolution_db import world as world

MINE = ROOT + "/feedback"
DESK = f"{BASE}/{DOMAIN}/feedback"


async def test_no_unassigned_feedback_and_no_private_attachments(api, editor, db):
    c, actor = editor
    u, *_ = api
    assert (await c.get(DESK)).status_code == 403
    await assign(db, actor, "staff")
    for client, path in ((u, MINE), (c, DESK)):
        assert (await client.get(path)).json() == {"items": [], "next_cursor": None}
        assert (await client.get(path + "/" + str(uuid4()))).status_code == 404
    path = f"{RELATIONS}/{uuid4()}/feedback"
    for extra in [
        {"disclose": False},
        {"disclose": 1},
        {"message": "   "},
        {"private_material": str(uuid4())},
        {"owner": "other"},
        {"line": 2},
    ]:
        cmd = dict(
            operation=str(uuid4()),
            expected=1,
            digest="0" * 64,
            support=str(uuid4()),
            message="请核对代码",
            disclose=True,
        )
        assert (await u.post(path, json=cmd | extra)).status_code == 422
    for table in (
        "graph_feedback",
        "graph_feedback_step",
        "outbox_message",
        "user_data_read",
        "user_data_run_grant",
    ):
        assert not await sql(db, f"SELECT count(*) FROM {table}")


async def approved(api, editor, db, world, monkeypatch):
    c, actor = editor
    u, state = use_library(api, world, monkeypatch)
    writer, reviewer, p, source = await graph(editor, db, world, monkeypatch)
    original = await decide_both(c, actor, reviewer, source, p)
    await dispatch(db, original)
    link = RELATIONS + "/" + original["assertion"]
    current = (await u.get(link)).json()
    report = dict(
        operation=str(uuid4()),
        expected=current["revision"],
        digest=current["digest"],
        support=current["evidence"][0]["id"],
        message="请核对生效日",
        disclose=True,
    )
    return u, state, writer, reviewer, original, link, report


def reply(thread, message, action=None, assignment=None):
    values = dict(
        operation=str(uuid4()),
        expected=thread["revision"],
        digest=thread["digest"],
        message=message,
        disclose=True,
    )
    return values | (dict(action=action, assignment=assignment) if action else {})


async def posted(client, path, body):
    result = await client.post(path, json=body)
    assert result.status_code == 200, result.text
    return result.json()


async def test_feedback_changes_no_relation_and_confirms_one_receipt_per_side(
    api, editor, db, world, registry, monkeypatch
):
    import asyncio
    from uuid import UUID

    from test_drop_legacy_data_db import refuses_downgrade

    from app.interfaces.http.internal.owner_amendments import page

    c, actor = editor
    u, state, writer, reviewer, original, link, report = await approved(
        api, editor, db, world, monkeypatch
    )
    before = (await u.get(link)).json()
    new = link + "/feedback"
    for diff in (
        dict(support=str(uuid4())),
        dict(digest="0" * 64),
        dict(expected=1),
        dict(operation=original["operation"]),
    ):
        assert (await u.post(new, json=report | diff)).status_code == 409
    assert not await sql(db, "SELECT count(*) FROM graph_feedback")
    a, b = await asyncio.gather(*(posted(u, new, report) for _ in range(2)))
    assert a == b and a["revision"] == 1 and a["domain"] == DOMAIN
    assert (
        await u.post(new, json=report | dict(message="另一问题"))
    ).status_code == 409
    assert await sql(db, "SELECT count(*) FROM graph_feedback_step") == 1
    assert not await sql(
        db,
        "SELECT count(*) FROM outbox_message "
        "WHERE topic='knowledge.object_feedback.v1'",
    )
    path = MINE + "/" + a["feedback"]
    desk = DESK + "/" + a["feedback"]
    receipt = ROOT + "/feedback-receipts/" + a["operation"]
    assert (await u.get(receipt)).json() == a
    assert (
        await c.get(BASE + "/feedback-receipts/" + a["operation"])
    ).status_code == 404
    state["user"] = "bob"
    assert (await u.get(MINE)).json()["items"] == []
    assert (await u.get(path)).status_code == (await u.get(receipt)).status_code == 404
    state["user"] = "alice"
    active = (await c.get(desk)).json()
    assert active["history"][0]["message"] == report["message"]
    assert active["current"]["revision"] == report["expected"]
    assert active["citation"]["id"] == report["support"]
    assert not active["changed"] and all(
        k not in str(active)
        for k in ("alice", "reviewer", report["operation"], "assignment")
    )
    assert (
        await c.post(desk, json=reply(active, "补充", "request", reviewer))
    ).status_code == 409
    one = reply(active, "核对中", "accept", reviewer)
    assert (await c.post(desk, json=one | dict(assignment=writer))).status_code == 409
    a, b = await asyncio.gather(
        c.post(desk, json=one), c.post(desk, json=one | dict(operation=str(uuid4())))
    )
    assert sorted([a.status_code, b.status_code]) == [200, 409]
    ack = (a if a.status_code == 200 else b).json()
    assert ack["domain"] == DOMAIN
    number = BASE + "/feedback-receipts/" + ack["operation"]
    assert (await c.get(number)).json() == ack
    assert (
        await u.get(ROOT + "/feedback-receipts/" + ack["operation"])
    ).status_code == 404
    state2 = (await c.get(desk)).json()
    request = reply(state2, "请标出时间区间", "request", reviewer)
    update = await posted(c, desk, request)
    assert await posted(c, desk, request) == update
    current = (await u.get(path)).json()
    assert [s["notice"] for s in current["history"]] == [None, "queued", "queued"]
    assert (await u.post(path, json=reply(active, "先前的页面"))).status_code == 409
    async with db() as session:
        assert not (await page("bob", session, 1, None)).items
        [item] = (await page("alice", session, 1, None)).items
        assert item.category == "object_feedback" and item.item_id == UUID(
            ack["feedback"]
        )
        assert (await page("alice", session, 1, item.item_id)).items == [item]
    answer = reply(current, "核对本年起点")
    state["user"] = "bob"
    assert (await u.post(path, json=answer)).status_code == 404
    state["user"] = "alice"
    assert (await posted(u, path, answer))["revision"] == 4
    async with db() as session:
        assert not (await page("alice", session, 1, None)).items
    received = (await c.get(desk)).json()
    resolve = reply(received, "已核对当期原文，记录保持不变。", "resolve", reviewer)
    assert (await posted(c, desk, resolve))["revision"] == 5
    assert (await c.get(DESK)).json()["items"] == []
    [closed] = (await c.get(DESK, params={"open_only": False})).json()["items"]
    assert closed["action"] == "resolve"
    assert (await u.get(link)).json() == before
    assert (await u.get(receipt)).json()["revision"] == 1
    assert (await u.get(path)).json()["history"][-1]["message"] == resolve["message"]
    assert await sql(db, "SELECT count(*) FROM graph_feedback_step") == 5
    assert (
        await sql(
            db,
            "SELECT count(*) FROM outbox_message "
            "WHERE topic='knowledge.object_feedback.v1'"
            " AND payload = jsonb_build_object('event',payload->>'event')"
            " AND payload ? 'event'",
        )
        == 3
    )
    assert await sql(db, "SELECT count(*) FROM graph_verdict") == 2
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")
    await refuses_downgrade(db, "0095", "retain public feedback")


async def test_feedback_rechecks_authority_and_an_unavailable_source(
    api, editor, db, world, registry, monkeypatch
):
    from test_object_assertions_db import applied, verdict

    c, actor = editor
    u, state, _, reviewer, original, link, report = await approved(
        api, editor, db, world, monkeypatch
    )
    ack = await posted(u, link + "/feedback", report)
    path = MINE + "/" + ack["feedback"]
    desk = DESK + "/" + ack["feedback"]
    first = (await c.get(desk)).json()
    cmd = reply(first, "开始核对", "accept", reviewer)
    await sql(db, "UPDATE graph_mandate SET can_review=false WHERE subject='reviewer'")
    assert (await c.post(desk, json=cmd)).status_code == 403
    assert (await c.get(desk)).status_code == 403
    assert (await c.get(DESK)).status_code == 403
    await sql(db, "UPDATE graph_mandate SET can_review=true WHERE subject='reviewer'")
    await applied(c, await verdict(c, reviewer, original, action="withdraw"))
    assert (await c.post(desk, json=cmd)).status_code == 409
    assert (
        await u.post(link + "/feedback", json=report | {"operation": str(uuid4())})
    ).status_code == 404
    for client, route in ((u, path), (c, desk)):
        item = (await client.get(route)).json()
        assert item["changed"] and item["current"] is None and item["citation"] is None
        assert item["history"][0]["message"] == report["message"]
    assert await sql(db, "SELECT count(*) FROM graph_feedback_step") == 1
    assert not await sql(
        db,
        "SELECT count(*) FROM outbox_message "
        "WHERE topic='knowledge.object_feedback.v1'",
    )
    assert (await posted(c, desk, reply(item, "已见撤证", "accept", reviewer)))[
        "revision"
    ] == 2


async def test_delivery_timeout_only_checks_original_even_after_the_owner_resumes(
    api, editor, db, world, registry, monkeypatch, inbox
):
    from test_standard_publication_db import message, runtime, step

    from app.infrastructure.repositories.object_feedback import NOTIFY

    c, _ = editor
    u, _, _, reviewer, _, link, report = await approved(
        api, editor, db, world, monkeypatch
    )
    case = (await posted(u, link + "/feedback", report))["feedback"]
    desk, mine = DESK + "/" + case, MINE + "/" + case
    current = (await c.get(desk)).json()
    accept = await posted(c, desk, reply(current, "已收", "accept", reviewer))
    event = accept["operation"]
    inbox.drop = True
    mid = await message(db, NOTIFY)
    with pytest.raises(TimeoutError):
        await runtime(db).consume(mid)
    original = inbox.receipts.pop(event)
    current = (await c.get(desk)).json()
    assert current["history"][-1]["notice"] == "queued"
    ask = await posted(c, desk, reply(current, "请核对", "request", reviewer))
    current = (await u.get(mine)).json()
    await posted(u, mine, reply(current, "已核对"))
    # The newer revision can supersede an unsent reminder, never a sent
    # operation whose outcome has not yet been observed.
    with pytest.raises(ValueError, match="Awaiting confirmation"):
        await runtime(db).consume(mid)
    inbox.receipts[event] = original
    assert await step(db, NOTIFY) == mid
    await step(db, NOTIFY)
    assert inbox.calls == [
        ("GET", event),
        ("POST", event),
        ("GET", event),
        ("GET", event),
        ("GET", ask["operation"]),
    ]
    current = (await u.get(mine)).json()
    assert [h["notice"] for h in current["history"]] == [
        None,
        "received",
        "outdated",
        None,
    ]
    assert current["revision"] == 4
