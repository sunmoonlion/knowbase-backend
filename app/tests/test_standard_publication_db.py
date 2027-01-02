"""A published mapping controls future work, never an unverified draft."""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import test_user_facts_db as facts
from sqlalchemy.exc import DBAPIError
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_public_originals_db import market_rule as market_rule
from test_standard_fields_db import FIELDS, correct
from test_standard_release_db import (
    RELEASE,
    REVIEW,
    check,
    impact,
    operator,
    proposed,
)
from test_standard_work_db import RECEIPT, SAVE, TRY, counts, submit, trial
from test_user_facts_db import world as world

from app.domain.user_data import Owner
from app.domain.user_facts import FactQuery
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.repositories import standard_work
from app.infrastructure.repositories.standard_batches import CALCULATE, DISPATCH


def complete(monkeypatch):
    original = facts.statements

    def rows(*args, **kwargs):
        raw = original(*args, **kwargs)
        raw.append(replace(raw[3], label="负债和所有者权益总计", page=85))
        return raw

    monkeypatch.setattr(facts, "statements", rows)


async def approved(editor, db, world, monkeypatch, *, all_subjects=False):
    complete(monkeypatch)
    client, user = editor
    draft, _ = await proposed(editor, db, world, monkeypatch, all_subjects=all_subjects)
    await operator(db, user)
    proposal = await impact(client, draft)
    review = await submit(client, REVIEW, check(proposal, accept=True))
    await operator(db, user, "publisher", review=False, publish=True)
    eligible = await impact(client, draft)
    assert eligible["review"] == review and eligible["can_publish"]
    return check(eligible, review=review["operation"])


async def test_release_rejects_a_different_review_without_writes(
    editor, db, world, monkeypatch, registry
):
    client, _ = editor
    publication = await approved(editor, db, world, monkeypatch)
    before = await counts(db)
    bad = await client.post(RELEASE, json=publication | dict(review=str(uuid4())))
    assert bad.status_code == 409, bad.text
    assert (await client.get(RECEIPT + publication["operation"])).status_code == 404
    assert before == await counts(db)
    assert await sql(db, "SELECT count(*) FROM standard_work") == 3


def runtime(db):
    return DurableTasks(db, handlers=get_delivery_handlers())


async def message(db, topic):
    return await sql(
        db,
        """SELECT id FROM outbox_message m
        WHERE topic=:topic AND NOT EXISTS(
          SELECT FROM inbox_message i WHERE i.message_id=m.id)
        ORDER BY created_at,id LIMIT 1""",
        topic=topic,
    )


async def step(db, topic):
    mid = await message(db, topic)
    assert mid
    assert await runtime(db).consume(mid)
    assert not await runtime(db).consume(mid)
    return mid


async def test_only_published_rules_map_new_disclosures_and_change_verified_readings(
    market_rule, editor, db, world, monkeypatch, registry
):
    client, user = editor
    command = await approved(editor, db, world, monkeypatch, all_subjects=True)
    before = await counts(db)
    for bad in ("editor", "verifier"):
        user.subject = bad
        assert (await client.post(RELEASE, json=command)).status_code == 403
    user.subject = "publisher"
    assert before == await counts(db)
    old = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert len(old) == 1 and old[0].period_end.year == 2024
    a, b = await asyncio.gather(*(submit(client, RELEASE, command) for _ in range(2)))
    assert a == b and a["total"] == 1 and a["revision"] != a["base"]
    assert registry.calls[-1].action == "publish"
    assert (await client.get(RECEIPT + a["operation"])).json() == a
    assert (
        await client.post(RELEASE, json=command | {"reason": "changed"})
    ).status_code == 409
    assert (
        await client.post(RELEASE, json=command | {"operation": str(uuid4())})
    ).status_code == 409
    assert (
        await sql(
            db, "SELECT count(*) FROM standard_recalculation WHERE state='pending'"
        )
        == 1
    )
    assert await sql(db, "SELECT count(*) FROM standard_publication") == 1
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert old == await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    _, _, fresh = await world.publish("600060.SH", 2300, 40, 2100)
    assert fresh.detail["mapping_rule"] == a["revision"]
    assert (
        len(
            await world.runs.query_market(
                Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
            )
        )
        == 3
    )
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2
    await step(db, DISPATCH)
    assert (
        await sql(db, "SELECT count(*) FROM standard_recalculation WHERE state='sent'")
        == 1
    )
    job = await message(db, CALCULATE)
    assert job
    applied = await asyncio.gather(*(runtime(db).consume(job) for _ in range(2)))
    assert sorted(applied) == [False, True]
    assert not await runtime(db).consume(job)
    assert (
        await sql(
            db, "SELECT count(*) FROM standard_recalculation WHERE state='applied'"
        )
        == 1
    )
    assert await sql(db, "SELECT count(*) FROM approved_reading WHERE current") == 2
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 3
    rows = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert len(rows) == 4
    assert sorted(r.value for r in rows) == [13000000, 15000000, 21000000, 23000000]
    fixed = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(ids=(old[0].ref.split(":")[1],))
    )
    assert len(fixed) == 1 and fixed[0].rendition_no == 1
    assert fixed[0].ref == old[0].ref and fixed[0].reading_status == "corrected"
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 2
    assert (await client.get(RECEIPT + a["operation"])).json() == a
    script = next((ROOT / "alembic/versions").glob("*_0058_standard_publication.py"))
    with pytest.raises(DBAPIError, match="cannot discard published"):
        async with db.begin() as s:
            await (await s.connection()).run_sync(_run, [script], "downgrade")
    assert (await client.get(RECEIPT + a["operation"])).json() == a


