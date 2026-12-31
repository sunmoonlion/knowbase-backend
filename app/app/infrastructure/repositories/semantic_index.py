"""Versioned discovery and reverse references. No classification confers access."""

from sqlalchemy import or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.semantic_catalog import CatalogConflict, Match
from app.domain.semantic_index import (
    Application,
    CatalogCursor,
    CatalogQuery,
    Purpose,
    Reference,
    Target,
    UsageIndex,
    Use,
)
from app.infrastructure.models import (
    SemanticConcept,
    SemanticIndex,
    SemanticLabel,
    SemanticReference,
    SemanticReleaseSource,
    SemanticUse,
)
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository


class SemanticIndexRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def index(self, index: UsageIndex) -> None:
        key = {"release_id": index.release_id, "edition": index.edition}
        added = await self.session.scalar(
            insert(SemanticIndex)
            .values(**key, digest=index.digest)
            .on_conflict_do_nothing()
            .returning(SemanticIndex.edition)
        )
        if added is None:
            existing = await self.session.get(SemanticIndex, key)
            if existing is None or existing.digest != index.digest:
                raise CatalogConflict("Index edition already has another digest")
            return
        await self.session.execute(
            insert(SemanticUse), [{**key, **u.model_dump()} for u in index.uses]
        )
        await self.session.execute(
            insert(SemanticReference),
            [{**key, **r.model_dump()} for r in index.references],
        )

    async def verify_index(self, index: UsageIndex) -> None:
        key = {"release_id": index.release_id, "edition": index.edition}
        saved = await self.session.get(SemanticIndex, key, populate_existing=True)
        if saved is None or saved.digest != index.digest:
            raise CatalogConflict("Index manifest mismatch")
        rows = await self.session.scalars(
            select(SemanticUse)
            .order_by(
                SemanticUse.source.collate("C"),
                SemanticUse.code.collate("C"),
                SemanticUse.application.collate("C"),
                SemanticUse.purpose.collate("C"),
            )
            .filter_by(**key)
            .execution_options(populate_existing=True)
        )
        if (
            tuple(Use.model_validate(u, from_attributes=True) for u in rows)
            != index.uses
        ):
            raise CatalogConflict("Usage projection mismatch")
        refs = await self.session.scalars(
            select(SemanticReference)
            .order_by(
                SemanticReference.application.collate("C"),
                SemanticReference.location.collate("C"),
            )
            .filter_by(**key)
            .execution_options(populate_existing=True)
        )
        if (
            tuple(Reference.model_validate(r, from_attributes=True) for r in refs)
            != index.references
        ):
            raise CatalogConflict("Reference projection mismatch")

    async def _check(self, release_id: str, edition: str) -> None:
        if await self.session.get(SemanticIndex, (release_id, edition)) is None:
            raise LookupError("Unknown catalog or index edition")

    async def lookup(
        self, query: CatalogQuery, after: CatalogCursor | None
    ) -> list[Match]:
        await self._check(query.release_id, query.edition)
        c = SemanticConcept
        link = SemanticReleaseSource
        q = (
            select(c)
            .join(link, (link.source == c.source) & (link.revision == c.revision))
            .where(link.release_id == query.release_id)
        )
        if query.label is not None:
            q = q.join_from(c, SemanticLabel).where(
                SemanticLabel.normalized == query.label
            )
        if query.source is not None:
            q = q.where(c.source == query.source)
        if query.kind is not None:
            q = q.where(c.kind == query.kind)
        for key, values in query.facets.items():
            q = q.where(
                or_(
                    *(
                        c.attributes.contains(
                            {key: [v] if key == "company_types" else v}
                        )
                        for v in values
                    )
                )
            )
        if query.application or query.purpose or query.stage:
            # All three conditions must hold for a single usage, even with many uses.
            u = SemanticUse
            use = (
                select(1)
                .select_from(u)
                .where(
                    u.release_id == query.release_id,
                    u.edition == query.edition,
                    u.source == c.source,
                    u.revision == c.revision,
                    u.code == c.code,
                )
            )
            if query.application:
                use = use.where(u.application == query.application)
            if query.purpose:
                use = use.where(u.purpose == query.purpose)
            if query.stage:
                use = use.where(u.stage == query.stage)
            q = q.where(use.exists())
        # Each release pins one revision per source. Use the same deterministic
        # ordering for traversal and the exact cursor anchor, independent of locale.
        order = (c.source.collate("C"), c.code.collate("C"))
        if after is not None:
            after.check(query)
            last = after.last
            anchor = q.where(
                c.source == last.source,
                c.revision == last.revision,
                c.code == last.code,
            )
            if await self.session.scalar(anchor) is None:
                raise CatalogConflict("Cursor target is no longer available")
            q = q.where(tuple_(*order) > (last.source, last.code))
        rows = await self.session.scalars(
            q.order_by(*order)
            .limit(query.limit + 1)
            .execution_options(populate_existing=True)
        )
        return [
            Match.model_validate(
                dict(
                    source=r.source,
                    revision=r.revision,
                    concept=SemanticCatalogRepository.read_concept(r),
                )
            )
            for r in rows
        ]

    async def references_for(
        self, release_id: str, edition: str, target: Target
    ) -> list[Reference]:
        await self._check(release_id, edition)
        await SemanticCatalogRepository(self.session).resolve(
            release_id, target.source, target.revision, target.code
        )
        r = SemanticReference
        rows = await self.session.scalars(
            select(r)
            .filter_by(release_id=release_id, edition=edition, **target.model_dump())
            .order_by(r.application, r.location)
        )
        return [Reference.model_validate(row, from_attributes=True) for row in rows]

    async def check_reference(
        self,
        release_id: str,
        edition: str,
        application: Application,
        location: str,
        artifact_digest: str,
        target: Target,
        *,
        purpose: Purpose,
    ) -> None:
        """Check a pinned static declaration, never an instance or permission."""
        await self._check(release_id, edition)
        # An observed location and its intended use must belong to the
        # same edition. A planned use is never a contract.
        ref = SemanticReference
        use = SemanticUse
        approved = await self.session.scalar(
            select(1)
            .select_from(ref)
            .join(
                use,
                (use.release_id == ref.release_id)
                & (use.edition == ref.edition)
                & (use.source == ref.source)
                & (use.revision == ref.revision)
                & (use.code == ref.code)
                & (use.application == ref.application),
            )
            .where(
                ref.release_id == release_id,
                ref.edition == edition,
                ref.application == application,
                ref.location == location,
                ref.purpose == purpose,
                ref.artifact_digest == artifact_digest,
                ref.source == target.source,
                ref.revision == target.revision,
                ref.code == target.code,
                use.purpose == purpose,
                use.stage == "contract",
            )
        )
        if not approved:
            raise CatalogConflict(
                "No matching field reference for this purpose and edition"
            )
