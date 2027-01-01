"""Governance lookup of approved shared definitions, separate from instance data."""

from collections import defaultdict
from typing import Annotated, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.services.semantic_catalog import candidates
from app.domain.security import Principal
from app.domain.semantic_catalog import Match
from app.domain.semantic_index import (
    EDITION,
    PUBLIC_INDEXES,
    CatalogCursor,
    CatalogQuery,
    Edition,
    Facet,
    FacetValue,
    Filters,
    Reference,
    Use,
)
from app.infrastructure.models.semantic_catalog import (
    SemanticIndex,
    SemanticReference,
    SemanticRelease,
    SemanticUse,
)
from app.infrastructure.repositories.semantic_index import (
    SemanticIndexRepository,
    matching_uses,
    reference_filters,
)

FacetOptions = Annotated[tuple[FacetValue, ...], Field(max_length=20)]


class Browse(Filters):
    model_config = ConfigDict(strict=False, str_strip_whitespace=True)
    edition: Edition = EDITION
    company_types: FacetOptions = ()
    statement: FacetOptions = ()
    group: FacetOptions = ()
    publisher: FacetOptions = ()
    document_class: FacetOptions = ()
    cas_element: FacetOptions = ()
    after: str | None = Field(default=None, min_length=1, max_length=640)

    def selection(self, release: str) -> CatalogQuery:
        args = self.model_dump(exclude={"after", "edition"}, exclude_defaults=True)
        if "document_class" in args:
            args["class"] = args.pop("document_class")
        facets = {k: args.pop(k) for k in get_args(Facet) if k in args}
        return CatalogQuery(
            release_id=release, edition=self.edition, facets=facets, **args
        )


class Definition(Match):
    uses: tuple[Use, ...]
    references: tuple[Reference, ...]


class Directory(BaseModel):
    editions: list[str]
    release_id: str
    edition: str
    release_digest: str
    index_digest: str
    items: list[Definition]
    previous_cursor: str | None
    next_cursor: str | None


async def browse(db: AsyncSession, actor: Principal, filters: Browse) -> Directory:
    if actor.roles not in (("knowbase.knowledge",), ("knowbase.standards",)):
        raise ForbiddenError()
    releases = await db.execute(
        select(
            SemanticRelease.release_id,
            SemanticIndex.edition,
            SemanticRelease.digest,
            SemanticIndex.digest,
        )
        .join_from(SemanticRelease, SemanticIndex)
        .where(
            tuple_(SemanticRelease.release_id, SemanticIndex.edition).in_(
                PUBLIC_INDEXES
            )
        )
    )
    visible = {
        edition: release
        for release, edition, digest, index in releases
        if PUBLIC_INDEXES[release, edition] == (digest, index)
    }
    release = visible.get(filters.edition)
    if not release:
        if filters.edition == EDITION:
            raise AppException("catalog_unavailable", 503)
        raise NotFoundError()
    try:
        query = filters.selection(release)
        cursor = (
            CatalogCursor.model_validate_json(filters.after) if filters.after else None
        )
    except ValidationError as exc:
        raise AppException("catalog_filter_invalid", 422) from exc
    try:
        page = await candidates(SemanticIndexRepository(db), query, after=cursor)
    except (LookupError, ValidationError) as exc:
        raise AppException("catalog_unavailable", 503) from exc
    except ValueError as exc:
        raise AppException("catalog_page_changed", 409) from exc
    targets = [(m.source, m.revision, m.concept.code) for m in page.items]
    uses: dict[tuple[str, str, str], list[Use]] = defaultdict(list)
    refs: dict[tuple[str, str, str], list[Reference]] = defaultdict(list)
    if targets:
        basis = dict(release_id=release, edition=query.edition)
        u = SemanticUse
        rows = await db.scalars(
            matching_uses(query)
            .where(tuple_(u.source, u.revision, u.code).in_(targets))
            .order_by(u.stage, u.application, u.purpose)
        )
        active = set()
        for row in rows:
            key = row.source, row.revision, row.code
            uses[key].append(Use.model_validate(row, from_attributes=True))
            if row.stage == "contract":
                active.add((key, row.application, row.purpose))
        r = SemanticReference
        links = await db.scalars(
            select(r)
            .filter_by(**basis, **reference_filters(query))
            .where(tuple_(r.source, r.revision, r.code).in_(targets))
            .order_by(r.application, r.location)
        )
        for link in links:
            key = link.source, link.revision, link.code
            if (key, link.application, link.purpose) in active:
                refs[key].append(Reference.model_validate(link, from_attributes=True))
    source_digest, index_digest = PUBLIC_INDEXES[release, query.edition]
    return Directory(
        editions=sorted(visible, reverse=True),
        release_id=release,
        edition=query.edition,
        release_digest=source_digest,
        index_digest=index_digest,
        items=[
            Definition(
                source=m.source,
                revision=m.revision,
                concept=m.concept,
                uses=tuple(uses[k]),
                references=tuple(refs[k]),
            )
            for k, m in zip(targets, page.items, strict=True)
        ],
        previous_cursor=page.previous_cursor.model_dump_json()
        if page.previous_cursor
        else None,
        next_cursor=page.next_cursor.model_dump_json() if page.next_cursor else None,
    )
