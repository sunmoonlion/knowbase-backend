"""The admin record browser and its public description editor."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import ForbiddenError
from app.application.services.user_library_service import UserLibraryService
from app.domain.security import Principal
from app.infrastructure.repositories import (
    governed_editions as editions,
)
from app.infrastructure.repositories import (
    public_classification as edit,
)
from app.infrastructure.repositories import public_read
from app.infrastructure.repositories.evidence_fields import piece
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.middleware.auth import (
    recheck_admin_access,
    require_knowbase_admin,
)
from core.config import get_settings

router = APIRouter(prefix="/admin/v1/user-data/records", tags=["管理-资料版本"])


def handler(
    user: Annotated[Principal, Depends(require_knowbase_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    response: Response,
) -> Assigned:
    response.headers["Cache-Control"] = "no-store"
    if len(user.roles) != 1:
        raise ForbiddenError()
    return Assigned(db, user, duty=user.roles[0])


Operator = Annotated[Assigned, Depends(handler)]


@router.get("/options")
async def record_options(a: Operator) -> m.Options:
    return await call(lambda: editions.options(a))


@router.post("/search")
async def find_records(a: Operator, query: m.Query) -> m.Page:
    return await call(lambda: editions.search(a, query))


@router.get("/receipts/{operation}")
async def record_receipt(a: Operator, operation: UUID) -> m.Receipt:
    return await edit.receipt(a, operation)


@router.get("/{edition}")
async def record_detail(a: Operator, edition: UUID) -> m.Detail:
    result = await call(lambda: editions.detail(a, edition))
    if result.record.public and a.duty == "knowbase.intake":
        result.read_access = (
            "view"
            if public_gate(get_settings()).allows(a.operator.subject)
            and await public_read.permitted(a, edition)
            else "receipt"
        )
    if result.read_access != "view":
        for reading in result.readings:
            reading.pin = None
    return result


@router.post("/{edition}/read")
async def read_public_edition(
    a: Operator,
    edition: UUID,
    cmd: m.Open,
    request: Request,
    lib: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> m.Delivery:
    return await read_pinned(a, edition, cmd, request, lib)


async def read_pinned(
    a: Assigned,
    edition: UUID,
    cmd: m.Open,
    request: Request,
    lib: UserLibraryService,
    scope: public_read.Citation | None = None,
) -> m.Delivery:
    if not public_gate(get_settings()).allows(a.operator.subject):
        raise ForbiddenError()
    async with a.db.begin():
        v = await public_read.authorize(a, edition, cmd, scope)
        material, number = v.item_id, v.version_no
    item = await piece(a.db, lib, material, number, cmd.pin, cmd)
    now = await recheck_admin_access(request)
    if (
        now.subject != a.operator.subject
        or now.actor_id != a.operator.actor_id
        or now.session_epoch != a.operator.session_epoch
        or now.roles != a.operator.roles
        or not public_gate(get_settings()).allows(now.subject)
    ):
        raise ForbiddenError()
    return await public_read.deliver(a, edition, cmd, item, scope)


@router.get("/reads/{operation}")
async def public_read_receipt(a: Operator, operation: UUID) -> m.Delivery:
    return await public_read.proof(a, operation)


@router.post("/{edition}/classification/preview")
async def preview_record(a: Operator, edition: UUID, cmd: m.Edit) -> m.Comparison:
    _, _, view = await call(lambda: edit.compare(a, edition, cmd))
    return view


@router.post("/{edition}/classification")
async def classify_record(a: Operator, edition: UUID, cmd: m.Confirm) -> m.Receipt:
    return await call(lambda: edit.save(a, edition, cmd))
