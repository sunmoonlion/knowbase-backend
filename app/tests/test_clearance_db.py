"""A clearance receipt describes what actually happened to each original."""

from uuid import UUID, uuid4

import pytest
from disposal_support import request_clear
from intake_support import place_file
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_data import CSV
from test_user_runs_db import world as world
from web_transfer import append_entry, upload_entry

pytestmark = pytest.mark.asyncio


async def test_original_owner_must_confirm_fresh_impact_and_lookup_without_resubmitting(
    api, db
):
    client, _, _ = api
    m = (await upload_entry(client, "multi.csv"))["material"]["material_id"]
    await append_entry(client, m, CSV + b"2024,33\n")
    url = f"{WEB}/materials/{m}/removal"
    review = (await client.get(url)).json()
    op = str(uuid4())
    saved = await client.post(url, json=dict(operation=op, preview=review["preview"]))
    assert saved.status_code == 200, saved.text
    route = f"{WEB}/recycle/{op}"
    detail = (await client.get(route)).json()
    assert "clearance" in detail and detail["clearance"]["preview"] != review["preview"]
    confirm = detail["clearance"]
    assert [v["version"] for v in confirm["versions"] if v["effect"] == "erase"] == [
        1,
        2,
    ]
    data = dict(
        operation=str(uuid4()), action="clear", revision=1, preview=confirm["preview"]
    )
    assert (
        await client.post(route, json=dict(data, personal_info=True))
    ).status_code == 422
    assert (
        await client.post(route, json=dict(data, preview=review["preview"]))
    ).status_code == 409
    assert not await sql(db, "select count(*) from disposal_step")
    sent = await client.post(route, json=data)
    assert sent.status_code == 200, sent.text
    assert sent.json()["state"] == "clearing"
    receipt = await client.get(f"{WEB}/recycle/receipts/{data['operation']}")
    assert receipt.json() == sent.json()
    assert (await client.post(route, json=data)).json() == sent.json()
    locked = (await client.get(route)).json()
    assert not locked["recoverable"] and not locked["clearance"]
    assert [i["version"] for i in locked["steps"] if i["part"] == "original"] == [1, 2]
    assert all(i["state"] == "waiting" for i in locked["steps"])
    assert "object_key" not in str(locked)
    assert (
        await client.post(
            route, json=dict(operation=str(uuid4()), action="restore", revision=2)
        )
    ).status_code == 409


async def test_failed_settlement_rolls_back_marker_and_resumes_without_erase(
    world, db, monkeypatch
):
    from unittest.mock import AsyncMock

    from sqlalchemy.exc import IntegrityError

    from app.infrastructure.repositories.clearance_steps import advance

    material, version = await world.upload("alice")
    order = await request_clear(db, world, material)
    erase = AsyncMock(wraps=world.objects.erase)
    monkeypatch.setattr(world.objects, "erase", erase)
    marker = "SELECT purged_at FROM user_data_item WHERE id=:item"
    actions = "SELECT count(*) FROM disposal_action WHERE record=:k AND kind='settle'"
    await sql(
        db,
        "ALTER TABLE disposal_action ADD CONSTRAINT journal_offline "
        "CHECK (kind <> 'settle')",
    )
    now = world.lib.now()
    with pytest.raises(IntegrityError, match="journal_offline"):
        await advance(db, world.objects, now)
    assert version.object_key not in world.objects.data
    assert await sql(db, marker, item=UUID(material.id)) is None
    assert not await sql(db, actions, k=order.record)
    assert (
        await sql(
            db,
            "SELECT c.state FROM disposal_case c JOIN disposal_action a "
            "ON a.record=c.id "
            "WHERE c.id=:k AND a.operation=:op AND a.revision=c.revision",
            k=order.record,
            op=order.operation,
        )
        == "clearing"
    )

    await sql(db, "ALTER TABLE disposal_action DROP CONSTRAINT journal_offline")
    assert await advance(db, world.objects, now) == 1
    assert await advance(db, world.objects, now) == 0
    erase.assert_awaited_once()
    assert await sql(db, marker, item=UUID(material.id)) == now
    assert await sql(db, actions, k=order.record) == 1
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
        == "cleared"
    )


