"""Atomic inserts and exact reconciliation of published source projections."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.semantic_catalog import (
    CatalogConflict,
    Concept,
    Match,
    Release,
    Snapshot,
    Source,
    fingerprint,
)
from app.infrastructure.models import (
    SemanticConcept,
    SemanticLabel,
    SemanticPreset,
    SemanticRelease,
    SemanticReleaseSource,
    SemanticSource,
)


class SemanticCatalogRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def install(self, release: Release, sources: tuple[Snapshot, ...]) -> None:
        # One transaction per release. Order shared sources before dependent records.
        new_id = await self.session.scalar(
            insert(SemanticRelease)
            .values(release_id=release.release_id, digest=release.digest)
            .on_conflict_do_nothing()
            .returning(SemanticRelease.release_id)
        )
        if new_id is None:
            existing = await self.session.get(SemanticRelease, release.release_id)
            if existing is None or existing.digest != release.digest:
                raise CatalogConflict("Release id already has another manifest")
            return
        for item in sorted(sources, key=lambda s: s.source):
            key = {"source": item.source, "revision": item.revision}
            created = await self.session.scalar(
                insert(SemanticSource)
                .values(**key, digest=item.digest, snapshot=item.raw)
                .on_conflict_do_nothing()
                .returning(SemanticSource.source)
            )
            if created is not None:
                await self._project(item)
            else:
                old = await self.session.get(SemanticSource, key)
                if old is None or old.digest != item.digest:
                    raise CatalogConflict("Source revision already has another digest")
            await self.session.execute(
                insert(SemanticReleaseSource).values(**key, release_id=new_id)
            )

    async def _project(self, item: Snapshot) -> None:
        key = {"source": item.source, "revision": item.revision}
        await self.session.execute(
            insert(SemanticConcept),
            [
                {
                    **key,
                    "code": c.code,
                    "label": c.label,
                    "kind": c.kind,
                    "attributes": {**c.attributes, "aliases": list(c.aliases)},
                }
                for c in item.concepts
            ],
        )
        await self.session.execute(
            insert(SemanticLabel),
            [
                {**key, "code": c.code, "normalized": name}
                for c in item.concepts
                for name in c.labels()
            ],
        )
        if item.presets:
            await self.session.execute(
                insert(SemanticPreset),
                [
                    {**key, "preset": name, "code": p.code, "shape": p.shape}
                    for name, p in item.presets
                ],
            )

    async def verify(self, release: Release, sources: tuple[Snapshot, ...]) -> None:
        """Check raw evidence and every derived row, even on an idempotent retry."""
        saved = await self.session.get(
            SemanticRelease, release.release_id, populate_existing=True
        )
        if saved is None or saved.digest != release.digest:
            raise CatalogConflict("Release mismatch")
        rows = await self.session.execute(
            select(SemanticReleaseSource.source, SemanticReleaseSource.revision).where(
                SemanticReleaseSource.release_id == release.release_id
            )
        )
        if set(rows) != {(s.source, s.revision) for s in sources}:
            raise CatalogConflict("Release source mismatch")
        for item in sources:
            await self._verify_source(item)

    async def _verify_source(self, item: Snapshot) -> None:
        key = {"source": item.source, "revision": item.revision}
        raw = await self.session.get(SemanticSource, key, populate_existing=True)
        if (
            raw is None
            or item.digest != raw.digest
            or fingerprint(raw.snapshot) != raw.digest
        ):
            raise CatalogConflict("Source snapshot mismatch")
        concepts = await self.session.scalars(
            select(SemanticConcept)
            .filter_by(**key)
            .execution_options(populate_existing=True)
        )
        if {c.code: self.read_concept(c) for c in concepts} != {
            c.code: c for c in item.concepts
        }:
            raise CatalogConflict("Concept mismatch")
        names = await self.session.execute(
            select(SemanticLabel.code, SemanticLabel.normalized).filter_by(**key)
        )
        if set(names) != {(c.code, n) for c in item.concepts for n in c.labels()}:
            raise CatalogConflict("Label mismatch")
        shapes = await self.session.execute(
            select(
                SemanticPreset.preset, SemanticPreset.code, SemanticPreset.shape
            ).filter_by(**key)
        )
        if {n: (k, fingerprint(s)) for n, k, s in shapes} != {
            n: (p.code, fingerprint(p.shape)) for n, p in item.presets
        }:
            raise CatalogConflict("Preset mismatch")

    @staticmethod
    def read_concept(row: SemanticConcept) -> Concept:
        attrs = dict(row.attributes)
        aliases = attrs.pop("aliases")
        if not isinstance(aliases, list):
            raise CatalogConflict("Missing aliases")
        return Concept.model_validate(
            dict(
                code=row.code,
                kind=row.kind,
                label=row.label,
                aliases=tuple(aliases),
                attributes=attrs,
            )
        )

    async def resolve(
        self, release_id: str, source: Source, revision: str, code: str
    ) -> Match:
        ref = await self.session.get(SemanticReleaseSource, (release_id, source))
        if ref is None or ref.revision != revision:
            raise LookupError("Reference outside pinned release")
        row = await self.session.get(SemanticConcept, (source, revision, code))
        if row is None:
            raise LookupError("Unknown source code")
        return Match(source=source, revision=revision, concept=self.read_concept(row))
