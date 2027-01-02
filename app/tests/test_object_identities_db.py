"""A public identity requires its own source, time interval and independent review."""

from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_edition_selection_db import deliver
from test_object_rules_db import BASE, DOMAIN, allow, assign, change, command, post
from test_user_resolution_db import world as world

IDENTITIES = f"{BASE}/{DOMAIN}/identities"


async def test_no_implicit_public_identity_without_publication_and_source_scope(
    editor, db, world
):
    c, actor = editor
    assert (await c.get(IDENTITIES)).status_code == 403
    await assign(db, actor, "steward")
    await deliver(world, 1)
    await allow(db)
    view = await c.get(IDENTITIES)
    assert (
        view.status_code == 200
        and view.json()["items"] == []
        and view.json()["rule"] is None
    )
    assert not await sql(db, "SELECT count(*) FROM graph_identity")
    assert not await sql(db, "SELECT count(*) FROM graph_candidate")
    assert not await sql(
        db, "SELECT count(*) FROM outbox_message WHERE topic LIKE 'identity.%'"
    )
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


async def publish(editor, db):
    c, actor = editor
    await allow(db)
    writer = await assign(db, actor, "writer")
    await post(c, await command(c, change(writer)))
    reviewer = await assign(db, actor, "reviewer")
    event = await post(c, await command(c, change(reviewer, 1, "publish")))
    return writer, reviewer, event["operation"]


async def drain(db):
    from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
    from app.infrastructure.messaging.durable_tasks import DurableTasks

    worker = DurableTasks(db, handlers=get_delivery_handlers())
    ids = await sql(
        db,
        """SELECT array_agg(id ORDER BY created_at,id) FROM outbox_message
                       WHERE topic LIKE 'identity.%'""",
    )
    assert ids
    return [await worker.consume(key) for key in ids]