async def test_second_original_lost_reply_and_restart_check_only_its_key(
    world, db, monkeypatch
):
    from app.infrastructure.repositories.clearance_steps import advance

    m, v1 = await world.upload("alice")
    _, v2 = await place_file(
        db, world.lib, "alice", None, CSV + b"2024,2\n", base=(m.id, 1)
    )
    order = await request_clear(db, world, m)
    writes = []
    erase = world.objects.erase

    async def lose(key, tag):
        writes.append(key)
        await erase(key, tag)
        if key == v2.object_key:
            raise TimeoutError()

    monkeypatch.setattr(world.objects, "erase", lose)
    await advance(db, world.objects, world.lib.now())
    assert writes == [v1.object_key, v2.object_key]
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
        == "clearing"
    )
    assert (
        await sql(db, "SELECT count(*) FROM disposal_step WHERE state='unknown'") == 1
    )
    from datetime import timedelta

    await advance(db, world.objects, world.lib.now() + timedelta(hours=1))
    assert writes == [v1.object_key, v2.object_key]
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
        == "cleared"
    )
    assert not await sql(
        db,
        "SELECT count(*) FROM disposal_step WHERE state<>'cleared' "
        "AND part<>'relations'",
    )
    assert (
        await sql(db, "SELECT name FROM user_data_item WHERE id=:i", i=UUID(m.id))
        == "(cleared)"
    )


@pytest.mark.parametrize(
    "failure", ["before", "during", "after", "commit", "no_response"]
)
async def test_renewed_object_is_not_erased_and_only_failed_work_can_resume(
    world, db, monkeypatch, failure
):
    from datetime import timedelta

    from app.infrastructure.repositories import clearance_steps as worker

    m, v = await world.upload("alice")
    key = v.object_key
    order = await request_clear(db, world, m)
    now = world.lib.now()
    writes = []
    notes = []
    erase = world.objects.erase
    inspect = world.objects.identify
    mark = worker.mark

    async def fail_delete(k, tag):
        writes.append(k)
        if failure == "during":
            world.objects.data[k] = b"replacement"
        if failure == "no_response":
            raise TimeoutError
        await erase(k, tag)
        if failure == "after":
            world.objects.data[k] = b"replacement"
            raise TimeoutError

    async def check(k, digest):
        if not notes and failure == "before":
            notes.append("offline")
            raise TimeoutError
        return await inspect(k, digest)

    async def record(session, job, state, *args, **kwargs):
        await mark(session, job, state, *args, **kwargs)
        if not notes and failure == "commit" and state == "cleared":
            notes.append("rollback")
            raise RuntimeError("receipt not committed")

    monkeypatch.setattr(worker, "mark", record)
    monkeypatch.setattr(world.objects, "identify", check)
    monkeypatch.setattr(world.objects, "erase", fail_delete)
    if failure == "commit":
        with pytest.raises(RuntimeError, match="receipt not committed"):
            await worker.advance(db, world.objects, now)
    else:
        await worker.advance(db, world.objects, now)
    assert writes == ([] if failure == "before" else [key])
    for n in (1, 2):
        await worker.advance(db, world.objects, now + timedelta(hours=n))
    assert writes == [key]
    state = await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
    if failure in ("commit", "before"):
        assert state == "cleared" and key not in world.objects.data
    else:
        assert state == "clearing"
        assert world.objects.data[key] == (
            CSV if failure == "no_response" else b"replacement"
        )
        assert (
            await sql(db, "SELECT state FROM disposal_step WHERE part='original'")
            == "unknown"
        )


