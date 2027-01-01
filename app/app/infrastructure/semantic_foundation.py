"""Reconcile the approved sources for migrations and governance."""

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.semantic_catalog import reconcile
from app.domain import vocabulary
from app.domain.semantic_catalog import CatalogConflict, SlotSource
from app.domain.semantic_index import (
    EDITION,
    INDEX_PIN,
    RELEASE,
    SOURCE_PIN,
    CatalogInputs,
    UsageIndex,
)
from app.domain.statement_mapping import locations
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository
from app.infrastructure.repositories.semantic_index import SemanticIndexRepository

SLOTS = Path(__file__).with_name("semantic_slots.json")


def check_pins(source: str, index: str) -> None:
    if (source, index) != (SOURCE_PIN, INDEX_PIN):
        raise CatalogConflict("Foundation inputs differ from the pinned release")


async def approved_index(session: AsyncSession, *, install: bool = False) -> UsageIndex:
    slots = SlotSource.model_validate_json(SLOTS.read_bytes())
    inputs = CatalogInputs(
        version=vocabulary.VOCAB_VERSION,
        classes={code: parent for code, (_, parent) in vocabulary.DOC_TYPES.items()},
        mappings=locations(),
    )
    release, index = await reconcile(
        SemanticCatalogRepository(session),
        SemanticIndexRepository(session),
        RELEASE,
        EDITION,
        slots,
        inputs,
        install=install,
    )
    check_pins(release.digest, index.digest)
    return index
