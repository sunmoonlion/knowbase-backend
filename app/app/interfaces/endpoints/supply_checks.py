"""KnowFeed checks its own copy. These routes grant no read or deletion right."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.application.services.user_library_service import UserLibraryService
from app.domain.processing_order import (
    CopyCheck,
    CopyReceipt,
    RoundAcceptance,
    RoundDelivery,
)
from app.infrastructure.repositories import round_deliveries, supply_checks
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_supply_service,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_library_routes import get_user_library_service


def knowfeed(
    caller: Annotated[ServiceCaller, Depends(require_supply_service)],
    response: Response,
) -> None:
    if caller.caller != "knowfeed":
        raise AppException("service_scope_denied", 403)
    response.headers["Cache-Control"] = "no-store"


Database = Annotated[AsyncSession, Depends(get_db_session)]
router = APIRouter(prefix="/supply-checks", dependencies=[Depends(knowfeed)])


@router.get("")
async def pending(
    db: Database,
    after: UUID = UUID(int=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[CopyCheck]:
    return await supply_checks.pending(db, after, limit)


@router.get("/{operation}")
async def receipt(operation: UUID, db: Database) -> CopyReceipt | None:
    return await supply_checks.receipt(db, operation)


@router.post("/{operation}")
async def confirm(
    operation: UUID,
    proof: CopyReceipt,
    db: Database,
    service: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> CopyReceipt:
    return await supply_checks.confirm(db, operation, proof, service.now())


@router.get("/rounds/{event}")
async def round_receipt(event: UUID, db: Database) -> RoundAcceptance | None:
    """KnowFeed recovers an unobserved receipt by its original notice ID."""
    return await round_deliveries.receipt(db, event)


@router.post("/rounds/{event}")
async def accept_round(
    event: UUID, proof: RoundDelivery, db: Database
) -> RoundAcceptance:
    """KnowFeed sends a completed delivery. This does not start a subscription."""
    return await round_deliveries.confirm(db, event, proof)
