"""Object management in the unified governance desk. Scope comes from the session."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import ForbiddenError
from app.application.services.user_library_service import UserLibraryService
from app.domain import object_assertions as s
from app.domain import object_feedback as f
from app.domain import object_identities as i
from app.domain import object_rules as g
from app.domain.original_evidence import Instant
from app.domain.security import Principal
from app.infrastructure.repositories import (
    object_access,
    object_citations,
    object_decisions,
    object_graph,
    object_scans,
    object_statements,
    object_verdicts,
    public_read,
)
from app.infrastructure.repositories import object_feedback as feedback
from app.infrastructure.repositories import object_rules as rules
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.governed_editions import read_pinned
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.middleware.auth import require_knowbase_admin
from core.config import get_settings


def uncached(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/objects", dependencies=[Depends(uncached)])
DB = Annotated[AsyncSession, Depends(get_db_session)]
Staff = Annotated[Principal, Depends(require_knowbase_admin)]


def evidence_reader(user: Staff) -> Principal:
    if not public_gate(get_settings()).allows(user.subject):
        raise ForbiddenError()
    return user


Reader = Annotated[Principal, Depends(evidence_reader)]


@router.get("")
async def object_domains(db: DB, user: Staff) -> list[g.Mandate]:
    return await object_access.domains(db, user)


@router.get("/{domain}/rules")
async def object_rules(domain: g.Code, db: DB, user: Reader) -> g.Desk:
    return await rules.desk(db, user, domain)


@router.post("/{domain}/rules/preview")
async def preview_object_rules(
    domain: g.Code, body: g.Change, db: DB, user: Reader
) -> g.Impact:
    return await call(lambda: rules.preview(db, user, domain, body))


@router.post("/{domain}/rules")
async def decide_object_rules(
    domain: g.Code, body: g.Decision, db: DB, user: Reader
) -> g.Receipt:
    return await call(lambda: rules.decide(db, user, domain, body))


@router.get("/receipts/{operation}")
async def object_rule_receipt(operation: UUID, db: DB, user: Staff) -> g.Receipt:
    return await rules.receipt(db, user, operation)


@router.get("/{domain}/identities")
async def object_identities(
    domain: g.Code,
    db: DB,
    user: Reader,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    status: i.Status | None = None,
) -> i.Board:
    await object_access.assigned(db, user, domain)
    return await object_scans.board(db, domain, q.strip(), page, status)


@router.get("/{domain}/identities/{candidate}")
async def compare_identity(
    domain: g.Code, candidate: UUID, db: DB, user: Reader, identity: UUID | None = None
) -> i.Comparison:
    await object_access.assigned(db, user, domain)
    return await call(
        lambda: object_decisions.compare(
            db, domain, candidate, user.subject, identity=identity
        )
    )


@router.post("/{domain}/identities")
async def decide_identity(
    domain: g.Code, body: i.Command, db: DB, user: Reader
) -> i.Receipt:
    return await call(lambda: object_decisions.decide(db, user, domain, body))


@router.get("/identity-receipts/{operation}")
async def identity_receipt(operation: UUID, db: DB, user: Staff) -> i.Receipt:
    return await object_decisions.receipt(db, user, operation)


@router.get("/{domain}/sources")
async def object_sources(
    domain: g.Code,
    db: DB,
    user: Reader,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    edition: UUID | None = None,
) -> s.Sources:
    await object_access.assigned(db, user, domain)
    return await object_citations.sources(db, domain, q.strip(), page, edition)


class Open(m.Open):
    arrival: UUID
    assignment: UUID


@router.post("/{domain}/sources/{edition}/read")
async def read_object_source(
    domain: g.Code,
    edition: UUID,
    body: Open,
    db: DB,
    user: Reader,
    request: Request,
    lib: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> m.Delivery:
    return await call(
        lambda: read_pinned(
            Assigned(db, user, duty="knowbase.knowledge"),
            edition,
            m.Open.model_validate(body.model_dump(exclude={"assignment", "arrival"})),
            request,
            lib,
            public_read.Citation(domain, body.assignment, body.arrival),
        )
    )


@router.get("/{domain}/source-reads/{operation}")
async def object_source_receipt(
    domain: g.Code, operation: UUID, db: DB, user: Staff
) -> m.Delivery:
    return await public_read.proof(
        Assigned(db, user, duty="knowbase.knowledge"), operation, domain
    )


@router.get("/{domain}/source-reads/{operation}/facts")
async def object_fact_choices(
    domain: g.Code, operation: UUID, assignment: UUID, db: DB, user: Reader
) -> list[s.Fact]:
    return await call(
        lambda: object_citations.facts(db, user, domain, assignment, operation)
    )


Cursor = Annotated[str, Query(max_length=80)]


@router.get("/{domain}/records")
async def object_records(
    domain: g.Code,
    db: DB,
    user: Reader,
    q: Annotated[str, Query(max_length=200)] = "",
    entity: g.Code | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> s.Records:
    grant = await object_access.assigned(db, user, domain)
    results = await object_graph.records(
        db, domain, str(grant.assignment), q.strip(), entity, at, cursor
    )
    assert isinstance(results, s.Records)
    return results


@router.get("/{domain}/records/{identity}")
async def object_account(
    domain: g.Code, identity: UUID, db: DB, user: Reader, at: Instant | None = None
) -> s.Account:
    grant = await object_access.assigned(db, user, domain)
    result = await object_graph.records(
        db, domain, str(grant.assignment), at=at, identity=identity
    )
    assert isinstance(result, s.Account)
    return result


@router.get("/{domain}/assertions")
async def object_assertions(
    domain: g.Code,
    db: DB,
    user: Reader,
    identity: UUID | None = None,
    direction: Literal["both", "in", "out"] = "both",
    predicate: g.Code | None = None,
    at: Instant | None = None,
    state: s.State | None = None,
    cursor: Cursor | None = None,
    waiting: bool = False,
) -> s.Queue:
    grant = await object_access.assigned(db, user, domain)
    return await object_graph.assertions(
        db,
        domain,
        str(grant.assignment),
        identity,
        direction,
        predicate,
        at,
        state,
        cursor,
        waiting,
    )


@router.get("/{domain}/assertions/{assertion}")
async def compare_assertion(
    domain: g.Code, assertion: UUID, db: DB, user: Reader, at: Instant | None = None
) -> s.Detail:
    await object_access.assigned(db, user, domain)
    return await call(
        lambda: object_statements.detail(db, domain, user.subject, assertion, at=at)
    )


@router.post("/{domain}/assertions/preview")
async def preview_assertion(
    domain: g.Code, body: s.Plan, db: DB, user: Reader
) -> s.Preview:
    return await call(lambda: object_statements.preview(db, user, domain, body))


@router.post("/{domain}/assertions")
async def decide_assertion(
    domain: g.Code, body: s.Command, db: DB, user: Reader
) -> s.Receipt:
    return await call(lambda: object_verdicts.decide(db, user, domain, body))


@router.get("/assertion-receipts/{operation}")
async def assertion_receipt(operation: UUID, db: DB, user: Staff) -> s.Receipt:
    return await object_verdicts.receipt(db, user, operation)


@router.get("/{domain}/feedback")
async def public_feedback(
    domain: g.Code,
    db: DB,
    user: Reader,
    cursor: Cursor | None = None,
    open_only: bool = True,
) -> f.Page:
    return await feedback.listing(db, user, cursor, domain=domain, open_only=open_only)


@router.get("/{domain}/feedback/{key}")
async def compare_feedback(domain: g.Code, key: UUID, db: DB, user: Reader) -> f.Thread:
    return await call(lambda: feedback.thread(db, user, key, domain=domain))


@router.post("/{domain}/feedback/{key}")
async def answer_feedback(
    domain: g.Code, key: UUID, body: f.Answer, db: DB, user: Reader
) -> f.Receipt:
    return await call(lambda: feedback.respond(db, user, key, body, domain=domain))


@router.get("/feedback-receipts/{operation}")
async def feedback_receipt(operation: UUID, db: DB, user: Staff) -> f.Receipt:
    return await feedback.receipt(db, user, operation, staff=True)
