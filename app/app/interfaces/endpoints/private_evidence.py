"""The governance detail opens evidence. Reviewers see proposed fields only."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import private_evidence as m
from app.application.errors.exceptions import ForbiddenError
from app.application.services.user_library_service import UserLibraryService
from app.domain.security import Principal
from app.infrastructure.repositories import private_evidence as handling
from app.infrastructure.repositories.evidence_fields import piece
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.middleware.auth import (
    recheck_admin_access,
    require_knowbase_admin,
)

router = APIRouter(prefix="/admin/v1/user-data", tags=["管理-按案取证"])


def staff(
    request: Request,
    response: Response,
    user: Annotated[Principal, Depends(require_knowbase_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> handling.Staff:
    response.headers["Cache-Control"] = "private, no-store"
    if user.roles not in ((handling.REVIEW,), (handling.INTAKE,)):
        raise ForbiddenError()
    return handling.Staff(
        db,
        user,
        frozenset(getattr(request.state, "qualifications", ())),
        duty=user.roles[0],
    )


Operator = Annotated[handling.Staff, Depends(staff)]


@router.get("/cases/{case}/evidence")
async def evidence_workspace(
    case: UUID, revision: int, a: Operator
) -> m.Ineligible | m.Workspace:
    return await handling.workspace(a, case, revision)


@router.post("/cases/{case}/evidence")
async def apply_evidence(case: UUID, body: m.Apply, a: Operator) -> m.Record:
    return await handling.apply(a, case, body)


@router.get("/evidence/{case}/review")
async def evidence_review(case: UUID, revision: int, a: Operator) -> m.Record:
    return await handling.review(a, case, revision)


@router.post("/evidence/{case}/review")
async def decide_evidence(case: UUID, body: m.Decide, a: Operator) -> m.Record:
    return await handling.decide(a, case, body)


@router.post("/evidence/{case}/end")
async def end_evidence(case: UUID, body: m.Stop, a: Operator) -> m.Record:
    return await handling.end(a, case, body)


@router.get("/evidence/receipts/{operation}")
async def evidence_receipt(operation: UUID, a: Operator) -> m.Receipt:
    return await handling.receipt(a, operation)


@router.post("/evidence/{case}/access")
async def open_evidence(
    case: UUID,
    body: m.Inspect,
    a: Operator,
    request: Request,
    response: Response,
    lib: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> m.Part:
    before = await handling.access(a, case, body)
    if not isinstance(before, m.Record):
        raise ForbiddenError()
    item = await piece(
        a.db,
        lib,
        before.material,
        before.application.version,
        before.application.fields[body.field],
        body,
    )
    current = await recheck_admin_access(request)
    if (
        current.actor_id != a.operator.actor_id
        or current.session_epoch != a.operator.session_epoch
    ):
        raise ForbiddenError()
    checked = staff(request, response, current, a.db)
    result = await handling.access(
        checked, case, body, delivered=(item.size, item.more)
    )
    if not isinstance(result, m.Part):
        raise ForbiddenError()
    return result.model_copy(
        update={"content": item.content, "filename": item.filename}
    )
