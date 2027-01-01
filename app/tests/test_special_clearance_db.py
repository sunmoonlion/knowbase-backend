"""Only a separate, case-bound decision can authorize exceptional disposal."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from intake_support import place_file
from reading_support import choose
from test_access_review_db import ROOT, claim_review, person, problem, quality_case
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_reading_retry_db import failed
from test_user_runs_db import world as world

from app.application.errors.exceptions import NotFoundError
from app.domain.processing_order import CopyReceipt
from app.domain.user_data import UserDataError
from app.infrastructure.repositories import recycle, supply_checks
from app.infrastructure.repositories.clearance_steps import advance
from app.infrastructure.repositories.disposal_actions import (
    ERASE,
    RESTRICT,
    REVIEW,
    Actions,
)

pytestmark = pytest.mark.asyncio
ROUTE = f"{ROOT}/disposals"


async def opened(db, world, monkeypatch, *, collected=False, base=None):
    if collected:
        order = await failed(world, "collected")
        material = SimpleNamespace(id=order.material_id)
        case, actor = await quality_case(db, monkeypatch)
    else:
        case, actor, material, _ = await problem(db, world, monkeypatch, base=base)
    async with browser(db, actor) as c:
        response = await c.post(
            f"{ROOT}/cases/{case}/interventions",
            json=dict(operation=str(uuid4()), revision=2, reason="privacy"),
        )
        assert response.status_code == 200, response.text
    key = response.json()["case"]
    operator = await person(actor, "applicant", RESTRICT)
    await claim_review(operator, UUID(key))
    return material, key, operator


async def see(client, case):
    reply = await client.get(f"{ROUTE}/{case}", params=dict(revision=2))
    assert reply.status_code == 200, reply.text
    assert "private.pdf" not in reply.text and "alice" not in reply.text
    return reply.json()


def command(view, action, **fields):
    return dict(
        operation=str(uuid4()),
        revision=view["revision"],
        preview=view["preview"],
        action=action,
        **fields,
    )


async def deliver(c, case, cmd):
    results = await asyncio.gather(
        *(c.post(f"{ROUTE}/{case}", json=cmd) for _ in range(2))
    )
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    one, two = [r.json() for r in results]
    assert one == two
    assert (await c.get(f"{ROUTE}/receipts/{cmd['operation']}")).json() == one
    return one


async def test_private_application_is_not_approval_or_execution(world, db, monkeypatch):
    material, case, operator = await opened(db, world, monkeypatch)
    await world.lib.consent_processing(
        "alice",
        material.id,
        1,
        await choose(world.lib, "alice", material.id, 1, "text"),
    )
    async with browser(db, operator) as c:
        scope = await see(c, case)
        assert scope["special"] and not scope["special"]["changed"], scope["special"]
        assert scope["special"]["plan"]["reasons"] == ["processing"]
        until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        cmd = command(
            scope,
            "request_special",
            reason="privacy",
            authority="case-101",
            until=until,
            effect="release",
        )
        assert (
            await c.post(f"{ROUTE}/{case}", json=dict(cmd, personal_info=True))
        ).status_code == 422
        assert (await c.post(f"{ROUTE}/{case}", json=cmd)).status_code == 409
        assert not await sql(db, "select count(*) from disposal_case")
        pending = await world.lib.processing_items("alice", material.id, 1)
        [queued] = [x for x in pending if x.status == "queued"]
        assert queued.operation
        await world.lib.withdraw_processing("alice", material.id, 1, queued.operation)
        assert (await c.post(f"{ROUTE}/{case}", json=cmd)).status_code == 409
        scope = await see(c, case)
        assert scope["special"]["plan"]["effect"] == "erase", scope["special"]
        assert "processing_permission" in scope["versions"][0]["effects"]
        cmd.update(preview=scope["preview"], operation=str(uuid4()))
        record = await deliver(c, case, cmd)
        assert record["state"] == "review" and record["versions"] == [1]
    assert not await sql(db, "select count(*) from disposal_step")
    for role in (REVIEW, ERASE):
        denied = operator.model_copy(update={"roles": (role,)})
        async with browser(db, denied) as c:
            assert (
                await c.get(f"{ROUTE}/receipts/{cmd['operation']}")
            ).status_code == 404
    assert not await sql(
        db, "select count(*) from user_data_holding where ended_at is not null"
    )


async def buyer(db, material):
    await sql(
        db,
        """INSERT INTO user_data_holding
        (id,subject,item_id,basis,license,version_no,ref,created_at)
        VALUES(:id,'bob',:item,'purchase','self',1,'tx-private',now())""",
        id=uuid4(),
        item=UUID(str(material.id)),
    )


async def authorized(
    db,
    world,
    monkeypatch,
    *,
    purchase=False,
    later=False,
    effect="erase",
    collected=False,
    base=None,
):
    material, key, user = await opened(
        db, world, monkeypatch, collected=collected, base=base
    )
    if later:
        await place_file(
            db, world.lib, "alice", None, b"%PDF-1.7\nnext", base=(str(material.id), 1)
        )
    if purchase:
        await buyer(db, material)
    until = datetime.now(UTC) + timedelta(hours=1)
    async with browser(db, user) as c:
        scope = await see(c, key)
        assert scope["special"]["plan"]["effect"] == (
            "release" if purchase else "erase"
        )
        apply = command(
            scope,
            "request_special",
            reason="privacy",
            authority="case-2",
            effect="release" if purchase else "erase",
            until=until.isoformat(),
        )
        request = await deliver(c, key, apply)
        assert request["versions"] == [base[1] + 1 if base else 1]
        assert (
            await c.post(f"{ROUTE}/{key}", json=dict(apply, authority="other"))
        ).status_code == 409
    approval = request["next_case"]
    with pytest.raises(NotFoundError):
        await claim_review(user.model_copy(update={"roles": (REVIEW,)}), UUID(approval))
    approver = await person(user, "verifier", REVIEW)
    await claim_review(approver, UUID(approval))
    async with browser(db, approver) as c:
        view = await see(c, approval)
        assert view["special"]["application"] == request["mandate"]
        review = command(
            view,
            "approve",
            application=apply["operation"],
            reason="narrowed",
            effect=effect,
            until=(until - timedelta(minutes=5)).isoformat(),
        )
        expired = dict(
            review, until=(datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        )
        rejected = f"{ROUTE}/{approval}"
        assert (await c.post(rejected, json=expired)).status_code == 409
        assert (
            await c.post(rejected, json=dict(review, application=str(uuid4())))
        ).status_code == 403
        assert (
            await c.post(
                rejected,
                json=dict(review, until=(until + timedelta(minutes=5)).isoformat()),
            )
        ).status_code == 403
        if purchase:
            assert (
                await c.post(rejected, json=dict(review, effect="erase"))
            ).status_code == 403
        granted = await deliver(c, approval, review)
    assert granted["state"] == "approved"
    assert not await sql(db, "select count(*) from disposal_step")
    execute = granted["next_case"]
    for previous in [user, approver]:
        with pytest.raises(NotFoundError):
            await claim_review(
                previous.model_copy(update={"roles": (ERASE,)}), UUID(execute)
            )
    other = await person(user, "executor", ERASE)
    await claim_review(other, UUID(execute))
    async with browser(db, other) as c:
        view = await see(c, execute)
        assert view["special"]["approval"] == granted["mandate"]
        cmd = command(view, "execute", reason="confirmed", approval=review["operation"])
        assert (
            await c.post(
                f"{ROUTE}/{execute}", json=dict(cmd, approval=apply["operation"])
            )
        ).status_code == 403
    return material, execute, other, cmd


@pytest.mark.parametrize(
    "purchase,later,effect",
    [
        (False, False, "erase"),
        (False, True, "erase"),
        (True, True, "release"),
        (False, False, "release"),
    ],
)
async def test_only_the_requested_edition_and_personal_relation(
    db, world, monkeypatch, purchase, later, effect
):
    m, key, operator, cmd = await authorized(
        db, world, monkeypatch, purchase=purchase, later=later, effect=effect
    )
    before = world.objects.data.copy()
    async with browser(db, operator) as c:
        started = await deliver(c, key, cmd)
        assert started["state"] == "clearing"
        path = f"{ROUTE}/progress/{started['record']}"
        assert (await c.get(path)).json()["state"] == "clearing"
        async with db() as session:
            tracking = await recycle.detail(
                Actions(session, "alice"), UUID(started["record"]), datetime.now(UTC)
            )
            assert not tracking.stoppable and not tracking.recoverable
            assert not tracking.history and tracking.kind == "special"
            assert tracking.clearance is None
            assert "case-2" not in tracking.model_dump_json()
        async with db() as session:
            with pytest.raises(NotFoundError):
                await recycle.detail(
                    Actions(session, "bob"), UUID(started["record"]), datetime.now(UTC)
                )
        await advance(db, world.objects, datetime.now(UTC))
        info = (await c.get(path)).json()
        assert info["state"] == ("retained" if effect == "release" else "cleared"), info
        assert {x["version"] for x in info["steps"]} == {1}
        assert (await c.get(f"{ROUTE}/receipts/{cmd['operation']}")).json() == started
    with pytest.raises(UserDataError):
        await world.lib.download("alice", None, m.id, 1)
    if later:
        assert [v.version_no for v in await world.lib.versions("alice", m.id)] == [2]
        assert (await world.lib.download("alice", None, m.id, 2))[1].endswith(b"next")
    if effect == "release":
        assert world.objects.data == before
        assert not await sql(db, "SELECT sum(attempts) from disposal_step")
    else:
        assert len(world.objects.data) == len(before) - 1
    if purchase:
        assert (await world.lib.download("bob", None, m.id, 1))[1].endswith(b"private")


async def test_purchase_after_approval_invalidates_both_old_and_new_previews(
    db, world, monkeypatch
):
    m, key, operator, cmd = await authorized(db, world, monkeypatch)
    before = world.objects.data.copy()
    await buyer(db, m)
    async with browser(db, operator) as c:
        path = f"{ROUTE}/{key}"
        assert (await c.post(path, json=cmd)).status_code == 409
        scope = await see(c, key)
        assert scope["special"]["changed"]
        assert (
            await c.post(path, json=dict(cmd, preview=scope["preview"]))
        ).status_code == 409
        verdict = await deliver(
            c, key, command(scope, "return_special", reason="changed")
        )
        assert verdict["state"] == "returned" and verdict["next_case"]
    assert not await sql(db, "SELECT count(*) from disposal_step")
    assert not await sql(
        db, "SELECT count(*) from user_data_holding where ended_at is not null"
    )
    assert world.objects.data == before


async def test_approval_expires_while_waiting_no_dispatch_or_duplicate_plan(
    db, world, monkeypatch
):
    _, key, operator, cmd = await authorized(db, world, monkeypatch)
    async with browser(db, operator) as c:
        start = await deliver(c, key, cmd)
    record = UUID(start["record"])
    issued = "select array_agg(operation order by operation) from disposal_step"
    pins = await sql(db, issued)
    assert isinstance(pins, list) and pins
    before = world.objects.data.copy()
    after = datetime.now(UTC) + timedelta(hours=2)
    await advance(db, world.objects, after)
    assert before == world.objects.data
    assert not await sql(db, "select sum(attempts) from disposal_step")
    assert await sql(db, "select state from disposal_case") == "held"
    assert not await advance(db, world.objects, after)
    review = await sql(
        db,
        "select id from disposal_review where record=:r and reason='privacy' "
        "and id in(select id from data_case where closed_at is null)",
        r=record,
    )
    assert review
    with pytest.raises(NotFoundError):
        await claim_review(operator.model_copy(update={"roles": (RESTRICT,)}), review)
    new = await person(operator, "successor", RESTRICT)
    await claim_review(new, review)
    async with browser(db, new) as c:
        view = await see(c, review)
        assert view["record"] == str(record) and view["special"]["remaining"]
        assert len(view["special"]["remaining"]) == len(pins)
        newcmd = command(
            view,
            "request_special",
            effect="erase",
            authority="renewal-24",
            until=(after + timedelta(hours=2)).isoformat(),
            reason="privacy",
        )
        renew = await deliver(c, review, newcmd)
    assert renew["record"] == str(record)
    assert renew["mandate"]["operation"] == renew["operation"] != renew["record"]
    reviewer = await person(operator, "second-reviewer", REVIEW)
    next_case = UUID(renew["next_case"])
    await claim_review(reviewer, next_case)
    async with browser(db, reviewer) as c:
        view = await see(c, next_case)
        assert view["special"]["application"] == renew["mandate"]
        decision = await deliver(
            c,
            next_case,
            command(
                view,
                "approve",
                application=renew["operation"],
                effect="erase",
                until=newcmd["until"],
                reason="verified",
            ),
        )
    final = UUID(decision["next_case"])
    await claim_review(operator, final)
    async with browser(db, operator) as c:
        view = await see(c, final)
        result = await deliver(
            c,
            final,
            command(view, "resume", approval=decision["operation"], reason="confirmed"),
        )
    assert result["record"] == str(record)
    assert await sql(db, issued) == pins
    await advance(db, world.objects, after)
    assert await sql(db, "select state from disposal_case") == "cleared"
    assert await sql(db, "select sum(attempts) from disposal_step") == 1
    assert await sql(db, issued) == pins


async def test_issued_original_is_only_observed_after_expiry(db, world, monkeypatch):
    _, key, operator, cmd = await authorized(db, world, monkeypatch)
    async with browser(db, operator) as c:
        await deliver(c, key, cmd)
    erase = world.objects.erase
    calls = []

    async def lose(name, tag):
        assert not calls
        calls.append(name)
        await erase(name, tag)
        raise TimeoutError()

    monkeypatch.setattr(world.objects, "erase", lose)
    now = datetime.now(UTC)
    await advance(db, world.objects, now, limit=1)
    assert (
        await sql(db, "select state from disposal_step where part='original'")
        == "unknown"
    )
    await advance(db, world.objects, now + timedelta(hours=2))
    assert (
        await sql(db, "select state from disposal_step where part='original'")
        == "cleared"
    )
    assert await sql(db, "select state from disposal_case") == "held"
    assert len(calls) == 1


async def test_copy_still_pending_when_special_approval_expires(db, world, monkeypatch):
    _, key, operator, cmd = await authorized(db, world, monkeypatch, collected=True)
    async with browser(db, operator) as c:
        await deliver(c, key, cmd)
    async with db() as session:
        [check] = await supply_checks.pending(session, UUID(int=0), 10)
    before = world.objects.data.copy()
    now = datetime.now(UTC)
    assert await advance(db, world.objects, now) == 0
    assert await advance(db, world.objects, now + timedelta(hours=2)) == 1
    assert await sql(db, "SELECT state FROM disposal_case") == "held"
    async with db() as session:
        assert await supply_checks.pending(session, UUID(int=0), 10) == []
        assert not await supply_checks.receipt(session, check.operation)
    assert world.objects.data == before
    assert not await sql(db, "select sum(attempts) from disposal_step")
    late = CopyReceipt(
        check=check,
        delivery=uuid4(),
        generation=uuid4(),
        observed=now,
        state="cleared",
        retirement=uuid4(),
        keep_until=None,
    )
    after = now + timedelta(hours=3)
    async with db() as session:
        assert (
            await supply_checks.confirm(session, check.operation, late, after) == late
        )
        assert await supply_checks.receipt(session, check.operation) == late
    assert await advance(db, world.objects, after) == 0
    assert await sql(db, "SELECT state FROM disposal_case") == "held"
    assert world.objects.data == before


async def test_approval_lapses_after_intent_but_before_external_dispatch(
    db, world, monkeypatch
):
    from app.infrastructure.repositories import clearance_steps as worker

    _, key, operator, cmd = await authorized(db, world, monkeypatch)
    async with browser(db, operator) as c:
        await deliver(c, key, cmd)
    now = datetime.now(UTC)
    before = world.objects.data.copy()
    async with db() as session, session.begin():
        job = await worker.pick(session, now)
        assert job and job.part == "original"
        tag = await worker.prepare(session, job, world.objects, now)
        assert tag
    await worker.dispatch(db, job, world.objects, tag, now + timedelta(hours=2))
    assert world.objects.data == before
    assert await sql(db, "SELECT state FROM disposal_case") == "held"
    assert (
        await sql(db, "SELECT state FROM disposal_step WHERE part='original'")
        == "waiting"
    )
    assert not await advance(db, world.objects, now + timedelta(hours=3))


@pytest.mark.parametrize("effect", ["release", "erase"])
async def test_removing_the_current_edition_keeps_older_rights_and_numbering(
    db, world, monkeypatch, effect
):
    initial, one = await place_file(
        db, world.lib, "alice", "private.pdf", b"%PDF-1.7\nfirst"
    )
    base = (str(initial.id), 1)
    m, key, executor, cmd = await authorized(
        db, world, monkeypatch, base=base, effect=effect
    )
    async with browser(db, executor) as c:
        started = await deliver(c, key, cmd)
        assert started["versions"] == [2]
    await advance(db, world.objects, datetime.now(UTC))
    assert await sql(db, "SELECT state FROM disposal_case") == (
        "cleared" if effect == "erase" else "retained"
    )
    assert (await world.lib.get("alice", m.id)).version.sha256 == one.sha256
    with pytest.raises(UserDataError):
        await world.lib.download("alice", None, m.id, 2)
    _, third = await place_file(
        db, world.lib, "alice", None, b"%PDF-1.7\nthird", base=base
    )
    assert third.version_no == 3
    assert {v.version_no for v in await world.lib.versions("alice", m.id)} == {1, 3}
