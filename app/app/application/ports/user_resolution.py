"""解析的端口（SDD 0043 第三节）。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Protocol

from app.domain.edition_selection import Use
from app.domain.edition_views import Progress
from app.domain.fact_needs import DatedFact, FactKey
from app.domain.processing_order import Kind
from app.domain.user_library import Holding
from app.domain.user_resolution import (
    BoundEdition,
    Candidate,
    Confirmation,
    DescriptionKey,
    IndustryPins,
    Preference,
    Resolution,
)


class ResolutionRepository(Protocol):
    async def candidates(
        self,
        subject: str,
        app: str,
        key: DescriptionKey,
        *,
        public_access: bool = False,
        use: Use | None = None,
    ) -> list[Candidate]: ...

    async def fact_candidates(
        self,
        subject: str,
        app: str,
        key: FactKey,
        *,
        public_access: bool = False,
        use: Use | None = None,
    ) -> list[tuple[Candidate, list[DatedFact]]]: ...

    async def check_industries(
        self, pins: IndustryPins, *, continuing: bool
    ) -> None: ...

    async def add_resolution(
        self,
        resolution: Resolution,
        *,
        expected_revision: int,
        continuing: bool = False,
    ) -> Resolution:
        """Append only if the latest revision matches the snapshot (0 for new)."""
        ...

    async def reading_progress(
        self, candidate: Candidate, kind: Kind, key: FactKey | None
    ) -> Progress: ...

    def editions(
        self, subject: str, material_id: str, version_no: int
    ) -> AsyncGenerator[Resolution]: ...

    async def resolution(
        self, resolution_id: str, revision: int | None = None
    ) -> Resolution | None: ...

    async def add_confirmation(
        self,
        confirmation: Confirmation,
        ready: tuple[BoundEdition, ...],
        references: tuple[Holding, ...],
    ) -> None: ...

    async def confirmation(self, confirmation_id: str) -> Confirmation | None: ...

    async def preferences(self, subject: str, consumer: str) -> list[Preference]: ...

    async def save_preference(
        self, preference: Preference, key: DescriptionKey
    ) -> Preference: ...
