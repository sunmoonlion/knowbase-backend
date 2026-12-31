"""Resolve one immutable catalog before interpreting user-supplied codes."""

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.classification import Catalog, Definition
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import UserDataError
from app.infrastructure.models.classification import ClassificationRelease as Release
from app.infrastructure.models.semantic_catalog import SemanticConcept, SemanticSource


async def catalog(
    session: AsyncSession, *, writing: bool = False, revision: int | None = None
) -> Catalog:
    if writing:
        # Independent material writers share this lock. Only publication needs
        # the exclusive lock, including while switching to an inserted revision.
        await session.execute(text("SELECT pg_advisory_xact_lock_shared(4909,1)"))
    if revision is not None:
        row = await session.get(Release, revision)
    else:
        row = await session.scalar(
            select(Release).order_by(Release.revision.desc()).limit(1)
        )
    unavailable = UserDataError(
        503, "classification_pending", "classification is pending synchronization"
    )
    if row is None or fingerprint(row.definition) != row.digest:
        raise unavailable
    try:
        definition = Definition.model_validate(row.definition)
    except ValueError:
        raise unavailable from None
    term = definition.term
    source = await session.get(SemanticSource, (term.source, term.revision))
    concept = await session.get(
        SemanticConcept, (term.source, term.revision, term.code)
    )
    if (
        not source
        or not concept
        or concept.kind != "dimension"
        or source.digest != term.digest
        or fingerprint(source.snapshot) != term.digest
        or source.snapshot.get(term.code) != concept.attributes
    ):
        raise unavailable
    policies = definition.policies
    semantics = await session.get(SemanticSource, (policies.source, policies.revision))
    if (
        not semantics
        or semantics.digest != policies.digest
        or fingerprint(semantics.snapshot) != policies.digest
    ):
        raise unavailable
    bindings = await session.scalar(
        select(func.count())
        .select_from(SemanticConcept)
        .where(
            SemanticConcept.source == policies.source,
            SemanticConcept.revision == policies.revision,
            SemanticConcept.kind == "dimension",
            SemanticConcept.attributes == SemanticSource.snapshot[SemanticConcept.code],
            SemanticSource.source == SemanticConcept.source,
            SemanticSource.revision == SemanticConcept.revision,
        )
    )
    if bindings != len(policies.rules):
        raise unavailable
    return Catalog(row.revision, definition)
