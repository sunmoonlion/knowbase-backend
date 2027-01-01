"""Arrange removal with the same review and confirmed operation as the browser."""

from uuid import UUID, uuid4

import pytest
from desk_support import operator
from pydantic import TypeAdapter
from sqlalchemy import text

from app.application.dto.disposal import Remove
from app.application.dto.disposal_cases import Decision
from app.infrastructure.repositories.disposal_actions import RESTRICT, Actions, enqueue
from app.infrastructure.repositories.disposal_cases import (
    decide,
    inspect,
)
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.recycle import remove, review


async def into_bin(db, library, owner, material):
    key = UUID(str(material))
    async with db() as session:
        scope = await review(session, owner, key, library.now(), 30)
    async with db() as session:
        return await remove(
            Actions(session, owner),
            key,
            Remove(operation=uuid4(), preview=scope.view.preview),
            library.now(),
            30,
        )


async def remove_from_web(client, material):
    link = f"/api/web/v1/library/materials/{material}/removal"
    preview = await client.get(link)
    assert preview.status_code == 200, preview.text
    result = await client.post(
        link, json=dict(preview=preview.json()["preview"], operation=str(uuid4()))
    )
    assert result.status_code == 200, result.text
    return result.json()


async def assigned_review(db, role, case, *, name="operator"):
    with pytest.MonkeyPatch.context() as patch:
        user = await operator(db, patch, name, role)
    async with db() as s, s.begin():
        revision = await s.scalar(
            text("""
         UPDATE data_case SET assignee=:actor,assigned_epoch=:epoch,revision=revision+1
         WHERE id=:case AND duty=:role AND assignee IS NULL RETURNING revision
        """),
            dict(actor=user.actor_id, epoch=user.session_epoch, case=case, role=role),
        )
        assert revision == 2
    return user


async def restrict(
    db, lib, material, *, action="disable", value=None, reason="rights", version=1
):
    """Start with an isolated complaint, then use the actual assigned decision."""
    async with db() as s, s.begin():
        vid = await s.scalar(
            text("""
          SELECT id FROM user_data_version WHERE item_id=:item AND version_no=:n
        """),
            dict(item=UUID(str(material)), n=version),
        )
        assert vid
        source = await s.scalar(
            text("""
          INSERT INTO data_case(source_id,source_state,closed_at)
          VALUES(:source,'origin_review',clock_timestamp()) RETURNING id
        """),
            dict(source=uuid4()),
        )
        case = await enqueue(
            s, "restriction_review", vid, reason, origin=source, revision=1
        )
    user = await assigned_review(db, RESTRICT, case, name="restrictor")
    async with db() as s:
        preview = (
            await inspect(Assigned(s, user, duty=RESTRICT), case, 2, lib.now())
        ).view
    request = dict(
        operation=uuid4(),
        action=action,
        reason=reason,
        preview=preview.preview,
        revision=2,
    )
    if value is not None:
        request["value"] = value
    command = TypeAdapter(Decision).validate_python(request)
    async with db() as s:
        return await decide(Assigned(s, user, duty=RESTRICT), case, command, lib.now())


async def request_clear(db, world, material):
    from app.application.dto.disposal import Clear
    from app.infrastructure.repositories import clearance, recycle
    from app.infrastructure.repositories.disposal_actions import Actions

    removed = await into_bin(db, world.lib, "alice", material.id)
    async with db() as session:
        info = await recycle.detail(
            Actions(session, "alice"), removed.record, world.lib.now()
        )
        assert info.clearance
    async with db() as session:
        return await clearance.confirm(
            Actions(session, "alice"),
            removed.record,
            Clear(
                operation=uuid4(),
                action="clear",
                revision=1,
                preview=info.clearance.preview,
            ),
            world.lib.now(),
        )


async def complete_clearance(world, material):
    from app.infrastructure.repositories.clearance_steps import advance

    order = await request_clear(world.db, world, material)
    await advance(world.db, world.objects, world.lib.now())
    async with world.db() as db:
        return await db.scalar(
            text("SELECT state FROM disposal_case WHERE id=:k"), dict(k=order.record)
        )