async def test_stop_after_first_edition_and_restore_only_surviving_versions(world, db):
    from app.application.dto.disposal import Restore, Stop
    from app.domain.user_data import UserDataError
    from app.infrastructure.repositories import clearance, clearance_steps, recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    m, v1 = await world.upload("alice")
    _, v2 = await place_file(
        db, world.lib, "alice", None, CSV + b"2024,4\n", base=(m.id, 1)
    )
    order = await request_clear(db, world, m)
    now = world.lib.now()
    assert await clearance_steps.advance(db, world.objects, now, limit=1) == 1
    assert v1.object_key not in world.objects.data
    cmd = Stop(operation=uuid4(), action="stop", revision=2)
    async with db() as s:
        out = await clearance.stop(Actions(s, "alice"), order.record, cmd, now)
        assert out.state == "stopped"
    async with db() as s:
        assert await clearance.stop(Actions(s, "alice"), order.record, cmd, now) == out
    await clearance_steps.advance(db, world.objects, now)
    assert v2.object_key in world.objects.data
    async with db() as s:
        detail = await recycle.detail(Actions(s, "alice"), order.record, now)
        assert detail.recoverable and [e.version for e in detail.versions] == [2]
    async with db() as s:
        assert (
            await recycle.restore(
                Actions(s, "alice"),
                order.record,
                Restore(operation=uuid4(), action="restore", revision=3),
                now,
                world.lib,
            )
        ).state == "restored"
    with pytest.raises(UserDataError):
        await world.lib.get("alice", m.id, version_no=1)
    assert [e.version_no for e in await world.lib.versions("alice", m.id)] == [2]
    assert (await world.lib.get("alice", m.id)).version.version_no == 2


async def test_expiry_scan_claims_once_and_yields_to_completed_restore(world, db):
    import asyncio
    from datetime import timedelta

    from disposal_support import into_bin

    from app.application.dto.disposal import Restore
    from app.infrastructure.repositories import clearance, recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    m, _ = await world.upload("alice")
    first = await into_bin(db, world.lib, "alice", m.id)
    due = world.lib.now() + timedelta(days=30)

    async def scan():
        async with db() as s, s.begin():
            return await clearance.expire(s, due)

    async with db() as s:
        await recycle.restore(
            Actions(s, "alice"),
            first.record,
            Restore(operation=uuid4(), action="restore", revision=1),
            due,
            world.lib,
        )
    assert await scan() is None
    other = await into_bin(db, world.lib, "alice", m.id)
    outcomes = await asyncio.gather(scan(), scan())
    [applied] = [r for r in outcomes if r]
    assert applied.record == other.record and applied.state == "clearing"
    assert not await scan()
    assert (
        await sql(db, "SELECT count(*) FROM disposal_step WHERE part='original'") == 1
    )


@pytest.mark.parametrize("cleaned", [True, False])
async def test_cache_waits_for_observed_chunk_absence(world, db, cleaned):
    from datetime import timedelta

    from app.infrastructure.repositories import staging_cleanup
    from app.infrastructure.repositories.clearance_steps import advance

    m, v = await world.upload("alice", clean_parts=cleaned)
    part = v.object_key.removesuffix("original") + "parts/0"
    if cleaned:
        assert part not in world.objects.data
        world.objects.data[part] = CSV
    assert world.objects.data[part] == CSV
    order = await request_clear(db, world, m)
    at = world.lib.now()
    await advance(db, world.objects, at)
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
        == "clearing"
    )
    assert v.object_key not in world.objects.data and part in world.objects.data
    if cleaned:
        # Even a stale scan flag is not permission to repeat an issued operation.
        await sql(db, "UPDATE library_upload SET cleaned=false")
        async with db() as session:
            assert (
                await staging_cleanup.clean(
                    session, at, world.objects, world.lib.prefix
                )
                == 0
            )
        assert world.objects.data[part] == CSV
        world.objects.data.pop(part)
    async with db() as session:
        assert (
            await staging_cleanup.clean(session, at, world.objects, world.lib.prefix)
            == 1
        )
    await advance(db, world.objects, at + timedelta(minutes=5))
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=order.record)
        == "cleared"
    )
    assert part not in world.objects.data


async def test_same_deadline_restore_and_scan_cannot_both_take_effect(world, db):
    import asyncio
    from datetime import timedelta

    from disposal_support import into_bin

    from app.application.dto.disposal import Restore
    from app.application.errors.exceptions import AppException
    from app.infrastructure.repositories import clearance, recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    m, _ = await world.upload("alice")
    first = await into_bin(db, world.lib, "alice", m.id)
    due = world.lib.now() + timedelta(days=30)

    async def restore():
        async with db() as s:
            try:
                return await recycle.restore(
                    Actions(s, "alice"),
                    first.record,
                    Restore(operation=uuid4(), action="restore", revision=1),
                    due,
                    world.lib,
                )
            except AppException as exc:
                assert exc.status_code == 409

    async def scan():
        async with db() as s, s.begin():
            return await clearance.expire(s, due)

    [outcome] = [x for x in await asyncio.gather(restore(), scan()) if x]
    assert outcome.state in ("restored", "clearing") and outcome.revision == 2
    assert await sql(db, "SELECT count(*) FROM disposal_action") == 2
    assert await sql(
        db, "SELECT count(*) FROM disposal_step WHERE part='original'"
    ) == int(outcome.state == "clearing")
    assert await sql(db, "SELECT deleted_at IS NULL FROM user_data_item") == (
        outcome.state == "restored"
    )


