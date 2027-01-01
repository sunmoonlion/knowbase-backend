"""The governance queue, including the follow-up after an item leaves the shelf."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal_cases as m
from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from app.infrastructure.repositories import disposal_cases as service
from app.infrastructure.repositories.disposal_actions import DUTIES, INTAKE
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import require_knowbase_admin

router = APIRouter(prefix="/admin/v1/user-data", tags=["管理-权限与处置"])


def current(
    response: Response,
    user: Annotated[Principal, Depends(require_knowbase_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Assigned:
    response.headers["Cache-Control"] = "private, no-store"
    if len(user.roles) != 1 or user.roles[0] not in {
        INTAKE,
        *DUTIES.values(),
    }:
        raise ForbiddenError()
    return Assigned(db, user, duty=user.roles[0])


Operator = Annotated[Assigned, Depends(current)]


@router.post("/cases/{case}/interventions")
async def request_intervention(case: UUID, cmd: m.Request, a: Operator) -> m.Referral:
    submitted = await service.request(a, case, cmd.revision, cmd)
    if not submitted:
        raise RuntimeError("missing intervention receipt")
    return submitted


@router.get("/cases/{case}/interventions")
async def intervention_receipt(
    case: UUID, revision: int, a: Operator, operation: UUID | None = None
) -> m.Referral | None:
    return await service.request(a, case, revision, operation=operation)


@router.get("/disposals/receipts/{operation}")
async def disposal_receipt(operation: UUID, a: Operator) -> m.Result:
    return await service.result(a, operation)


@router.get("/disposals/{case}")
async def disposal_workspace(case: UUID, revision: int, a: Operator) -> m.Workspace:
    return (await service.inspect(a, case, revision, datetime.now(UTC))).view


@router.post("/disposals/{case}")
async def decide_disposal(case: UUID, cmd: m.Decision, a: Operator) -> m.Result:
    return await service.decide(a, case, cmd, datetime.now(UTC))


@router.get("/disposals/progress/{record}")
async def disposal_progress(record: UUID, a: Operator) -> m.Progress:
    return await service.progress(a, record)