async def test_partial_recalculation_never_promotes_changed_or_revoked_evidence(
    market_rule, editor, db, world, monkeypatch, registry
):
    client, user = editor
    complete(monkeypatch)
    draft, _ = await proposed(editor, db, world, monkeypatch, all_subjects=True)
    await world.publish("600060.SH", 920, 900, 700)
    await correct(world, "600060.SH")
    hidden, _, _ = await world.publish("600061.SH", 400, 300, 100)
    _, _, damaged = await world.publish("600062.SH", 120, 100, 50)
    await world.publish("600063.SH", 910, 901, 830, ok=False)
    await operator(db, user)
    proposal = await impact(client, draft)
    assert proposal["total"] == 6
    review = await submit(client, REVIEW, check(proposal, accept=True))
    await operator(db, user, "publisher", review=False, publish=True)
    publication = await submit(
        client, RELEASE, check(proposal, review=review["operation"])
    )
    await step(db, DISPATCH)
    await sql(
        db, "UPDATE user_data_item SET disabled_at=now() WHERE id=:id", id=hidden.id
    )
    await sql(
        db,
        "UPDATE user_data_fact_raw SET value=value+1 "
        "WHERE rendition_id=:id AND ordinal=0",
        id=damaged.id,
    )
    for _ in range(6):
        await step(db, CALCULATE)
    assert (
        await sql(
            db, "SELECT count(*) FROM standard_recalculation WHERE state='applied'"
        )
        == 3
    )
    assert await sql(
        db,
        "SELECT jsonb_agg(reason ORDER BY reason) "
        "FROM standard_recalculation WHERE state='failed'",
    ) == ["balance", "original_rows", "unavailable"]
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 9
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 6
    assert await sql(db, "SELECT count(*) FROM approved_reading WHERE current") == 6
    rows = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert sorted(v.value for v in rows if v.period_end.year == 2025) == [
        15000000,
        16000000,
    ]
    assert (await client.get(RECEIPT + publication["operation"])).json() == publication


CONTROL = RELEASE.rsplit("/", 1)[0] + "/controls"


async def progress(client, release):
    response = await client.get(RELEASE + "/" + release["operation"])
    assert response.status_code == 200, response.text
    return response.json()


def command_for(current, action, **extra):
    return dict(
        publication=current["publication"],
        expected=current["last"],
        operation=str(uuid4()),
        action=action,
        reason="已逐项核对重算依据",
        **extra,
    )