async def load(c, params=None):
    result = await c.get(IDENTITIES, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def request(key, **fields):
    return dict(
        operation=str(uuid4()),
        assignment=key,
        reason="依据原披露及登记期间核对",
        **fields,
    )


async def test_no_implicit_backfill_and_original_checkpoint_receipt(
    editor, db, world, registry
):
    c, actor = editor
    _, v, _ = await deliver(world, 1)
    _, reviewer, rule = await publish(editor, db)
    view = await load(c)
    assert view["items"] == [] and [
        s["edition"] for s in view["preview"]["editions"]
    ] == [str(v.id)]
    assert view["coverage"]["registered"] == 0
    assert not await sql(
        db, "SELECT count(*) FROM outbox_message WHERE topic LIKE 'identity.%'"
    )
    body = request(reviewer, rule=rule, digest=view["preview"]["digest"], action="scan")
    assert (
        await c.post(IDENTITIES, json=dict(body, owner="someone"))
    ).status_code == 422
    result = await c.post(IDENTITIES, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["coverage"]["queued"] == 1
    assert (await c.post(IDENTITIES, json=body)).json() == result.json()
    assert (await c.post(IDENTITIES, json=dict(body, reason="篡改"))).status_code == 409
    assert (
        await c.post(IDENTITIES, json=dict(body, operation=str(uuid4())))
    ).status_code == 409
    assert await drain(db) == [True]
    assert await drain(db) == [False]
    receipt = await c.get(BASE + "/identity-receipts/" + body["operation"])
    assert receipt.json()["coverage"]["examined"] == 1
    assert (await load(c))["preview"]["editions"] == []
    actor.subject = "writer"
    assert (
        await c.get(BASE + "/identity-receipts/" + body["operation"])
    ).status_code == 404
    assert await sql(db, "SELECT count(*) FROM graph_candidate") == 1
    assert not await sql(db, "SELECT count(*) FROM graph_identity")
    assert not await sql(db, "SELECT count(*) FROM user_data_read")


async def test_single_new_edition_checkpoint_and_no_foreign_domain(
    editor, db, world, registry
):
    c, actor = editor
    await publish(editor, db)
    _, v, _ = await deliver(world, 1)
    assert (await load(c))["coverage"]["queued"] == 1
    assert await drain(db) == [True]
    board = await load(c)
    (item,) = board["items"]
    assert (
        item["edition"] == str(v.id)
        and item["status"] == "pending"
        and not item["revision"]
    )
    scope = IDENTITIES + "/" + item["candidate"]
    resp = await c.get(scope)
    assert resp.status_code == 200, resp.text
    info = resp.json()
    assert info["source"]["field"] == "issuer"
    assert info["source"]["start"] and info["matched"] is None
    await sql(
        db,
        """INSERT INTO graph_mandate(subject,domain,assignment,can_review)
                VALUES('outsider','secondary',:key,true)""",
        key=uuid4(),
    )
    await sql(
        db,
        """INSERT INTO graph_source(domain,channel,kind)
                VALUES('secondary','channel','periodic')""",
    )
    actor.subject = "outsider"
    assert (await c.get(scope)).status_code == 403
    assert (await c.get(IDENTITIES.replace(DOMAIN, "secondary"))).json()["items"] == []
    assert (await c.get(scope.replace(DOMAIN, "secondary"))).status_code == 404


async def test_stop_before_worker_does_not_adopt_a_superseded_rule(
    editor, db, world, registry
):
    c, _ = editor
    _, reviewer, _ = await publish(editor, db)
    await deliver(world, 1)
    await post(c, await command(c, change(reviewer, 2, "retire")))
    assert await drain(db) == [True]
    assert await sql(db, "SELECT state FROM graph_scan") == "superseded"
    assert not await sql(db, "SELECT count(*) FROM graph_candidate")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")


async def compare(c, case, **params):
    resp = await c.get(IDENTITIES + "/" + case, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def file_case(editor, db, world):
    c, actor = editor
    writer, reviewer, _ = await publish(editor, db)
    await deliver(world, 1)
    await drain(db)
    actor.subject = "writer"
    (item,) = (await load(c))["items"]
    return writer, reviewer, item["candidate"]


def choice(grant, view, action="submit", **changes):
    params = {}
    if action == "submit":
        params["claim"] = {
            "label": "远山",
            "since": "2025-01-01T00:00:00+08:00",
            "precision": "year",
            "ending": "ongoing",
            **changes,
        }
    elif action != "withdraw":
        params["proposal"] = view["history"][0]["operation"]
    return request(
        grant,
        candidate=view["candidate"],
        expected=view["revision"],
        action=action,
        digest=view["digest"],
        **params,
    )


def amend(writer, case, label="长林", **values):
    after = choice(
        writer,
        case,
        label=label,
        basis=case["impact"]["current"]["operation"],
        **values,
    )
    return dict(after, impact=case["impact"]["digest"])


async def accept(c, body):
    response = await c.post(IDENTITIES, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def test_independent_review_concurrent_approval_link_and_withdrawal(
    editor, db, world, registry
):
    import asyncio

    from test_drop_legacy_data_db import refuses_downgrade

    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    initial = await compare(c, key)
    invalid = choice(writer, initial, since="2025-01-01T01:00:00+08:00")
    assert (await c.post(IDENTITIES, json=invalid)).status_code == 409
    body = choice(writer, initial)
    placed = await accept(c, body)
    assert placed["revision"] == 1 and not placed["identity"]
    assert (await c.post(IDENTITIES, json=body)).json() == placed
    assert (await c.post(IDENTITIES, json=dict(body, reason="不同"))).status_code == 409
    case = await compare(c, key)
    assert case["own"] and case["status"] == "submitted" and not case["matched"]
    assert (
        await c.post(IDENTITIES, json=choice(writer, case, "approve"))
    ).status_code == 403
    actor.subject = "reviewer"
    action = choice(reviewer, case, "approve")
    replies = await asyncio.gather(
        *(
            c.post(IDENTITIES, json=b)
            for b in (action, dict(action, operation=str(uuid4())))
        )
    )
    assert sorted(r.status_code for r in replies) == [200, 409], [
        r.text for r in replies
    ]
    approved = next(r.json() for r in replies if r.status_code == 200)
    calls = len(registry.calls)
    assert registry.calls[-1].action == "review"
    assert await accept(c, dict(action, operation=approved["operation"])) == approved
    assert len(registry.calls) == calls
    assert await sql(db, "SELECT count(*) FROM graph_identity") == 1
    assert await sql(db, "SELECT count(*) FROM graph_operation") == 2
    assert (
        await sql(
            db,
            "SELECT count(*) FROM outbox_message WHERE topic='identity.reconcile.v1'",
        )
        == 1
    )
    await drain(db)
    await deliver(world, 2)
    await drain(db)
    (item,) = (await load(c, dict(status="linked")))["items"]
    attached = await compare(c, item["candidate"])
    assert item["version"] == 2 and attached["matched"] == approved["identity"]
    assert not attached["own"] and attached["history"][0]["action"] == "link"
    assert await sql(db, "SELECT count(*) FROM graph_identity") == 1
    old = await compare(c, key)
    await accept(c, choice(reviewer, old, "withdraw"))
    assert (await compare(c, key))["status"] == "withdrawn"
    assert (await compare(c, item["candidate"]))["status"] == "pending"
    await drain(db)
    assert not (await load(c, dict(status="linked")))["items"]
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    assert not await sql(db, "SELECT count(*) FROM user_data_run_grant")
    await refuses_downgrade(db, "0093", "preserve identity decisions")


async def test_lost_assignment_during_check_does_not_apply(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key)))
    actor.subject = "reviewer"
    body = choice(reviewer, await compare(c, key), "approve")
    check = registry.request_json

    async def revoke(*args, **kwargs):
        await sql(db, "DELETE FROM graph_mandate WHERE subject='reviewer'")
        return await check(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", revoke)
    assert (await c.post(IDENTITIES, json=body)).status_code == 403
    assert not await sql(db, "SELECT count(*) FROM graph_identity")
    assert await sql(db, "SELECT count(*) FROM graph_operation") == 1
    assert not await sql(
        db, "SELECT count(*) FROM outbox_message WHERE topic='identity.reconcile.v1'"
    )


async def test_same_name_and_code_in_two_periods_do_not_merge(
    editor, db, world, registry
):
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    boundary = "2026-06-15T00:00:00+08:00"
    await accept(
        c,
        choice(
            writer,
            await compare(c, key),
            precision="day",
            ending="known",
            until=boundary,
        ),
    )
    actor.subject = "reviewer"
    first = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    await deliver(world, 2)
    await drain(db)
    actor.subject = "writer"
    (other,) = (await load(c, dict(status="pending")))["items"]
    view = await compare(c, other["candidate"])
    assert view["matched"] is None and not view["conflict"]
    assert view["references"][0]["identity"] == first["identity"]
    assert (await c.post(IDENTITIES, json=choice(writer, view))).status_code == 409
    assert (
        await c.post(IDENTITIES, json=choice(writer, view, basis=str(uuid4())))
    ).status_code == 409
    await accept(c, choice(writer, view, since=boundary, precision="day"))
    actor.subject = "reviewer"
    second = await accept(
        c, choice(reviewer, await compare(c, view["candidate"]), "approve")
    )
    assert second["identity"] != first["identity"]
    assert (await compare(c, key))["matched"] == first["identity"]
    assert (await compare(c, view["candidate"]))["matched"] == second["identity"]
    assert await sql(db, "SELECT count(*) FROM graph_identity") == 2


async def test_unknown_end_return_resubmit_and_reject_are_not_open_ended(
    editor, db, world, registry
):
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key), ending="unknown"))
    actor.subject = "reviewer"
    await accept(c, choice(reviewer, await compare(c, key), "approve"))
    await deliver(world, 2)
    await drain(db)
    actor.subject = "writer"
    (item,) = (await load(c, dict(status="pending")))["items"]
    case = await compare(c, item["candidate"])
    assert not case["matched"] and case["conflict"]
    support = case["references"][0]
    legacy = choice(writer, case, basis=support["operation"])
    assert (await c.post(IDENTITIES, json=legacy)).status_code == 409

    async def attach():
        preview = await compare(c, item["candidate"], identity=support["identity"])
        return amend(writer, preview, label="远山")

    await accept(c, await attach())
    actor.subject = "reviewer"
    await accept(c, choice(reviewer, await compare(c, item["candidate"]), "return"))
    actor.subject = "writer"
    await accept(c, await attach())
    actor.subject = "reviewer"
    await accept(c, choice(reviewer, await compare(c, item["candidate"]), "reject"))
    await drain(db)
    assert (await compare(c, item["candidate"]))["status"] == "rejected"
    assert not (await load(c, dict(status="linked")))["items"]


