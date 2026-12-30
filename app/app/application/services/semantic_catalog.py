"""Internal operations for isolated imports. No live user or tenant data."""

from app.application.ports.semantic_catalog import CatalogStore, IndexStore
from app.domain.semantic_catalog import Release, SlotSource, foundation, manifest
from app.domain.semantic_index import (
    CatalogCursor,
    CatalogPage,
    CatalogQuery,
    SupplyContract,
    Target,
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
    search: IndexStore, query: CatalogQuery, *, after: CatalogCursor | None = None
) -> CatalogPage:
    """Discovery alone never authorizes a binding, even for a single hit."""
    rows = await search.lookup(query, after)
    items = tuple(rows[: query.limit])
    cursor = None
    if len(rows) > query.limit:
        last = items[-1]
        cursor = CatalogCursor.at(
            query,
            Target(source=last.source, revision=last.revision, code=last.concept.code),
        )
    return CatalogPage(items=items, next_cursor=cursor, continued=after is not None)