async def test_pause_stops_only_unsent_and_retry_requires_a_recorded_failure(
    editor, db, world, monkeypatch, registry
):
    client, user = editor
    complete(monkeypatch)
    draft, _ = await proposed(editor, db, world, monkeypatch, all_subjects=True)
    for n in range(8):
        await world.publish(f"60010{n}.SH", 2300 + n, 40, 2100)
    await operator(db, user)
    proposal = await impact(client, draft)
    review = await submit(client, REVIEW, check(proposal, accept=True))
    await operator(db, user, "publisher", review=False, publish=True)
    release = await submit(client, RELEASE, check(proposal, review=review["operation"]))
    assert release["total"] == 9
    await step(db, DISPATCH)
    initial = await progress(client, release)
    [summary] = (await client.get(RELEASE)).json()["items"]
    assert summary["publication"] == release["operation"] == initial["last"]
    assert initial["rule"] == draft["rule"] and initial["row"] == draft["row"]
    assert initial["pending"] == 1 and initial["sent"] == 8 and initial["can_control"]
    before = await counts(db)
    sent = next(
        t
        for t in initial["items"]
        if t["state"] == "sent" and t["subject"] != "600519.SH"
    )
    unconfirmed = command_for(initial, "retry", failure=sent["attempt"])
    assert (await client.post(CONTROL, json=unconfirmed)).status_code == 409
    pause = command_for(initial, "pause")
    user.subject = "verifier"
    assert (await client.post(CONTROL, json=pause)).status_code == 403
    assert not (await progress(client, release))["can_control"]
    user.subject = "publisher"
    assert before == await counts(db)
    a, b = await asyncio.gather(*(submit(client, CONTROL, pause) for _ in range(2)))
    assert a == b and (await client.get(RECEIPT + a["operation"])).json() == a
    assert (
        await client.post(CONTROL, json=command_for(initial, "resume"))
    ).status_code == 409
    await sql(
        db,
        "UPDATE user_data_item SET disabled_at=now() WHERE id=:id",
        id=sent["material"],
    )
    for _ in range(8):
        await step(db, CALCULATE)
    assert not await message(db, DISPATCH)
    stopped = await progress(client, release)
    assert stopped["applied"] == 7 and stopped["failed"] == 1 and stopped["paused"]
    assert stopped["last"] == a["operation"] and stopped["pending"] == 1
    failure = next(t for t in stopped["items"] if t["state"] == "failed")
    assert not failure["material"] and not failure["name"] and not failure["can_retry"]
    resume = await submit(client, CONTROL, command_for(stopped, "resume"))
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    assert not await message(db, DISPATCH)
    now = await progress(client, release)
    assert now["last"] == resume["operation"] and now["applied"] == 8
    retry = command_for(now, "retry", failure=failure["attempt"])
    assert (await client.post(CONTROL, json=retry)).status_code == 409
    await sql(
        db,
        "UPDATE user_data_item SET disabled_at=NULL WHERE id=:id",
        id=sent["material"],
    )
    again = await progress(client, release)
    assert next(t for t in again["items"] if t["state"] == "failed")["can_retry"]
    retry = command_for(again, "retry", failure=failure["attempt"])
    x, y = await asyncio.gather(*(submit(client, CONTROL, retry) for _ in range(2)))
    assert x == y
    assert x["failed_reason"] == "unavailable"
    assert not await runtime(db).consume(UUID(sent["attempt"]))
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    done = await progress(client, release)
    assert done["applied"] == 9 and not done["failed"] and not done["pending"]
    assert not await message(db, DISPATCH)
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 9
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 18
    await sql(
        db, "UPDATE standard_authority SET can_publish=false WHERE subject='publisher'"
    )
    assert (await client.get(RECEIPT + x["operation"])).status_code == 403
    assert (await client.post(CONTROL, json=retry)).status_code == 403


async def restore_preview(client, release):
    response = await client.get(RELEASE + "/" + release["operation"] + "/rollback")
    assert response.status_code == 200, response.text
    return response.json()


