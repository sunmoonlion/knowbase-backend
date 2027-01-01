"""Unified administration desk. Handoffs, scoped investigation and return receipts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import access_review as model
from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.repositories import access_review as review
from app.infrastructure.repositories.access_history import history
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import require_knowbase_admin


def assignment(
    user: Annotated[Principal, Depends(require_knowbase_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    response: Response,
) -> Assigned:
    response.headers["Cache-Control"] = "no-store"
    return Assigned(db, user)


def audit(source: Annotated[Assigned, Depends(assignment)]) -> Assigned:
    return Assigned(source.db, source.operator, duty=review.AUDIT)


Intake = Annotated[Assigned, Depends(assignment)]
Auditor = Annotated[Assigned, Depends(audit)]
router = APIRouter(prefix="/admin/v1/user-data", tags=["管理-按案核查"])


@router.post("/cases/{case}/access-reviews")
async def request_usage_review(
    case: UUID, body: model.Refer, a: Intake
) -> model.Referral:
    result = await review.referral(a, case, body.revision, body)
    if result is None:
        raise NotFoundError()
    return result


@router.get("/cases/{case}/access-reviews")
async def referral_receipt(
    case: UUID, revision: int, a: Intake, operation: UUID | None = None
) -> model.Referral | None:
    return await review.referral(a, case, revision, operation=operation)


@router.get("/access-reviews")
async def usage_reviews(
    a: Auditor, page: Annotated[model.Position, Query()]
) -> model.Work:
    return await review.reviews(a, page)


@router.post("/access-reviews/{case}/lookup")
async def usage_review(case: UUID, query: model.Find, a: Auditor) -> model.History:
    return await history(a, case, query)


@router.post("/access-reviews/{case}/resolution")
async def resolution_report(
    case: UUID, body: model.Report, a: Auditor
) -> model.Resolution:
    return await review.resolution(a, body.operation, (case, body))


@router.get("/access-reviews/resolution")
async def resolution_receipt(operation: UUID, a: Auditor) -> model.Resolution:
    return await review.resolution(a, operation)
