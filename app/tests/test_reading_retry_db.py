"""An assigned reviewer can requeue exactly one confirmed failed reading."""

import asyncio
from uuid import uuid4

import pytest
from intake_support import place_file
from original_sample import private_origin, report_origin
from reading_support import choose, incoming
from sqlalchemy.exc import DBAPIError
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_origin_review_db import assigned
from test_user_facts_db import report
from test_user_facts_db import world as world

from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.user_data import UserDataError
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.reading_decision import (
    Retry,
    RetryReceipt,
    decide,
    decision_receipt,
)
from app.infrastructure.repositories.reading_review import reading_review


async def failed(world, origin):
    lib = world.lib
    content = b"%PDF-1.7\nnew"
    if origin == "upload":
        item, _ = await place_file(world.db, lib, "alice", "sample.pdf", content)
        choice = await choose(lib, "alice", item.id, 1, "table")
        await lib.consent_processing("alice", item.id, 1, choice)
        [order] = await world.runs.pending_processing("knowfeed")
    elif origin == "collected":
        proof = private_origin()
        [row] = await lib.deliver_collected(
            "knowfeed",
            "test",
            "id",
            "sample.pdf",
            content,
            [{"subject": "alice", "item_ref": "confirmed:item-1"}],
            origin=proof,
        )
        order = incoming(row["material_id"], 1, proof, "table", owner="alice")
    else:
        proof = report_origin("600519.SH")
        item, _, _ = await lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            "ar-600519.SH",
            "sample.pdf",
            content,
            report("600519.SH"),
            origin=proof,
        )
        order = incoming(item.id, 1, proof, "table")
    grant = await world.runs.issue_processing("knowfeed", order)
    await world.runs.write_rendition(
        "knowfeed", grant.id, order.kind, order.rule, None, {"reason": "unreadable"}
    )
    return order


@pytest.mark.parametrize("origin", ["upload", "disclosure", "collected"])
async def test_confirmed_failure_has_no_dispatch_before_review(
    db, world, monkeypatch, origin
):
    order = await failed(world, origin)
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    async with db() as session, session.begin():
        view = await reading_review(Assigned(session, actor), case, 2)
    assert view.failed and view.operation == order.operation
    assert await world.runs.pending_processing("knowfeed") == []
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
    assert view.retryable


def request(order):
    return Retry(
        revision=2,
        operation=uuid4(),
        failed=order.operation,
        kind=order.kind,
        version=order.version_no,
        rule=order.rule,
        location="表格回执第 1 版",
        reason="已核对识别失败",
    )


async def submit(db, actor, case, decision):
    async with db() as session:
        receipt = await decide(Assigned(session, actor), case, decision)
        assert isinstance(receipt, RetryReceipt)
        return receipt


@pytest.mark.parametrize("origin", ["upload", "disclosure", "collected"])
async def test_simultaneous_approval_keeps_the_handoff_and_queues_one_kind(
    db, world, monkeypatch, origin
):
    order = await failed(world, origin)
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    decision = request(order)
    for changed in (
        dict(failed=uuid4()),
        dict(kind="pages"),
        dict(version=2),
        dict(rule="other"),
    ):
        with pytest.raises(AppException) as mismatch:
            await submit(db, actor, case, decision.model_copy(update=changed))
        assert mismatch.value.status_code == 409
    assert not await world.runs.pending_processing("knowfeed")
    first, second = await asyncio.gather(
        *(submit(db, actor, case, decision) for _ in range(2))
    )
    assert first == second and first.failed == order.operation
    with pytest.raises(AppException) as conflict:
        await submit(
            db, actor, case, decision.model_copy(update=dict(reason="改过理由"))
        )
    assert conflict.value.status_code == 409
    async with db() as session:
        assert (
            await decision_receipt(Assigned(session, actor), decision.operation)
            == first
        )
        other = actor.model_copy(update=dict(subject="other"))
        with pytest.raises(NotFoundError):
            await decision_receipt(Assigned(session, other), decision.operation)
    [queued] = await world.runs.pending_processing("knowfeed")
    assert queued == order.model_copy(update=dict(operation=first.queued))
    assert queued.operation != order.operation
    if queued.handoff:
        with pytest.raises(UserDataError):
            await world.runs.issue_processing(
                "knowfeed", queued.model_copy(update=dict(handoff=uuid4()))
            )
        with pytest.raises(UserDataError):
            await world.runs.issue_processing(
                "knowfeed", queued.model_copy(update=dict(operation=uuid4()))
            )
    grant = await world.runs.issue_processing("knowfeed", queued)
    assert not await world.runs.pending_processing("knowfeed")
    with pytest.raises(UserDataError):
        await world.runs.issue_processing("knowfeed", queued)
    await world.runs.write_rendition(
        "knowfeed", grant.id, queued.kind, queued.rule, None, {"reason": "still failed"}
    )
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2
    assert await sql(db, "SELECT count(*) FROM data_case WHERE closed_at IS NULL") == 1
    assert (
        await sql(db, "SELECT count(*) FROM data_case_event WHERE kind='resolved'") == 1
    )
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 2
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 2
    assert not await world.runs.pending_processing("knowfeed")


