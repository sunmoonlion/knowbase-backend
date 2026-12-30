"""Storage boundary for curated, versioned definitions only."""

from typing import Protocol

from app.domain.semantic_catalog import Match, Release, Snapshot, Source
from app.domain.semantic_index import (
    Application,
    CatalogCursor,
    CatalogQuery,
    Purpose,
    Reference,
    Target,
    UsageIndex,
)


class CatalogStore(Protocol):
    async def install(
        self, release: Release, sources: tuple[Snapshot, ...]
    ) -> None: ...

    async def verify(self, release: Release, sources: tuple[Snapshot, ...]) -> None: ...

    async def resolve(
        self, release_id: str, source: Source, revision: str, code: str
    ) -> Match: ...


class IndexStore(Protocol):
    async def index(self, index: UsageIndex) -> None: ...

    async def verify_index(self, index: UsageIndex) -> None: ...

    async def lookup(
        self, query: CatalogQuery, after: CatalogCursor | None
    ) -> list[Match]: ...

    async def references_for(
        self, release_id: str, edition: str, target: Target
    ) -> list[Reference]: ...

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
    ) -> None: ...