async def test_revoked_source_disappears_before_worker_or_replay(
    editor, db, world, registry
):
    c, _ = editor
    writer, _, key = await file_case(editor, db, world)
    stale = choice(writer, await compare(c, key))
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1]")
    assert (await c.post(IDENTITIES, json=stale)).status_code == 404
    assert (await c.get(IDENTITIES + "/" + key)).status_code == 404
    view = await load(c)
    assert not view["items"] and view["coverage"]["registered"] == 0
    assert not await sql(db, "SELECT count(*) FROM graph_operation")
    assert not await sql(db, "SELECT count(*) FROM user_data_read")


async def test_only_confirmed_unavailable_checkpoint_is_resumable(
    editor, db, world, registry
):
    c, _ = editor
    _, reviewer, rule = await publish(editor, db)
    _, edition, _ = await deliver(world, 1)
    await sql(db, "DELETE FROM graph_source")
    assert await drain(db) == [True]
    assert await sql(db, "SELECT state FROM graph_scan") == "unavailable"
    assert not (await load(c))["items"]
    await allow(db)
    offer = (await load(c))["preview"]
    assert [s["edition"] for s in offer["editions"]] == [str(edition.id)]
    req = request(reviewer, action="scan", rule=rule, digest=offer["digest"])
    await accept(c, req)
    assert not (await load(c))["preview"]["editions"]
    assert (await drain(db)).count(True) == 1
    assert len((await load(c))["items"]) == 1
    assert await sql(db, "SELECT count(*) FROM graph_scan") == 2
    assert not (await load(c))["preview"]["editions"]