@pytest.mark.parametrize(
    "change", ["revoked", "reassigned", "owner_queued", "unknown", "disabled", "rule"]
)
async def test_stale_review_cannot_trigger_a_retry(db, world, monkeypatch, change):
    order = await failed(world, "upload")
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    decision = request(order)
    if change == "revoked":
        await sql(
            db,
            "UPDATE user_data_use SET withdrawn_at=now() "
            "WHERE id IN (SELECT basis FROM reading_attempt)",
        )
    elif change == "reassigned":
        await sql(
            db,
            "UPDATE data_case SET assignee=NULL,assigned_epoch=NULL,"
            "revision=revision+1",
        )
    elif change == "disabled":
        await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    elif change == "rule":
        await sql(db, "UPDATE reading_attempt SET rule='superseded'")
    else:
        choice = await choose(world.lib, "alice", order.material_id, 1, "table")
        await world.lib.consent_processing("alice", order.material_id, 1, choice)
        if change == "unknown":
            [queued] = await world.runs.pending_processing("knowfeed")
            await world.runs.issue_processing("knowfeed", queued)

    async def counts():
        return [
            await sql(db, f"SELECT count(*) FROM {table}")
            for table in (
                "reading_attempt",
                "data_case_event",
                "user_data_run_grant",
                "user_data_read",
                "user_data_rendition",
                "outbox_message",
            )
        ]

    before = await counts()
    with pytest.raises(AppException) as stopped:
        await submit(db, actor, case, decision)
    assert stopped.value.status_code in (409, 404)
    assert await counts() == before
    assert await sql(db, "SELECT count(*) FROM data_case WHERE closed_at IS NULL") == 1


async def test_concurrent_owner_and_staff_retry(db, world, monkeypatch):
    order = await failed(world, "upload")
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    choice = await choose(world.lib, "alice", order.material_id, 1, "table")
    replies = await asyncio.gather(
        submit(db, actor, case, request(order)),
        world.lib.consent_processing("alice", order.material_id, 1, choice),
        return_exceptions=True,
    )
    [error] = [e for e in replies if isinstance(e, Exception)]
    assert isinstance(error, (AppException, UserDataError))
    assert (
        error.status_code if isinstance(error, AppException) else error.status
    ) == 409
    [queued] = await world.runs.pending_processing("knowfeed")
    assert queued.kind == "table" and queued.operation != order.operation
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 1


async def test_reviewed_retry_round_trip_and_withdrawal(db, world, monkeypatch):
    script = next((ROOT / "alembic/versions").glob("*_0053_intake_retry.py"))

    async def migrate(direction):
        async with db() as session, session.begin():
            await (await session.connection()).run_sync(_run, [script], direction)

    order = await failed(world, "collected")
    await migrate("downgrade")
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    await migrate("upgrade")
    decision = request(order)
    receipt = await submit(db, actor, case, decision)
    assert receipt.status == "queued"
    [queued] = await world.runs.pending_processing("knowfeed")
    grant = await world.runs.issue_processing("knowfeed", queued)
    await world.lib.withdraw_processing("alice", order.material_id, 1, queued.operation)
    with pytest.raises(UserDataError) as stopped:
        await world.runs.write_rendition(
            "knowfeed", grant.id, queued.kind, queued.rule, None, {"reason": "late"}
        )
    assert stopped.value.status == 403
    with pytest.raises(DBAPIError, match="cannot discard reading retry evidence"):
        await migrate("downgrade")
    async with db() as session:
        saved = await decision_receipt(Assigned(session, actor), decision.operation)
    assert isinstance(saved, RetryReceipt)
    assert saved.queued == queued.operation and saved.status == "withdrawn"
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 1
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 2
    assert not await world.runs.pending_processing("knowfeed")
