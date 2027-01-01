"""A decision closes only the authorized scope, including already issued grants."""

import asyncio
from uuid import UUID, uuid4

import pytest
from display_support import set_display
from disposal_support import assigned_review, into_bin, restrict
from reading_support import claim
from test_access_review_db import ROOT, claim_review, person, problem
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_user_data import CSV
from test_user_runs_db import item
from test_user_runs_db import world as world

from app.application.dto.disposal import Restore
from app.application.dto.disposal_cases import Release
from app.domain.user_data import UserDataError
from app.infrastructure.repositories.disposal_actions import RESTORE, Actions
from app.infrastructure.repositories.disposal_cases import decide, inspect
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.recycle import restore

pytestmark = pytest.mark.asyncio


async def paired(world):
    sources = [
        await world.upload("alice", f"item{i}.csv", CSV + f"2024,{i}\n".encode())
        for i in range(2)
    ]
    for material, _ in sources:
        await set_display(world.lib, "alice", material.id, "knowbench")
    grant = await world.runs.grant_by_user(
        "alice",
        "knowbench",
        "delegation",
        "pair",
        [item(v, "display", "app:knowbench") for _, v in sources],
    )
    return grant, [m.id for m, _ in sources]


async def test_recycling_revokes_just_one_branch_even_after_restoration(world, db):
    grant, (first, other) = await paired(world)
    receipt = await into_bin(db, world.lib, "alice", first)

    async def read(key):
        return await world.runs.read("knowbench", "r", grant.id, key, 1, "content")

    assert (await read(other)).content
    with pytest.raises(UserDataError):
        await read(first)
    assert receipt.revision == 1
    async with db() as session:
        await restore(
            Actions(session, "alice"),
            receipt.record,
            Restore(action="restore", operation=uuid4(), revision=1),
            world.lib.now(),
            world.lib,
        )
    assert await world.lib.get("alice", first)
    assert not await world.lib.uses("alice", first)
    with pytest.raises(UserDataError):
        await read(first)
    assert (
        await sql(
            db, "SELECT count(*) FROM user_data_read WHERE grant_id=:id", id=grant.id
        )
    ) == 1


async def test_recycle_after_storage_read_before_delivery(world, db, monkeypatch):
    grant, (first, other) = await paired(world)
    fetch = world.objects.get

    async def remove_while_fetching(key):
        content = await fetch(key)
        await into_bin(db, world.lib, "alice", first)
        return content

    monkeypatch.setattr(world.objects, "get", remove_while_fetching)
    with pytest.raises(UserDataError, match="grant") as problem:
        await world.runs.read("knowbench", "r", grant.id, first, 1, "content")
    assert problem.value.code == "grant_inactive"
    assert not await sql(
        db, "SELECT count(*) FROM user_data_read WHERE grant_id=:id", id=grant.id
    )
    monkeypatch.setattr(world.objects, "get", fetch)
    assert (
        await world.runs.read("knowbench", "r", grant.id, other, 1, "content")
    ).content


async def referral(db, case, actor):
    path = f"{ROOT}/cases/{case}/interventions"
    async with browser(db, actor) as c:
        cmd = dict(operation=str(uuid4()), revision=2, reason="rights")
        first = await c.post(path, json=cmd)
        assert first.status_code == 200, first.text
        assert (await c.post(path, json=cmd)).json() == first.json()
        assert "private.pdf" not in first.text
        assert (await c.get(path, params=dict(revision=2))).json() == first.json()
        return UUID(first.json()["case"])


