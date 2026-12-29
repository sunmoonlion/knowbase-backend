"""Internal operations for isolated imports. No live user or tenant data."""

from app.application.ports.semantic_catalog import CatalogStore, IndexStore
from app.domain.semantic_catalog import Match, Release, SlotSource, foundation, manifest
from app.domain.semantic_index import (
    CatalogQuery,
    SupplyContract,
    UsageIndex,
    build_index,
)


async def reconcile(
    store: CatalogStore,
    search: IndexStore,
    release_id: str,
    edition: str,
    slots: SlotSource,
    supply: SupplyContract,
    *,
    install: bool = False,
) -> tuple[Release, UsageIndex]:
    """Share the transaction. Verify the full projection on every retry."""
    sources = foundation(slots)
    release = manifest(release_id, sources)
    index = build_index(release_id, edition, sources, supply)
    if install:
        await store.install(release, sources)
    await store.verify(release, sources)
    if install:
        await search.index(index)
    await search.verify_index(index)
    return release, index


async def candidates(
    search: IndexStore, query: CatalogQuery
) -> tuple[list[Match], bool]:
    """Exact lookup. Keep pagination visible even when only one item is shown."""
    rows = await search.lookup(query)
    return rows[: query.limit], len(rows) > query.limit
