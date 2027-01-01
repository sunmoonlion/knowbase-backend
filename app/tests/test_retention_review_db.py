"""An expiry conflict stays attached to the owner's deletion, never a new erase."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from disposal_support import assigned_review, into_bin
from test_access_review_db import ROOT
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_user_runs_db import world as world

from app.infrastructure.repositories import clearance
from app.infrastructure.repositories.disposal_actions import ERASE

pytestmark = pytest.mark.asyncio
PATH = ROOT + "/disposals"


async def purchased(world):
    item, _ = await world.upload("alice", license_="sale", attest=True)
    await world.lib.purchase("alice", item.id, "bob", "purchase-1")
    return item


async def held(db, world):
    now = datetime.now(UTC)
    world.clock.now = now - timedelta(days=31)
    m = await purchased(world)
    saved = await into_bin(db, world.lib, "alice", m.id)
    world.clock.now = now

    async def due():
        async with db() as s, s.begin():
            return await clearance.expire(s, now)

    [decision] = [r for r in await asyncio.gather(due(), due()) if r]
    assert decision.record == saved.record and decision.state == "held"
    assert await due() is None
    case = await sql(
        db, "SELECT id FROM disposal_review WHERE record=:id", id=saved.record
    )
    assert case
    return m, saved.record, case, await assigned_review(db, ERASE, case)


async def inspect(client, case, revision=2):
    r = await client.get(f"{PATH}/{case}", params={"revision": revision})
    assert r.status_code == 200, r.text
    assert "alice" not in r.text and "bob" not in r.text
    return r.json()


async def test_due_review_explains_original_expiry_and_pinned_protection(db, world):
    _, record, case, actor = await held(db, world)
    async with browser(db, actor) as c:
        view = await inspect(c, case)
        assert view["record"] == str(record)
        assert view["source"] == "retention_review"
        hold = view["retention"]
        assert hold["origin"] == "expire"
        assert hold["plans"] == [
            {"version": 1, "effect": "release", "reasons": ["purchase"]}
        ]
        assert hold["next_review"] and not hold["notes"]


def decision(view, action, **more):
    return dict(
        action=action,
        operation=str(uuid4()),
        revision=view["revision"],
        preview=view["preview"],
        reason="rights",
        reference="dispute-120",
        **more,
    )


async def test_supplement_and_retain_update_the_same_case_without_disclosing_the_note(
    db, world
):
    from app.infrastructure.repositories import recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    _, record, case, actor = await held(db, world)
    async with browser(db, actor) as c:
        url = f"{PATH}/{case}"
        initial = await inspect(c, case)
        first = decision(initial, "supplement")
        r = await c.post(url, json=first)
        assert r.status_code == 200, r.text
        note = r.json()
        assert note["state"] == "held" and note["revision"] == 3
        assert note["note"]["reference"] == first["reference"]
        assert (await c.post(url, json=first)).json() == note
        assert (
            await c.post(url, json=dict(first, reference="other"))
        ).status_code == 409
        assert (await c.post(url, json=decision(initial, "proceed"))).status_code == 409
        latest = await inspect(c, case, 3)
        assert latest["retention"]["notes"] == [note["note"]]
        due = datetime.now(UTC) + timedelta(days=5)
        body = decision(latest, "retain", next_review=due.isoformat())
        assert (
            await c.post(url, json=dict(body, next_review="2025-03-10T01:00:00Z"))
        ).status_code == 409
        assert (
            await c.post(url, json=dict(body, personal_info=True))
        ).status_code == 422
        assert (
            await c.post(url, json=dict(body, reference="private words"))
        ).status_code == 422
        chosen = await c.post(url, json=body)
        assert chosen.status_code == 200, chosen.text
        proof = chosen.json()
        assert (await c.get(f"{PATH}/receipts/{body['operation']}")).json() == proof
        assert proof["state"] == "held" and proof["revision"] == 4
        assert (await c.get(f"{PATH}/progress/{record}")).json()["revision"] == 4
        held_view = await inspect(c, case, 4)
        assert held_view["retention"]["notes"][-1] == proof["note"]
        assert not held_view["retention"]["can_proceed"]
        assert (
            await c.post(url, json=decision(held_view, "proceed"))
        ).status_code == 409
    async with db() as s, s.begin():
        info = await recycle.detail(Actions(s, "alice"), record, datetime.now(UTC))
        assert info.review_at == due
        assert info.retention_reason == "rights" and info.recoverable
        assert "dispute-120" not in info.model_dump_json()
        assert not await clearance.expire(s, due + timedelta(days=2))
    assert await sql(db, "SELECT due_at FROM data_case WHERE id=:id", id=case) == due
    assert await sql(db, "SELECT count(*) FROM disposal_case") == 1
    assert await sql(db, "SELECT count(*) FROM disposal_action") == 4
    assert not await sql(db, "SELECT count(*) FROM disposal_step")


async def test_proceed_rechecks_preview_and_only_releases_the_owners_relationship(
    db, world
):
    from app.infrastructure.repositories.clearance_steps import advance

    material, record, case, actor = await held(db, world)
    stored = world.objects.data.copy()
    async with browser(db, actor) as c:
        view = await inspect(c, case)
        req = decision(view, "proceed")
        url = f"{PATH}/{case}"
        assert (await c.post(url, json=dict(req, effect="erase"))).status_code == 422
        assert (await c.post(url, json=dict(req, preview="a" * 64))).status_code == 409
        assert not await sql(db, "SELECT count(*) FROM disposal_step")
        responses = await asyncio.gather(c.post(url, json=req), c.post(url, json=req))
        assert [r.status_code for r in responses] == [200, 200]
        assert responses[0].json() == responses[1].json()
        assert responses[0].json()["record"] == str(record)
        assert responses[0].json()["state"] == "clearing"
        assert await advance(db, world.objects, datetime.now(UTC)) == 1
        assert (await c.get(f"{PATH}/progress/{record}")).json()["state"] == "retained"
    assert world.objects.data == stored
    assert (await world.lib.download("bob", None, material.id, 1))[1]
    assert await sql(db, "SELECT count(*) FROM disposal_case") == 1
    assert await sql(db, "SELECT count(*) FROM disposal_action") == 4
    assert await sql(db, "SELECT count(*) FROM disposal_step") == 2


async def restore(db, world, record, revision):
    from app.application.dto.disposal import Restore
    from app.infrastructure.repositories import recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    async with db() as s:
        return await recycle.restore(
            Actions(s, "alice"),
            record,
            Restore(operation=uuid4(), action="restore", revision=revision),
            datetime.now(UTC),
            world.lib,
        )


async def test_one_disposition_wins_between_owner_recovery_and_due_review(db, world):
    from app.application.errors.exceptions import AppException

    _, record, case, actor = await held(db, world)
    async with browser(db, actor) as c:
        body = decision(await inspect(c, case), "proceed")
        url = f"{PATH}/{case}"

        async def recover():
            try:
                assert (await restore(db, world, record, 2)).state == "restored"
                return True
            except AppException as error:
                assert error.status_code == 409
                return False

        restored, result = await asyncio.gather(recover(), c.post(url, json=body))
        assert result.status_code in ((404, 409) if restored else (200,)), result.text
        if restored:
            assert (
                await c.get(f"{PATH}/receipts/{body['operation']}")
            ).status_code == 404
        else:
            assert result.json()["state"] == "clearing"
        assert await sql(
            db, "SELECT closed_at IS NOT NULL FROM data_case WHERE id=:c", c=case
        )
    assert await sql(db, "SELECT count(*) FROM disposal_action") == 3
    assert await sql(db, "SELECT count(*) FROM disposal_step") == (0 if restored else 2)
    assert await sql(db, "SELECT deleted_at IS NULL FROM user_data_item") == restored


async def test_held_owner_can_restore_and_no_staff_decision_can_reopen_the_case(
    db, world
):
    _, record, case, actor = await held(db, world)
    async with browser(db, actor) as c:
        url = f"{PATH}/{case}"
        view = await inspect(c, case)
        wrong = decision(view, "disable")
        assert (await c.post(url, json=wrong)).status_code == 422
        del wrong["reference"]
        assert (await c.post(url, json=wrong)).status_code == 403
        later = datetime.now(UTC) + timedelta(days=2)
        req = decision(view, "retain", next_review=later.isoformat())
        proof = (await c.post(url, json=req)).json()
        next_view = await inspect(c, case, 3)
        assert (await restore(db, world, record, 3)).state == "restored"
        assert (await c.get(url, params={"revision": 3})).status_code in (404, 409)
        assert (
            await c.post(url, json=decision(next_view, "supplement"))
        ).status_code in (404, 409)
        assert (await c.get(f"{PATH}/receipts/{req['operation']}")).json() == proof
        info = (await c.get(f"{PATH}/progress/{record}")).json()
        assert info["state"] == "restored"
        assert [v["action"] for v in info["updates"]] == [
            "restore",
            "retain",
            "expire",
            "remove",
        ]
    assert await sql(db, "SELECT count(*) FROM disposal_action") == 4
    assert not await sql(db, "SELECT count(*) FROM disposal_step")
    assert not await sql(db, "SELECT review_at FROM disposal_case")


async def test_personal_clear_keeps_its_ceiling_after_the_underlying_rights_change(
    db, world
):
    from disposal_support import request_clear
    from intake_support import place_file
    from test_user_data import CSV

    material = await purchased(world)
    _, second = await place_file(
        db, world.lib, "alice", None, CSV + b"2024,4\n", base=(material.id, 1)
    )
    # An outstanding processing dependency on another version has no observed receipt.
    use = uuid4()
    await sql(
        db,
        """INSERT INTO user_data_use
        (id,subject,item_id,use,scope,version_no,created_at,created_via)
        VALUES(:id,'bob',:item,:use,'{}',2,now(),'user')""",
        id=use,
        item=material.id,
        use=f"processing:{second.id}",
    )
    first = await request_clear(db, world, material)
    assert first.state == "held"
    case = await sql(
        db, "SELECT id FROM disposal_review WHERE record=:id", id=first.record
    )
    actor = await assigned_review(db, ERASE, case)
    async with browser(db, actor) as c:
        url = f"{PATH}/{case}"
        view = await inspect(c, case)
        assert view["retention"]["origin"] == "clear"
        assert not view["retention"]["can_proceed"]
        assert [p["effect"] for p in view["retention"]["plans"]] == [
            "release",
            "review",
        ]
        assert (await c.post(url, json=decision(view, "proceed"))).status_code == 409
        assert not await sql(db, "SELECT count(*) FROM disposal_step")
        await sql(
            db,
            "UPDATE user_data_use SET withdrawn_at=clock_timestamp() WHERE id=:id",
            id=use,
        )
        cleared = await inspect(c, case)
        assert cleared["retention"]["can_proceed"]
        assert cleared["preview"] != view["preview"]
        await world.lib.revoke_purchase("alice", material.id, "bob", "purchase-1")
        assert (await c.post(url, json=decision(cleared, "proceed"))).status_code == 409
        assert not await sql(db, "SELECT count(*) FROM disposal_step")
        current = await inspect(c, case)
        assert [p["effect"] for p in current["retention"]["plans"]] == [
            "release",
            "erase",
        ]
        applied = await c.post(url, json=decision(current, "proceed"))
        assert applied.status_code == 200, applied.text
        assert applied.json()["record"] == str(first.record)
        assert (
            await sql(
                db,
                "SELECT count(*) FROM disposal_step "
                "WHERE part='original' AND state='waiting'",
            )
            == 1
        )
        assert await sql(
            db,
            "SELECT edition FROM disposal_step "
            "WHERE part='original' AND state='waiting'",
        ) == UUID(str(second.id))


async def test_new_impact_required_when_a_deferred_review_falls_due(db, world):
    from app.application.dto.disposal_cases import RetentionDecision
    from app.application.errors.exceptions import AppException
    from app.infrastructure.repositories import disposal_cases
    from app.infrastructure.repositories.intake_case import Assigned

    _, record, case, actor = await held(db, world)
    due = datetime.now(UTC) + timedelta(days=3)
    async with browser(db, actor) as c:
        view = await inspect(c, case)
        url = f"{PATH}/{case}"
        body = decision(view, "retain", next_review=due.isoformat())
        assert (await c.post(url, json=body)).status_code == 200
        early = await inspect(c, case, 3)
        assert not early["retention"]["can_proceed"]

    async def proceed(view):
        cmd = RetentionDecision.model_validate(decision(view, "proceed"))
        async with db() as s:
            return await disposal_cases.decide(
                Assigned(s, actor, duty=ERASE), case, cmd, due
            )

    with pytest.raises(AppException) as changed:
        await proceed(early)
    assert changed.value.code == "dependency_changed"
    async with db() as s:
        current = await disposal_cases.inspect(
            Assigned(s, actor, duty=ERASE), case, 3, due
        )
        assert current.view.retention.can_proceed
    result = await proceed(current.view.model_dump())
    assert (
        result.record == record and result.revision == 4 and result.state == "clearing"
    )
    assert await sql(db, "SELECT count(*) FROM disposal_case") == 1
    assert not await sql(db, "SELECT review_at FROM disposal_case")
    assert await sql(
        db, "SELECT closed_at IS NOT NULL FROM data_case WHERE id=:c", c=case
    )
