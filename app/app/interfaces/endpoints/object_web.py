"""Library object browser. Only the authenticated customer's current scope applies."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.domain import object_assertions as g
from app.domain import object_feedback as f
from app.domain import personal_objects as p
from app.domain.object_rules import Code
from app.domain.original_evidence import Instant, Token
from app.domain.security import Principal
from app.infrastructure.repositories import object_feedback as feedback
from app.infrastructure.repositories import (
    object_graph,
    object_public,
    personal_graph,
    personal_objects,
    personal_relations,
)
from app.infrastructure.repositories.evidence_fields import piece
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.middleware.auth import get_web_current_user, recheck_web_access
from core.config import get_settings


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/objects", dependencies=[Depends(private)])
DB = Annotated[AsyncSession, Depends(get_db_session)]
User = Annotated[Principal, Depends(get_web_current_user)]
Cursor = Annotated[str, Query(max_length=80)]


def visible(user: Principal) -> bool:
    return public_gate(get_settings()).allows(user.subject)


@router.get("")
async def object_areas(db: DB, user: User) -> list[g.Area]:
    return await object_public.areas(db) if visible(user) else []


@router.get("/{domain}/records")
async def objects(
    domain: Code,
    db: DB,
    user: User,
    q: Annotated[str, Query(max_length=200)] = "",
    entity: Code | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> g.Records:
    if not visible(user):
        return g.Records(items=[], next_cursor=None)
    result = await object_graph.records(
        db, domain, user.subject, q.strip(), entity, at, cursor, public=True
    )
    assert isinstance(result, g.Records)
    return result


@router.get("/{domain}/records/{identity}")
async def profile(
    domain: Code, identity: UUID, db: DB, user: User, at: Instant | None = None
) -> g.Profile:
    if not visible(user):
        raise NotFoundError()
    item = await object_graph.records(
        db, domain, user.subject, identity=identity, at=at, public=True
    )
    assert isinstance(item, g.Account)
    return g.Profile.model_validate(item, from_attributes=True)


@router.get("/{domain}/assertions")
async def connections(
    domain: Code,
    db: DB,
    user: User,
    identity: UUID,
    direction: Literal["both", "out", "in"] = "both",
    predicate: Code | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> g.Connections:
    if not visible(user):
        return g.Connections(items=[], next_cursor=None)
    result = await object_graph.assertions(
        db,
        domain,
        user.subject,
        identity,
        direction,
        predicate,
        at,
        None,
        cursor,
        False,
        public=True,
    )
    return g.Connections.model_validate(result, from_attributes=True)


@router.get("/{domain}/assertions/{assertion}")
async def explanation(
    domain: Code, assertion: UUID, db: DB, user: User, at: Instant | None = None
) -> g.Explanation:
    if not visible(user):
        raise NotFoundError()
    return await call(lambda: object_public.explanation(db, domain, assertion, at))


@router.post("/{domain}/assertions/{assertion}/read")
async def visit(
    domain: Code,
    assertion: UUID,
    body: g.Locate,
    db: DB,
    user: User,
    request: Request,
    lib: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> g.Excerpt:
    if not visible(user):
        raise NotFoundError()
    async with db.begin():
        loc, field, _ = await call(
            lambda: object_public.locate(db, domain, assertion, body)
        )
    result = await piece(db, lib, loc.material, loc.version, loc.pin, field)
    current = await recheck_web_access(request)
    if current != user or not visible(current):
        raise ForbiddenError()
    return await call(
        lambda: object_public.deliver(db, user.subject, domain, assertion, body, result)
    )


@router.get("/reads/{operation}")
async def proof(operation: UUID, db: DB, user: User) -> g.Excerpt:
    return await object_public.receipt(db, user.subject, operation)


@router.get("/feedback")
async def my_feedback(
    db: DB, user: User, assertion: UUID | None = None, cursor: Cursor | None = None
) -> f.Page:
    return await feedback.listing(db, user, cursor, assertion=assertion)


@router.get("/feedback/{key}")
async def my_report(key: UUID, db: DB, user: User) -> f.Thread:
    return await call(lambda: feedback.thread(db, user, key, visible=visible(user)))


@router.get("/feedback-receipts/{operation}")
async def my_feedback_receipt(operation: UUID, db: DB, user: User) -> f.Receipt:
    return await feedback.receipt(db, user, operation, staff=False)


@router.post("/{domain}/assertions/{assertion}/feedback")
async def report_problem(
    domain: Code, assertion: UUID, body: f.Report, db: DB, user: User
) -> f.Receipt:
    if not visible(user):
        raise NotFoundError()
    return await call(lambda: feedback.report(db, user, domain, assertion, body))


@router.post("/feedback/{key}")
async def supplement_report(
    key: UUID, body: f.MessageIn, db: DB, user: User
) -> f.Receipt:
    if not visible(user):
        raise NotFoundError()
    return await call(lambda: feedback.respond(db, user, key, body))


@router.get("/personal")
async def personal_links(
    user: User,
    db: DB,
    work: UUID | None = None,
    position: Annotated[int | None, Query(ge=0, le=23)] = None,
    material: UUID | None = None,
    version: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
    pending: bool = False,
    candidate: UUID | None = None,
    revision: Annotated[int | None, Query(ge=1, le=2147483646)] = None,
    identity: UUID | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> p.Page:
    if (
        bool(material) != bool(version)
        or bool(candidate) != bool(revision)
        or (candidate and (not identity or pending or material or cursor))
        or bool(work) != (position is not None)
        or (work and not material)
    ):
        raise NotFoundError()
    pin = p.Pin(material=material, version=version) if material and version else None
    return await call(
        lambda: personal_objects.board(
            db,
            user.subject,
            visible(user),
            pin,
            pending,
            identity,
            at,
            cursor,
            work,
            position,
            candidate,
            revision,
        )
    )


@router.get("/personal/graph/records")
async def my_objects(
    user: User,
    db: DB,
    q: Annotated[str, Query(max_length=200)] = "",
    entity: Token | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> p.Directory:
    result = await personal_graph.records(
        db, user.subject, visible(user), at, q=q.strip(), entity=entity, cursor=cursor
    )
    assert isinstance(result, p.Directory)
    return result


@router.get("/personal/graph/records/{identity}")
async def my_profile(
    identity: UUID, user: User, db: DB, at: Instant | None = None
) -> p.Profile:
    item = await personal_graph.records(
        db, user.subject, visible(user), at, identity=identity
    )
    assert isinstance(item, p.Profile)
    return item


@router.get("/personal/graph/assertions")
async def my_connections(
    identity: UUID,
    user: User,
    db: DB,
    direction: Literal["both", "out", "in"] = "both",
    predicate: Code | None = None,
    at: Instant | None = None,
    cursor: Cursor | None = None,
) -> g.Connections:
    return await personal_graph.assertions(
        db, user.subject, visible(user), identity, direction, predicate, at, cursor
    )


@router.get("/personal/predicates")
async def personal_predicates(user: User, db: DB) -> list[p.Predicate]:
    return await personal_relations.choices(db, visible(user))


@router.get("/personal/objects")
async def link_choices(
    user: User,
    db: DB,
    rule: UUID | None = None,
    predicate: Code | None = None,
    side: Literal["source", "target"] | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    cursor: Cursor | None = None,
) -> p.Options:
    return await personal_objects.options(
        db, user.subject, visible(user), q.strip(), cursor, rule, predicate, side
    )


@router.get("/personal/operations/{operation}")
async def personal_receipt(operation: UUID, user: User, db: DB) -> p.Receipt:
    return await personal_objects.receipt(db, user.subject, operation)


@router.post("/personal")
async def personal_decision(body: p.Command, user: User, db: DB) -> p.Receipt:
    return await call(
        lambda: personal_objects.decide(db, user.subject, visible(user), body)
    )
