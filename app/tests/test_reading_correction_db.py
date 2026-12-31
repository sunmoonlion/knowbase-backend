"""Correct the exact reading previously delivered, without repeating any processing."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_library_web_http import api as api
from test_standard_publication_db import (
    CONTROL,
    approved,
    command_for,
    message,
    progress,
    restore_preview,
    runtime,
    step,
)
from test_standard_release_db import RELEASE
from test_standard_release_db import registry as registry
from test_standard_work_db import submit
from test_user_facts_db import world as world

from app.application.dto.reading_notice import ENDPOINT, SCOPE, ReadingNotice
from app.domain.personal_table import TableWindow
from app.domain.user_facts import FactQuery
from app.domain.user_library import PUBLIC_OWNER
from app.domain.user_runs import GrantRequestItem, InputPin
from app.infrastructure.messaging import reading_inbox
from app.infrastructure.repositories import auth_user
from app.infrastructure.repositories.standard_batches import CALCULATE, DISPATCH

NOTIFY = "reading.correction.v1"


async def public_example(db, world, editor, monkeypatch):
    client, _ = editor
    command = await approved(editor, db, world, monkeypatch)
    material = await sql(db, "SELECT item_id::text FROM user_data_version")
    [alice, bob] = await world.lib.add_public_references(
        "knowfeed", material, 1, [("alice", "one"), ("bob", "two")]
    )
    window = TableWindow.model_validate(
        dict(
            sha256=await sql(db, "SELECT sha256 FROM user_data_version"),
            rendition_no=1,
            descending=False,
            limit=20,
            cursor=None,
            table_sha256=await sql(db, "SELECT sha256 FROM user_data_rendition"),
        )
    )
    seen = await world.lib.personal_table("alice", material, 1, window, alice.id)
    assert seen.rows
    await world.lib.personal_table("alice", material, 1, window, alice.id)
    release = await submit(client, RELEASE, command)
    return release, alice, bob, seen


async def test_only_the_reader_gets_one_separate_correction_after_approval(
    editor, db, world, monkeypatch, registry
):
    release, alice, bob, first = await public_example(db, world, editor, monkeypatch)
    count = "SELECT count(*) FROM outbox_message WHERE topic=:topic"
    await step(db, DISPATCH)
    assert not await sql(db, count, topic=NOTIFY)
    await step(db, CALCULATE)
    assert (
        await sql(
            db, "SELECT count(*) FROM standard_recalculation WHERE state='applied'"
        )
        == 1
    )
    assert await sql(db, count, topic=NOTIFY) == 1
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2


class Inbox:
    def __init__(self):
        self.receipts = {}
        self.calls = []
        self.drop = False
        self.change = False
        self.interrupt: Callable[[], Awaitable[None]] | None = None

    async def request_json(self, method, path, *, operation_id, json_body=None):
        self.calls.append((method, operation_id))
        if method == "GET":
            assert path == f"{ENDPOINT}/{operation_id}" and not json_body
            if self.interrupt:
                await self.interrupt()
            return self.receipts.get(
                operation_id, dict(event=operation_id, digest=None, state="absent")
            )
        assert method == "POST" and path == ENDPOINT
        notice = ReadingNotice.model_validate(json_body)
        assert str(notice.event) == operation_id and not self.receipts.get(operation_id)
        assert notice.owner in {"alice", "bob"}
        ack = dict(event=notice.event, digest=notice.digest(), state="received")
        self.receipts[operation_id] = ack
        if self.drop:
            raise TimeoutError
        return ack | {"digest": "0" * 64} if self.change else ack


@pytest.fixture
async def inbox(db, monkeypatch):
    monkeypatch.setattr(
        auth_user, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    for user in ("alice", "bob"):
        await auth_user.SqlUserDirectory().upsert(
            issuer="https://identity.example.test",
            subject=user,
            organization="sunmoon",
            surface="web",
            username=user,
            display_name=user,
            email=None,
            roles=[],
            scopes=[],
        )
    box = Inbox()

    def connect(prefix, scope, path):
        assert prefix == "KNOWSERVICE_READING_NOTICE_SERVICE_"
        assert scope == SCOPE and path == ENDPOINT
        return box

    monkeypatch.setattr(reading_inbox, "service_client", connect)
    return box


async def ready(editor, db, world, monkeypatch):
    result = await public_example(db, world, editor, monkeypatch)
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    return result


@pytest.mark.parametrize("lost", [True, False])
async def test_recover_by_event_only_then_check_each_open(
    editor, db, world, monkeypatch, registry, api, inbox, lost
):
    _, alice, _, first = await ready(editor, db, world, monkeypatch)
    client, state, _ = api
    event = await sql(db, "SELECT event::text FROM reading_correction")
    url = f"/api/web/v1/library/corrections/{event}"
    assert (await client.get(url)).status_code == 404
    mid = await message(db, NOTIFY)
    assert mid is not None
    inbox.drop = lost
    inbox.change = not lost
    with pytest.raises(TimeoutError if lost else ValueError):
        await runtime(db).consume(mid)
    assert await sql(db, "SELECT state FROM reading_correction") == "queued"
    assert (await client.get(url)).status_code == 404
    await step(db, NOTIFY)
    assert inbox.calls == [("GET", event), ("POST", event), ("GET", event)]
    r = await client.get(url)
    assert r.status_code == 200, r.text
    assert "no-store" in r.headers["cache-control"]
    body = r.json()
    assert (body["previous"], body["replacement"], body["current"]) == (1, 2, 2)
    assert body["holding_id"] == str(alice.id)
    assert (
        await sql(
            db,
            """SELECT r.sha256 FROM user_data_read r
        JOIN reading_correction c ON c.read_id=r.id
        WHERE r.id=:k AND c.event=:e AND r.reader='alice'""",
            k=body["read_id"],
            e=event,
        )
        == first.sha256
    )
    state["user"] = "bob"
    assert (await client.get(url)).status_code == 404
    state["user"] = "alice"
    await sql(db, "UPDATE user_data_holding SET ended_at=now() WHERE id=:k", k=alice.id)
    assert (await client.get(url)).status_code == 404
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
    script = next((ROOT / "alembic/versions").glob("*_0059_reading_correction.py"))
    with pytest.raises(RuntimeError, match="Retain reading correction"):
        async with db.begin() as s:
            await (await s.connection()).run_sync(_run, [script], "downgrade")


@pytest.mark.parametrize("withdraw", ["holding", "source"])
async def test_rechecks_before_post(
    editor, db, world, monkeypatch, registry, inbox, withdraw
):
    _, alice, _, _ = await ready(editor, db, world, monkeypatch)

    async def revoke():
        if withdraw == "holding":
            await sql(
                db,
                "UPDATE user_data_holding SET ended_at=now() WHERE id=:k",
                k=alice.id,
            )
        else:
            await sql(db, "UPDATE reading_attempt SET withdrawn_at=now()")

    inbox.interrupt = revoke
    await step(db, NOTIFY)
    assert [m for m, _ in inbox.calls] == ["GET"]
    assert await sql(db, "SELECT state FROM reading_correction") == "withdrawn"
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2
    assert not inbox.receipts


async def test_rollback_is_new_progress_and_skips_obsolete_delivery(
    editor, db, world, monkeypatch, registry, inbox, api
):
    release, alice, _, first = await ready(editor, db, world, monkeypatch)
    material = await sql(db, "SELECT item_id::text FROM user_data_version")
    window = TableWindow.model_validate(
        dict(
            sha256=first.sha256,
            rendition_no=2,
            table_sha256=await sql(
                db, "SELECT sha256 FROM user_data_rendition WHERE rendition_no=2"
            ),
        )
    )
    received = await world.lib.personal_table("alice", material, 1, window, alice.id)
    client, _ = editor
    preview = await restore_preview(client, release)
    control = command_for(
        await progress(client, release), "rollback", scope=preview["scope"]
    )
    await submit(client, CONTROL, control)
    assert await sql(db, "SELECT count(DISTINCT thread) FROM reading_correction") == 1
    assert await sql(db, "SELECT max(revision) FROM reading_correction") == 2
    await step(db, NOTIFY)
    await step(db, NOTIFY)
    assert len(inbox.receipts) == 1
    assert (
        await sql(db, "SELECT state FROM reading_correction WHERE revision=1")
        == "outdated"
    )
    [event] = inbox.receipts
    web, _, _ = api
    body = (await web.get(f"/api/web/v1/library/corrections/{event}")).json()
    assert (body["previous"], body["replacement"], body["current"]) == (2, 1, 1)
    assert body["read_id"] == str(received.read_id)
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1


@pytest.mark.parametrize("basis", ["public", "reference"])
async def test_reading_by_task_notifies_only_the_beneficiary_and_grants_no_new_rights(
    db, editor, world, registry, monkeypatch, inbox, api, basis
):
    client, _ = editor
    command = await approved(editor, db, world, monkeypatch)
    material = await sql(db, "SELECT item_id::text FROM user_data_version")
    digest = await sql(db, "SELECT sha256 FROM user_data_version")
    assert isinstance(material, str) and isinstance(digest, str)
    holding = None
    if basis == "reference":
        [entry] = await world.lib.add_public_references(
            "knowfeed", material, 1, [("bob", "acquired")]
        )
        holding = entry.id
    world.runs.now = lambda: datetime.now(UTC)
    grant = await world.runs.grant_by_user(
        "bob",
        "knowbench",
        "delegation",
        "job",
        [
            GrantRequestItem(
                InputPin(material, 1, digest),
                basis,
                PUBLIC_OWNER if basis == "public" else "reference",
            )
        ],
    )
    rows = await world.runs.query_facts(
        "knowbench", "worker", "bob", "job", FactQuery(codes=("IS.REVENUE",))
    )
    assert rows and all(r.rendition_no == 1 for r in rows)
    assert await sql(
        db, "SELECT reading->'ids' FROM user_data_read WHERE reader='worker'"
    ) == [r.ref for r in rows]
    await submit(client, RELEASE, command)
    await step(db, DISPATCH)
    await step(db, CALCULATE)
    await step(db, NOTIFY)
    [event] = inbox.receipts
    assert await sql(db, "SELECT owner_subject FROM reading_correction") == "bob"
    web, state, _ = api
    url = f"/api/web/v1/library/corrections/{event}"
    assert (await web.get(url)).status_code == 404
    state["user"] = "bob"
    r = await web.get(url)
    assert r.status_code == 200, r.text
    assert r.json()["holding_id"] == holding
    await sql(
        db,
        "UPDATE user_data_run_grant SET revoked_at=now(),revoke_reason='withdrawn'"
        " WHERE id=:g",
        g=grant.id,
    )
    assert (await web.get(url)).status_code == 404
    assert await sql(
        db, "SELECT count(*) FROM user_data_holding WHERE subject='bob'"
    ) == int(bool(holding))
