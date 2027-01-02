"""KnowService rechecks the current owner's corrections before opening one."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.application.dto.center_contributions import Amendments
from app.infrastructure.repositories.contributions import pending
from app.interfaces.http.internal.center_owner import Database, Owner
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(
    prefix="/internal/v1/center/pending", dependencies=[Depends(internal_host_only)]
)


@router.get("")
async def page(
    actor: Owner,
    session: Database,
    limit: Annotated[int, Query(ge=1, le=22)],
    start: UUID | None = None,
) -> Amendments:
    if actor is None:
        return Amendments(items=[])
    return await pending(session, actor, limit, start)
