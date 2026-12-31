"""Real PostgreSQL contention, replay, rollback and release at both desks."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.application.dto.data_desk import Change, DeskResult, Inspect, Queue, Receipt
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.domain.security.staff_policy import APP, VERSION
from app.infrastructure.repositories import auth_user
from app.infrastructure.repositories import data_desk as desk
from tests.test_auth_adapters import db as db

CURRENT = dict(policy=VERSION, nonce="a" * 32)


@pytest.mark.asyncio
async def test_assignment_race_replay_and_revocation(db, monkeypatch):
    for module in (desk, auth_user):
        monkeypatch.setattr(
            module, "get_postgres", lambda: SimpleNamespace(session_factory=db)
        )
    now = datetime.now(UTC)
    people = {}
    for subject in ("first", "other", "supervisor"):
        role = desk.SUPERVISOR if subject == "supervisor" else desk.DUTY
        account = await auth_user.SqlUserDirectory().upsert(
            issuer="https://identity.example.test",
            subject=subject,
            organization="sunmoon-staff",
            surface="admin",
            username=subject,
            email=None,
            display_name=subject,
            roles=[role],
            scopes=[],
        )
        p = Principal(
            issuer="https://identity.example.test",
            subject=subject,
            actor_type="user",
            surface="admin",
            audience=APP + "-admin",
            actor_id=account["id"],
            app=APP,
            session_epoch=account["session_epoch"],
            roles=(role,),
            policy_version=VERSION,
            authenticated_at=now,
            expires_at=now + timedelta(hours=1),
        )
        people[p.actor_id] = p

    async def verify(actor):
        return people[actor]

    def desk_login(p):
        return DeskResult(
            app=APP,
            assigned=p.roles,
            current=p.roles[0],
            operator=p.actor_id,
            at=now,
            **CURRENT,
        )

    async with db() as conn, conn.begin():
        case = await conn.scalar(
            text(
                "INSERT INTO data_case(source_id,source_state) "
                "VALUES(gen_random_uuid(),'failed') RETURNING id"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO data_case_event(case_id,revision,duty,kind) "
                "SELECT id,revision,duty,'received' FROM data_case"
            )
        )
    first, other, supervisor = people.values()
    one = Change(action="claim", case_id=case, operation=uuid4(), revision=1, **CURRENT)
    two = one.model_copy(update={"operation": uuid4()})
    results = await asyncio.gather(
        desk.process(desk_login(first), one, verify),
        desk.process(desk_login(other), two, verify),
        return_exceptions=True,
    )
    if isinstance(results[0], NotFoundError):
        results.reverse()
        first, other = other, first
        one, two = two, one
    assert results[0].receipt == one.operation
    assert isinstance(results[1], NotFoundError)
    lookup = Receipt(
        action="receipt", operation=one.operation, case_id=case, revision=1, **CURRENT
    )
    assert (await desk.process(desk_login(first), lookup, verify)).revision == 2
    with pytest.raises(NotFoundError):
        await desk.process(desk_login(other), lookup, verify)
    with pytest.raises(NotFoundError):
        await desk.process(
            desk_login(first), lookup.model_copy(update={"operation": uuid4()}), verify
        )
    again = await desk.process(desk_login(first), one, verify)
    assert again.receipt == one.operation and again.revision == 2
    with pytest.raises(AppException, match="Request rejected") as conflict:
        await desk.process(
            desk_login(first), one.model_copy(update={"revision": 2}), verify
        )
    assert conflict.value.code == "operation_conflict"
    inspect = Inspect(action="detail", case_id=case, revision=2, **CURRENT)
    with pytest.raises(NotFoundError):
        await desk.process(desk_login(other), inspect, verify)
    assert (
        await desk.process(desk_login(supervisor), inspect, verify)
    ).source_id is None
    change = Change(
        action="assign",
        recipient=other.actor_id,
        case_id=case,
        operation=uuid4(),
        revision=2,
        reason="handover",
        **CURRENT,
    )
    with pytest.raises(ForbiddenError):
        await desk.process(
            desk_login(supervisor),
            change.model_copy(update={"recipient": supervisor.actor_id}),
            verify,
        )
    # Break the event append after the row update. Both must roll back.
    async with db() as conn, conn.begin():
        await conn.execute(
            text(
                "ALTER TABLE data_case_event ADD CONSTRAINT block_assign "
                "CHECK (kind<>'assign')"
            )
        )
    with pytest.raises(DBAPIError):
        await desk.process(desk_login(supervisor), change, verify)
    assert (
        await desk.process(desk_login(first), inspect, verify)
    ).source_id is not None
    async with db() as conn, conn.begin():
        await conn.execute(
            text("ALTER TABLE data_case_event DROP CONSTRAINT block_assign")
        )
    assert (await desk.process(desk_login(supervisor), change, verify)).revision == 3
    with pytest.raises(NotFoundError):
        await desk.process(desk_login(first), inspect, verify)
    # Reassignment withholds details, but the original operator can trace the receipt.
    original = await desk.process(desk_login(first), lookup, verify)
    assert original.receipt == one.operation and original.source_id is None
    await desk.release_revoked(other, other.roles)
    await desk.release_revoked(other, ())
    await desk.release_revoked(other, ())
    with pytest.raises(AppException) as conflict:
        await desk.process(desk_login(supervisor), change, verify)
    assert conflict.value.code == "case_changed"
    view = Queue(action="queue", view="available", **CURRENT)
    assert (await desk.process(desk_login(other), view, verify)).items[0].revision == 4
    assert (
        await desk.process(
            desk_login(first), two.model_copy(update={"revision": 4}), verify
        )
    ).revision == 5
    async with db() as conn, conn.begin():
        await conn.execute(
            text("UPDATE auth_user SET session_epoch=session_epoch+1 WHERE id=:id"),
            {"id": first.actor_id},
        )
    await desk.release_revoked(
        first.model_copy(update={"session_epoch": first.session_epoch + 1}), first.roles
    )
    async with db() as conn:
        assert (
            await conn.execute(
                text(
                    "SELECT kind FROM data_case_event "
                    "WHERE notified_at IS NULL ORDER BY revision"
                )
            )
        ).scalars().all() == [
            "received",
            "claim",
            "assign",
            "revoked",
            "claim",
            "revoked",
        ]