async def test_rollback_rechecks_all_tables_and_does_not_revive_a_hidden_source(
    market_rule, editor, db, world, monkeypatch, registry
):
    client, user = editor
    command = await approved(editor, db, world, monkeypatch, all_subjects=True)
    release = await submit(client, RELEASE, command)
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    old = await progress(client, release)
    preview = await restore_preview(client, release)
    assert preview["restore"] == 1 and preview["waiting"] == 0
    blocked, _, _ = await world.publish("600060.SH", 500, 300, 200)
    _, _, fresh = await world.publish("600061.SH", 510, 300, 200)
    await sql(
        db, "UPDATE user_data_item SET disabled_at=now() WHERE id=:id", id=blocked.id
    )
    stale = command_for(old, "rollback", scope=preview["scope"])
    assert (await client.post(CONTROL, json=stale)).status_code == 409
    now = await restore_preview(client, release)
    assert (
        now["restore"] == 1 and now["waiting"] == 2 and now["scope"] != preview["scope"]
    )
    assert "600060" not in str(now)
    attempt = command_for(old, "rollback", scope=now["scope"])
    user.subject = "verifier"
    assert (await client.post(CONTROL, json=attempt)).status_code == 403
    user.subject = "publisher"
    before = await counts(db)
    a, b = await asyncio.gather(*(submit(client, CONTROL, attempt) for _ in range(2)))
    assert a == b and a["restore"] == 1 and a["waiting"] == 2
    assert (await client.get(RECEIPT + a["operation"])).json() == a
    assert before == await counts(db)
    assert (await progress(client, release))["reversed_by"] == a["operation"]
    assert await sql(db, "SELECT count(*) FROM approved_reading WHERE current") == 1
    assert await sql(db, "SELECT count(*) FROM standard_restoration") == 3
    rows = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert (
        len(rows) == 1
        and rows[0].rendition_no == 1
        and rows[0].reading_status == "current"
    )
    assert rows[0].period_end.year == 2024
    assert await sql(
        db, "SELECT count(*) FROM user_data_fact WHERE rendition_id=:id", id=fresh.id
    )
    _, _, after = await world.publish("600062.SH", 510, 300, 200)
    assert after.detail["mapping_rule"] == a["revision"] != release["revision"]
    rows = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert all(v.period_end.year == 2024 for v in rows) and len(rows) == 2
    assert not await message(db, DISPATCH)
    assert (
        await client.post(CONTROL, json=attempt | {"operation": str(uuid4())})
    ).status_code == 409