async def test_assigned_decision_revision_and_separate_restore(world, db, monkeypatch):
    case, actor, material, _ = await problem(db, world, monkeypatch)
    key = await referral(db, case, actor)
    operator = await person(actor, "restrictor", "knowbase.restrict")
    restorer = await person(actor, "restorer", "knowbase.restore_data")
    path = f"{ROOT}/disposals/{key}"
    async with browser(db, operator) as c:
        assert (await c.get(path, params=dict(revision=1))).status_code == 404
        await claim_review(operator, key)
        data = await c.get(path, params=dict(revision=2))
        assert data.status_code == 200, data.text
        assert "private.pdf" not in data.text and "alice" not in data.text
        scope = data.json()
        assert scope["material"] == str(material.id)
        cmd = dict(
            operation=str(uuid4()),
            revision=2,
            preview=scope["preview"],
            action="disable",
            reason="rights",
        )
        assert (
            await c.post(path, json=dict(cmd, personal_info=True))
        ).status_code == 422
        assert (await c.post(path, json=dict(cmd, revision=1))).status_code == 409
        results = await asyncio.gather(*(c.post(path, json=cmd) for _ in range(2)))
        assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
        assert results[0].json() == results[1].json()
        receipt = results[0].json()
        assert receipt["state"] == "restricted"
        assert (
            await c.get(f"{ROOT}/disposals/receipts/{cmd['operation']}")
        ).json() == receipt
        restore_id = UUID(receipt["next_case"])
    with pytest.raises(UserDataError):
        await world.lib.get("alice", material.id)
    path = f"{ROOT}/disposals/{restore_id}"
    await claim_review(restorer, restore_id)
    async with browser(db, restorer) as c:
        preview = (await c.get(path, params=dict(revision=2))).json()
        body = dict(
            operation=str(uuid4()),
            revision=2,
            preview=preview["preview"],
            reason="resolved",
            action="release",
        )
        assert (await c.post(path, json=dict(body, action="disable"))).status_code in (
            403,
            422,
        )
        done = await c.post(path, json=body)
        assert done.status_code == 200, done.text
        assert done.json()["state"] == "restored"
        assert (
            await c.get(f"{ROOT}/disposals/receipts/{cmd['operation']}")
        ).status_code == 404
    async with browser(db, operator) as c:
        trace = await c.get(f"{ROOT}/disposals/progress/{receipt['record']}")
        assert trace.status_code == 200, trace.text
        assert trace.json()["state"] == "restored"
        assert [event["action"] for event in trace.json()["updates"]] == [
            "release",
            "disable",
        ]
        assert (
            str(body["operation"]) not in trace.text and "private.pdf" not in trace.text
        )
    async with browser(db, actor) as c:
        verdict = await c.get(f"{ROOT}/cases/{case}/interventions?revision=2")
        assert verdict.json()["outcome"] == "released"
    assert await world.lib.get("alice", material.id)


async def release(db, lib, receipt):
    actor = await assigned_review(db, RESTORE, receipt.next_case, name="restorer")
    async with db() as session:
        view = (
            await inspect(
                Assigned(session, actor, duty=RESTORE), receipt.next_case, 2, lib.now()
            )
        ).view
    cmd = Release(
        action="release",
        operation=uuid4(),
        revision=2,
        preview=view.preview,
        reason="resolved",
    )
    async with db() as session:
        return await decide(
            Assigned(session, actor, duty=RESTORE), receipt.next_case, cmd, lib.now()
        )


async def test_only_one_reading_stops_and_release_never_reactivates_prior_grant(
    db, world
):
    m, v = await world.upload("alice", "news.pdf", b"%PDF-1.7\nsample", process=True)
    for kind, rule, body in (
        ("pages", "pages-pdfplumber-1", b'[{"page":1,"text":"page"}]'),
        ("text", "pdf-text-1", b"narrative"),
    ):
        order = await claim(world.runs, m.id, kind)
        await world.runs.write_rendition("knowfeed", order.id, kind, rule, body)
    await set_display(world.lib, "alice", m.id, "knowbench")

    async def issue(ref):
        return await world.runs.grant_by_user(
            "alice",
            "knowbench",
            "delegation",
            ref,
            [item(v, "display", "app:knowbench")],
        )

    async def read(grant, kind):
        return await world.runs.read_reading("knowbench", "r", grant.id, m.id, 1, kind)

    async def indexed():
        return await sql(
            db, "SELECT count(*) FROM indexable_text WHERE version=:v", v=v.id
        )

    grant = await issue("old")
    assert (await read(grant, "text")).text.body == "narrative" and await indexed() == 1
    decision = await restrict(db, world.lib, m.id, action="reading", value="text")
    assert decision.versions == [1] and await indexed() == 0
    with pytest.raises(UserDataError):
        await read(grant, "text")
    assert (await read(grant, "pages")).pages[0].text == "page"
    offers = await world.lib.processing_items("alice", m.id, 1)
    limited = next(i for i in offers if i.kind == "text")
    assert (
        limited.status == "restricted"
        and not limited.quote
        and not limited.can_withdraw
    )
    assert await world.runs.runs.current_reading(v.id, "text") is None
    assert not await world.runs.runs.rendition(v.id, "text", 1)
    assert await world.runs.runs.rendition(v.id, "pages", 1)
    during = await issue("issued-while-limited")
    assert (await read(during, "pages")).pages[0].text == "page"
    with pytest.raises(UserDataError):
        await read(during, "text")
    assert (await release(db, world.lib, decision)).state == "restored"
    with pytest.raises(UserDataError):
        await read(during, "text")
    assert await indexed() == 1
    with pytest.raises(UserDataError):
        await read(grant, "text")
    assert (await read(await issue("new"), "text")).text.body == "narrative"


