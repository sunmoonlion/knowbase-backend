"""Object management in the unified governance desk. Scope comes from the session."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import object_identities as i
from app.domain import object_rules as g
from app.domain.security import Principal
from app.infrastructure.repositories import (
    object_access,
    object_decisions,
    object_evidence,
    object_scans,
)
from app.infrastructure.repositories import object_rules as rules
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.http.middleware.auth import require_knowbase_admin

router = APIRouter(prefix="/objects")
DB = Annotated[AsyncSession, Depends(get_db_session)]
Staff = Annotated[Principal, Depends(require_knowbase_admin)]


@router.get("")
async def object_domains(db: DB, user: Staff) -> list[g.Mandate]:
    return await object_access.domains(db, user)


@router.get("/{domain}/rules")
async def object_rules(domain: g.Code, db: DB, user: Staff) -> g.Desk:
    return await rules.desk(db, user, domain)


@router.post("/{domain}/rules/preview")
async def preview_object_rules(
    domain: g.Code, body: g.Change, db: DB, user: Staff
) -> g.Impact:
    return await call(lambda: rules.preview(db, user, domain, body))


@router.post("/{domain}/rules")
async def decide_object_rules(
    domain: g.Code, body: g.Decision, db: DB, user: Staff
) -> g.Receipt:
    return await call(lambda: rules.decide(db, user, domain, body))


@router.get("/receipts/{operation}")
async def object_rule_receipt(operation: UUID, db: DB, user: Staff) -> g.Receipt:
    return await rules.receipt(db, user, operation)


@router.get("/{domain}/identities")
async def object_identities(
    domain: g.Code,
    db: DB,
    user: Staff,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    status: i.Status | None = None,
) -> i.Board:
    await object_access.assigned(db, user, domain)
    return await object_scans.board(db, domain, q.strip(), page, status)


@router.get("/{domain}/identities/{candidate}")
async def compare_identity(
    domain: g.Code, candidate: UUID, db: DB, user: Staff
) -> i.Comparison:
    await object_access.assigned(db, user, domain)
    return await call(
        lambda: object_evidence.comparison(db, domain, candidate, user.subject)
    )


@router.post("/{domain}/identities")
async def decide_identity(
    domain: g.Code, body: i.Command, db: DB, user: Staff
) -> i.Receipt:
    return await call(lambda: object_decisions.decide(db, user, domain, body))


@router.get("/identity-receipts/{operation}")
async def identity_receipt(operation: UUID, db: DB, user: Staff) -> i.Receipt:
    return await object_decisions.receipt(db, user, operation)