async def test_backfill_rechecks_assignment_before_examining_any_origin(
    editor, db, world, registry
):
    c, actor = editor
    await deliver(world, 1)
    writer, reviewer, rule = await publish(editor, db)
    preview = (await load(c))["preview"]
    action = request(reviewer, action="scan", rule=rule, digest=preview["digest"])
    await accept(c, action)
    await sql(db, "DELETE FROM graph_mandate WHERE subject='reviewer'")
    await drain(db)
    assert not await sql(db, "SELECT count(*) FROM graph_candidate")
    actor.subject = "writer"
    current = await load(c)
    assert current["coverage"]["stopped"] == 1
    assert current["preview"]["editions"] == preview["editions"]
    await accept(
        c,
        request(writer, action="scan", rule=rule, digest=current["preview"]["digest"]),
    )
    await drain(db)
    checked = await load(c)
    assert len(checked["items"]) == 1 and checked["coverage"]["registered"] == 1


async def test_stop_after_public_transfer_hides_one_link_without_erasing_the_other(
    editor, db, world, registry
):
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key)))
    actor.subject = "reviewer"
    first = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    await deliver(world, 2)
    await drain(db)
    (item,) = (await load(c, dict(status="linked")))["items"]
    actor.subject = "writer"
    view = await compare(c, item["candidate"], identity=first["identity"])
    assert view["impact"]["current"]["operation"] == first["operation"]
    await accept(c, amend(writer, view, label="远山"))
    actor.subject = "reviewer"
    other = await accept(
        c, choice(reviewer, await compare(c, item["candidate"]), "approve")
    )
    assert other["identity"] == first["identity"]
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1]")
    await drain(db)
    visible = await compare(c, item["candidate"])
    assert visible["matched"] == other["identity"]
    assert [v["operation"] for v in visible["references"]] == [other["operation"]]
    assert (await c.get(IDENTITIES + "/" + key)).status_code == 404
    await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1,2]")
    assert not (await load(c))["items"]
    assert (await c.get(IDENTITIES + "/" + item["candidate"])).status_code == 404
    assert await sql(db, "SELECT count(*) FROM graph_identity") == 1


async def test_replaced_evidence_withdrawn_during_review_never_records_approval(
    editor, db, world, registry, monkeypatch
):
    c, actor = editor
    writer, reviewer, key = await file_case(editor, db, world)
    await accept(c, choice(writer, await compare(c, key)))
    actor.subject = "reviewer"
    command = choice(reviewer, await compare(c, key), "approve")
    check = registry.request_json

    async def revoke(*args, **kwargs):
        await sql(db, "UPDATE user_data_holding SET revoked_versions=ARRAY[1]")
        return await check(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", revoke)
    assert (await c.post(IDENTITIES, json=command)).status_code == 404
    assert not await sql(db, "SELECT count(*) FROM graph_identity")
    assert await sql(db, "SELECT count(*) FROM graph_operation") == 1