async def test_purpose_only_for_reviewed_edition_and_new_grants(world, db):
    grant, (first, other) = await paired(world)
    material = await world.lib.get("alice", first)
    entry = item(material.version, "display", "app:knowbench")
    decision = await restrict(
        db, world.lib, first, action="purpose", value="delegation"
    )
    assert decision.versions == [1]
    with pytest.raises(UserDataError):
        await world.runs.read("knowbench", "r", grant.id, first, 1, "content")
    with pytest.raises(UserDataError) as e:
        await world.runs.grant_by_user(
            "alice", "knowbench", "delegation", "follow", [entry]
        )
    assert e.value.code == "use_restricted"
    assert (
        await world.runs.read("knowbench", "r", grant.id, other, 1, "content")
    ).content
    assert (await world.lib.get("alice", first)).version == material.version
    await release(db, world.lib, decision)
    with pytest.raises(UserDataError):
        await world.runs.read("knowbench", "r", grant.id, first, 1, "content")
    assert await world.runs.grant_by_user(
        "alice", "knowbench", "delegation", "fresh", [entry]
    )


@pytest.mark.parametrize("target", ["purchase", "show"])
async def test_disable_in_gap_before_a_new_relation(world, db, monkeypatch, target):
    m, _ = await world.upload("alice", "sale.csv", license_="sale", attest=True)
    repo = world.lib.repo
    write = "add_holding" if target == "purchase" else "add_use"
    original = getattr(repo, write)
    calls = []

    async def interleave(entry):
        calls.append(await restrict(db, world.lib, m.id))
        return await original(entry)

    monkeypatch.setattr(repo, write, interleave)
    with pytest.raises(UserDataError):
        if target == "purchase":
            await world.lib.purchase("alice", m.id, "bob", "late")
        else:
            await world.lib.show("alice", m.id, "market")
    assert len(calls) == 1
    assert not await repo.holdings_of("bob", m.id)
    assert not await repo.uses_of("alice", m.id)


async def test_staff_release_and_recycle_restore_have_separate_outcomes(db, world):
    from app.application.errors.exceptions import AppException

    m, _ = await world.upload("alice")
    recycled = await into_bin(db, world.lib, "alice", m.id)
    limited = await restrict(db, world.lib, m.id)

    async def recover():
        async with db() as session:
            return await restore(
                Actions(session, "alice"),
                recycled.record,
                Restore(action="restore", operation=uuid4(), revision=1),
                world.lib.now(),
                world.lib,
            )

    with pytest.raises(AppException):
        await recover()
    outcome, personal = await asyncio.gather(
        release(db, world.lib, limited), recover(), return_exceptions=True
    )
    assert not isinstance(outcome, BaseException) and outcome.state == "restored"
    if isinstance(personal, AppException):
        with pytest.raises(UserDataError):
            await world.lib.get("alice", m.id)
        personal = await recover()
    assert not isinstance(personal, BaseException) and personal.state == "restored"
    assert personal.record == recycled.record and personal.record != outcome.record
    assert await world.lib.get("alice", m.id)
