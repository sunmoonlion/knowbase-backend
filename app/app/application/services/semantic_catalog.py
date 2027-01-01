"""Reconcile shared releases and search pinned definitions. No instance permissions."""

from app.application.ports.semantic_catalog import CatalogStore, IndexStore
from app.domain.semantic_catalog import (
    CatalogConflict,
    Release,
    SlotSource,
    foundation,
    manifest,
)
from app.domain.semantic_index import (
    CatalogCursor,
    CatalogInputs,
    CatalogPage,
    CatalogQuery,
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
    inputs: CatalogInputs,
    *,
    install: bool = False,
) -> tuple[Release, UsageIndex]:
    """Share the transaction. Verify the full projection on every retry."""
    sources = foundation(slots)
    release = manifest(release_id, sources)
    index = build_index(release_id, edition, sources, inputs)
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
    if after and not rows:
        raise CatalogConflict("Cursor points beyond the selected definitions")
    reverse = after is not None and after.reverse
    items = tuple(rows[: query.limit])
    if reverse:
        items = items[::-1]

    def cursor(back: bool) -> CatalogCursor | None:
        available = len(rows) > query.limit if back == reverse else after is not None
        if not available:
            return None
        item = items[0 if back else -1]
        target = Target(
            source=item.source, revision=item.revision, code=item.concept.code
        )
        return CatalogCursor.at(query, target, back)

    return CatalogPage(
        items=items, previous_cursor=cursor(True), next_cursor=cursor(False)
    )
