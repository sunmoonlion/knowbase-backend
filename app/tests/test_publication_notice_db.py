"""Publisher corrections never move an old reference or confer a new right."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from original_sample import report_origin
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_identity_db import send
from test_library_web_http import api as api
from test_public_originals_db import ask
from test_public_originals_db import open_world as open_world
from test_reading_correction_db import NOTIFY
from test_reading_correction_db import inbox as inbox
from test_standard_publication_db import message, runtime, step
from test_user_data import CSV

from app.domain.user_library import PUBLIC_OWNER

LINK = "/api/web/v1/library/corrections/"


async def test_reference_notice_lost_ack_and_independent_right_to_corrected_version(
    db, open_world, api, inbox
):
    world = open_world
    material, _, _ = await world.deliver(references=[("alice", "A"), ("alice", "B")])
    assert not await message(db, NOTIFY)
    updated = CSV + b"5,6\n"
    await world.deliver(updated, revision=2)
    await world.deliver(updated, revision=2)
    await send(world, report_origin(revision=2, handoff=uuid4()), data=updated)
    assert await sql(db, "SELECT count(*) FROM reading_correction") == 1
    key = await sql(db, "SELECT holding_id::text FROM reading_correction")
    event = await sql(db, "SELECT event::text FROM reading_correction")
    assert isinstance(event, str)
    web, state, _ = api
    assert (await web.get(LINK + event)).status_code == 404
    identifier = await message(db, NOTIFY)
    assert isinstance(identifier, UUID)
    inbox.drop = True
    with pytest.raises(TimeoutError):
        await runtime(db).consume(identifier)
    await step(db, NOTIFY)
    assert inbox.calls == [("GET", event), ("POST", event), ("GET", event)]
    received = await web.get(LINK + event)
    assert received.status_code == 200, received.text
    assert "no-store" in received.headers["cache-control"]
    assert received.json() == dict(
        event=event,
        kind="publication",
        material_id=material.id,
        version_no=1,
        holding_id=key,
        read_id=None,
        revised=None,
    )
    state["user"] = "bob"
    assert (await web.get(LINK + event)).status_code == 404
    state["user"] = "alice"
    [new] = await world.lib.add_public_references(
        "knowfeed", material.id, 2, [("alice", "C")]
    )
    await world.deliver(CSV + b"7,8\n", revision=3)
    assert (await web.get(LINK + event)).json()["revised"] == dict(
        version_no=2,
        holding_id=new.id,
    )
    await sql(db, "UPDATE user_data_holding SET ended_at=now() WHERE id=:id", id=new.id)
    assert (await web.get(LINK + event)).json()["revised"] is None
    await sql(db, "UPDATE user_data_holding SET ended_at=now() WHERE id=:id", id=key)
    # Another acquisition of the old version cannot reopen the withdrawn event.
    assert (await web.get(LINK + event)).status_code == 404
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 0
    assert await sql(db, "SELECT count(*) FROM reading_correction") == 2


@pytest.mark.parametrize("revoke", ["before", "after", "disabled"])
async def test_publication_notification_rechecks_its_exact_recipient(
    db, open_world, inbox, api, revoke
):
    _, _, [holding] = await open_world.deliver(references=[("alice", "A")])
    await open_world.deliver(CSV + b"4,5\n", revision=2)
    event = await sql(db, "SELECT event::text FROM reading_correction")
    assert isinstance(event, str)

    async def close() -> None:
        if revoke == "disabled":
            await sql(db, "UPDATE user_data_item SET disabled_at=now()")
        else:
            await sql(
                db,
                "UPDATE user_data_holding SET ended_at=now() WHERE id=:id",
                id=holding.id,
            )

    if revoke != "after":
        inbox.interrupt = close
    await step(db, NOTIFY)
    if revoke == "after":
        await close()
    else:
        assert inbox.calls == [("GET", event)]
        assert await sql(db, "SELECT state FROM reading_correction") == "withdrawn"
    assert (await api[0].get(LINK + event)).status_code == 404


async def test_only_actual_delegated_content_notifies_the_beneficiary(
    db, open_world, inbox, api
):
    world = open_world
    material, v1, _ = await world.deliver()
    world.runs.now = lambda: datetime.now(UTC)
    for user, what in (("alice", "format"), ("bob", "content")):
        grant = await world.runs.grant_by_user(
            user,
            "knowbench",
            "delegation",
            "job-" + user,
            ask(v1, "public", PUBLIC_OWNER),
        )
        await world.runs.read(
            "knowbench", "executor", grant.id, material.id, None, what
        )
    await world.deliver(CSV + b"8,9\n", revision=2)
    assert await sql(db, "SELECT count(*) FROM reading_correction") == 1
    assert await sql(db, "SELECT owner_subject FROM reading_correction") == "bob"
    await step(db, NOTIFY)
    [event] = inbox.receipts
    web, state, _ = api
    assert (await web.get(LINK + event)).status_code == 404
    state["user"] = "bob"
    response = await web.get(LINK + event)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["read_id"] and not data["holding_id"] and not data["revised"]
    await world.runs.release("knowbench", grant.id)
    assert (await web.get(LINK + event)).status_code == 404
    assert not await sql(
        db, "SELECT count(*) FROM user_data_holding WHERE subject IN ('alice','bob')"
    )