async def test_late_purchase_changes_confirmation_and_cannot_start_after_claim(api, db):
    from disposal_support import remove_from_web
    from sqlalchemy.exc import IntegrityError

    client, _, _ = api
    purchase = """INSERT INTO user_data_holding
        (id,subject,item_id,basis,license,version_no,ref,created_at)
        VALUES(:id,'bob',:item,'purchase','self',1,'tx-private',now())"""

    async def review(name):
        m = (await upload_entry(client, name, data=CSV + b"2025,12\n" * len(name)))[
            "material"
        ]["material_id"]
        removed = await remove_from_web(client, m)
        route = f"{WEB}/recycle/{removed['record']}"
        info = (await client.get(route)).json()
        data = dict(
            operation=str(uuid4()),
            action="clear",
            revision=1,
            preview=info["clearance"]["preview"],
        )
        return UUID(m), route, data

    key, route, data = await review("first.csv")
    await sql(db, purchase, id=uuid4(), item=key)
    answer = await client.post(route, json=data)
    assert answer.status_code == 409 and "tx-private" not in answer.text
    assert await sql(db, "SELECT count(*) FROM disposal_step") == 0
    assert (await client.get(route)).json()["clearance"]["versions"][0][
        "effect"
    ] == "release"
    other, path, command = await review("next.csv")
    assert (await client.post(path, json=command)).status_code == 200
    with pytest.raises(IntegrityError, match="version retirement already started"):
        await sql(db, purchase, id=uuid4(), item=other)
    assert not await sql(
        db,
        "SELECT count(*) FROM user_data_holding WHERE item_id=:x AND subject='bob'",
        x=other,
    )


async def test_restore_earlier_edition_never_reuses_a_cleared_number(
    world, db, monkeypatch
):
    from app.application.dto.disposal import Restore, Stop
    from app.domain.user_data import UserDataError
    from app.infrastructure.repositories import clearance, clearance_steps, recycle
    from app.infrastructure.repositories.disposal_actions import Actions
    from app.infrastructure.repositories.library_transfers import visible_versions

    m, first = await world.upload("alice")
    _, second = await place_file(
        db, world.lib, "alice", None, CSV + b"2024,4\n", base=(m.id, 1)
    )
    order = await request_clear(db, world, m)
    now = world.lib.now()
    identify = world.objects.identify

    async def wait_first(key, digest):
        if key == first.object_key:
            raise TimeoutError
        return await identify(key, digest)

    with monkeypatch.context() as patch:
        patch.setattr(world.objects, "identify", wait_first)
        await clearance_steps.advance(db, world.objects, now)
    assert (
        first.object_key in world.objects.data
        and second.object_key not in world.objects.data
    )
    async with db() as s:
        await clearance.stop(
            Actions(s, "alice"),
            order.record,
            Stop(operation=uuid4(), action="stop", revision=2),
            now,
        )
    async with db() as s:
        detail = await recycle.detail(Actions(s, "alice"), order.record, now)
        assert detail.recoverable and [e.version for e in detail.versions] == [1]
    async with db() as s:
        await recycle.restore(
            Actions(s, "alice"),
            order.record,
            Restore(operation=uuid4(), action="restore", revision=3),
            now,
            world.lib,
        )
    with pytest.raises(UserDataError):
        await world.lib.get("alice", m.id, version_no=2)
    doc = await world.lib.get("alice", m.id)
    assert doc.material.current_version == 1 and doc.version.sha256 == first.sha256
    async with db() as s:
        assert [
            r[1].version_no for r in await s.execute(visible_versions("alice"))
        ] == [1]
    _, next = await place_file(
        db, world.lib, "alice", None, CSV + b"2025,6\n", base=(m.id, 1)
    )
    assert next.version_no == 3 and next.object_key != second.object_key
    assert (await world.lib.get("alice", m.id)).material.current_version == 3
