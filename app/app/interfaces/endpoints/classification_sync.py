"""Pull and acknowledge KnowBase releases using a dedicated application identity."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ConcurrencyConflictError, ForbiddenError
from app.domain.classification_sync import ROOT, Progress, Report, Snapshot, checksum
from app.infrastructure.models.classification import ClassificationNotice as Notice
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.classification_admin import CONSUMERS
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_classification_sync,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(
    prefix=ROOT.removeprefix("/api"), dependencies=[Depends(internal_host_only)]
)
Caller = Annotated[ServiceCaller, Depends(require_classification_sync)]
DB = Annotated[AsyncSession, Depends(get_db_session)]


def conflict() -> ConcurrencyConflictError:
    return ConcurrencyConflictError(
        "Recheck release and consumer progress", "classification_changed"
    )


async def release(
    db: AsyncSession,
    caller: ServiceCaller,
    revision: int | None,
    *,
    write: bool = False,
) -> tuple[Notice, Progress, dict[str, object]]:
    if caller.caller not in CONSUMERS:
        raise ForbiddenError()
    found = await call(lambda: catalog(db, revision=revision))
    query = select(Notice).where(
        Notice.app == caller.caller, Notice.revision == found.revision
    )
    if write:
        query = query.with_for_update()
    row = await db.scalar(query)
    if row is None:
        raise conflict()
    data = Snapshot.projection(found)
    progress = Progress(
        revision=row.revision,
        digest=checksum(data),
        sequence=row.sequence,
        applied=row.applied,
        indexed=row.indexed,
        issue=row.issue,
    )
    return row, progress, data


@router.get("")
async def read_release(
    caller: Caller,
    db: DB,
    revision: int | None = Query(None, gt=0, le=2147483647),
    known: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
) -> Snapshot:
    _, state, data = await release(db, caller, revision)
    return Snapshot(
        **state.model_dump(), definition=None if state.digest == known else data
    )


@router.post("/reports")
async def report(value: Report, caller: Caller, db: DB) -> Progress:
    row, previous, _ = await release(db, caller, value.revision, write=True)
    if previous.model_dump() == value.model_dump():
        return previous
    if (
        value.digest != previous.digest
        or value.sequence != previous.sequence + 1
        or (value.applied or 0) < (previous.applied or 0)
        or (value.indexed or 0) < (previous.indexed or 0)
    ):
        raise conflict()
    row.applied = value.applied
    row.indexed = value.indexed
    row.sequence = value.sequence
    row.issue = value.issue
    row.checked_at = datetime.now(UTC)
    await db.commit()
    return value