async def test_new_independent_publication_invalidates_preview_and_survives_rollback(
    market_rule, editor, db, world, monkeypatch, registry
):
    client, user = editor
    first = await submit(
        client, RELEASE, await approved(editor, db, world, monkeypatch)
    )
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    before = await restore_preview(client, first)
    status = await progress(client, first)
    user.subject = "editor"
    other, _, table = await world.publish("600085.SH", 1500, 300, 1300)
    [row] = (await client.get(FIELDS, params=dict(material=other.id))).json()["rows"]
    change = (await client.get(RECEIPT + first["draft"])).json()
    modified = await submit(
        client,
        SAVE,
        dict(
            operation=str(uuid4()),
            version=0,
            row=row["raw"]["id"],
            base=first["revision"],
            table_digest=table.sha256,
            meaning=change["meaning"],
            rule=change["rule"] | dict(subject="600085.SH"),
        ),
    )
    assert (await submit(client, TRY, trial(modified)))["passed"]
    user.subject = "verifier"
    proposal = await impact(client, modified)
    decision = await submit(client, REVIEW, check(proposal, accept=True))
    user.subject = "publisher"
    second = await submit(
        client, RELEASE, check(proposal, review=decision["operation"])
    )
    outdated = command_for(status, "rollback", scope=before["scope"])
    assert (await client.post(CONTROL, json=outdated)).status_code == 409
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    now = await restore_preview(client, first)
    assert now["base"] == second["revision"] and now["restore"] == 1
    await submit(client, CONTROL, command_for(status, "rollback", scope=now["scope"]))
    assert not (await progress(client, second))["reversed_by"]
    rows = await world.runs.query_market(
        Owner("alice", "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    [kept] = [r for r in rows if r.period_end.year == 2025]
    assert kept.rendition_no == 2 and kept.value == 15000000
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2


async def test_rollback_leaves_dispatched_work_for_its_original_consumer(
    editor, db, world, monkeypatch, registry
):
    client, _ = editor
    first = await submit(
        client, RELEASE, await approved(editor, db, world, monkeypatch)
    )
    await step(db, DISPATCH)
    sent = await progress(client, first)
    proposal = await restore_preview(client, first)
    assert proposal["sent"] == 1 and proposal["restore"] == 0
    await submit(
        client, CONTROL, command_for(sent, "rollback", scope=proposal["scope"])
    )
    assert (await progress(client, first))["sent"] == 1
    await step(db, CALCULATE)
    assert (await progress(client, first))["superseded"] == 1
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 1
    assert not await message(db, DISPATCH)


async def test_progress_cannot_block_a_consumer_while_waiting_for_its_source(
    editor, db, world, monkeypatch, registry
):
    client, _ = editor
    first = await submit(
        client, RELEASE, await approved(editor, db, world, monkeypatch)
    )
    original = standard_work.source
    reached = asyncio.Event()
    proceed = asyncio.Event()

    async def blocked(*args, **kwargs):
        reached.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(standard_work, "source", blocked)
    pending = asyncio.create_task(progress(client, first))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        # Calculation locks the material, then serializes the end of the batch.
        # Readers must not have locked the batch before securing that material.
        assert await sql(
            db, "SELECT operation FROM standard_publication FOR UPDATE NOWAIT"
        )
    finally:
        proceed.set()
        await pending


@pytest.mark.parametrize("when", ["pending", "sent", "applied"])
async def test_withdraw_axis_stops_future_effects_without_replacing_the_receipt(
    market_rule, editor, db, world, monkeypatch, registry, when
):
    from test_meaning_work import WORK, act, commit_body, decide, inspect

    client, user = editor
    command = await approved(editor, db, world, monkeypatch, all_subjects=True)
    release = await submit(client, RELEASE, command)
    shown = await progress(client, release)
    assert shown["available"]
    pin = shown["meaning"]
    axis = pin["dimensions"][0]["axis"]
    event = await sql(
        db,
        "SELECT operation FROM semantic_action WHERE action='publish' AND version=:v",
        v=axis,
    )
    source = (await client.get(WORK + "/" + str(event))).json()
    change = decide(source, "block")
    first = await commit_body(client, change)
    if when != "pending":
        await step(db, DISPATCH)
        assert (await client.post(WORK, json=first)).status_code == 409
    if when == "applied":
        await step(db, CALCULATE)
    preview = await inspect(client, change)
    assert preview["usage"] == dict(
        version=axis,
        drafts=1,
        facts=int(when == "applied"),
        pending=int(when == "pending"),
        sent=int(when == "sent"),
    )
    before = await counts(db)
    blocked = await act(client, change)
    assert blocked["impact"]["usage_digest"] == preview["usage_digest"]
    assert await counts(db) == before
    assert not (await progress(client, release))["available"]
    if when != "applied":
        await step(db, DISPATCH if when == "pending" else CALCULATE)
        assert not await message(db, CALCULATE)
        assert (await progress(client, release))["superseded"] == 1
        assert await counts(db) == before
    else:
        desk = (await client.get(WORK, params={"operation": event})).json()
        assert desk["states"][0]["usage"] == preview["usage"]
        links = {"status": "all", "meaning": axis}
        result = await client.get(FIELDS, params=links)
        assert result.status_code == 200, result.text
        rows = result.json()["rows"]
        assert len(rows) == 2
        [fact] = [v for row in rows for v in row["results"]]
        assert fact["meaning"]["pin"] == pin and not fact["meaning"]["available"]
        assert fact["value"].startswith("15000000")
        assert not await world.runs.query_market(
            Owner("alice", "knowbench"), FactQuery(ids=(fact["id"],))
        )
        user.roles = ("knowbase.intake",)
        assert (await client.get(FIELDS, params=links)).status_code == 403
        user.roles = ("knowbase.standards",)
    query = FactQuery(codes=("IS.REVENUE",))
    rows = await world.runs.query_market(Owner("alice", "knowbench"), query)
    assert len(rows) == 1 and rows[0].period_end.year == 2024
    _, _, new = await world.publish("600060.SH", 2300, 40, 2100)
    assert new.detail["mapping_issues"]["meaning"] == 1
    assert len(await world.runs.query_market(Owner("alice", "knowbench"), query)) == 2
    await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    assert not (await client.get(WORK, params={"operation": event})).json()["states"][
        0
    ]["usage"]
    assert (await client.get(WORK + "/" + blocked["operation"])).json() == blocked
