"""Reopen the exact decision without turning a saved candidate into permission."""

from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime

from app.application.ports.user_library import UserLibraryRepository
from app.application.ports.user_resolution import ResolutionRepository
from app.application.ports.user_runs import UserRunRepository
from app.domain.edition_views import Edition, Reference, References, Verification
from app.domain.fact_needs import FactKey
from app.domain.public_access import PublicGate
from app.domain.user_data import not_found
from app.domain.user_resolution import (
    BoundEdition,
    Candidate,
    DescriptionKey,
    NeedSpec,
    Resolution,
    ResultItem,
)


@dataclass(frozen=True)
class Review:
    item: ResultItem
    prior: tuple[Candidate, ...] = ()


@dataclass(frozen=True)
class EditionReview:
    repo: ResolutionRepository
    library: UserLibraryRepository
    runs: UserRunRepository
    gate: PublicGate

    async def reading(self, candidate: Candidate, kind: str) -> Candidate | None:
        version = await self.library.version(
            candidate.material_id, candidate.version_no
        )
        if not version:
            return None
        selected = await self.runs.current_reading(version.id, kind)
        if not selected:
            return None
        return replace(
            candidate,
            rendition_kind=selected.kind,
            rendition_no=selected.rendition_no,
            rendition_sha256=selected.sha256,
        )

    async def project(self, row: Resolution, now: datetime) -> Resolution:
        return replace(
            row,
            items=tuple(
                [(await self.check(row, item, now)).item for item in row.items]
            ),
        )

    async def check(self, row: Resolution, item: ResultItem, now: datetime) -> Review:
        prior = item.chosen + item.candidates
        if not prior:
            return Review(item)
        need = next(n for n in row.needs if n.key == item.need_key)
        use = BoundEdition(prior[0], need).usage(now)
        if isinstance(need, NeedSpec) and need.period.disclosed_by_task_date:
            use = replace(use, cutoff_day=row.params.task_date)
        allowed = self.gate.allows(row.subject)
        if isinstance(item.key, FactKey):
            facts = await self.repo.fact_candidates(
                row.subject, row.app, item.key, public_access=allowed, use=use
            )
            candidates = [c for c, _ in facts]
        else:
            candidates = await self.repo.candidates(
                row.subject, row.app, item.key, public_access=allowed, use=use
            )
        available = {
            (c.material_id, c.version_no, c.sha256, c.basis): c
            for c in candidates
            if c.usable
        }
        checked: list[Candidate] = []
        for old in prior:
            current = available.get(
                (old.material_id, old.version_no, old.sha256, old.basis)
            )
            if not current or (old.shown and not current.shown):
                return Review(
                    replace(
                        item,
                        status="unverified",
                        reason="access_changed",
                        chosen=(),
                        candidates=(),
                    )
                )
            if isinstance(need, NeedSpec) and old.rendition_kind:
                current = await self.reading(current, old.rendition_kind)
                if not current:
                    return Review(
                        replace(
                            item,
                            status="unverified",
                            reason="reading_changed",
                            chosen=(),
                            candidates=(),
                        )
                    )
            checked.append(current)
        changed = tuple(checked) != prior or (
            item.status in ("resolved", "ambiguous")
            and any(not c.finding or c.finding.state != "satisfied" for c in prior)
        )
        if changed:
            return Review(
                replace(
                    item,
                    status="unverified",
                    reason="evidence_changed",
                    chosen=(),
                    candidates=tuple(checked),
                ),
                prior,
            )
        return Review(item, prior)

    async def detail(
        self, subject: str, key: str, revision: int, position: int, now: datetime
    ) -> Verification:
        row = await self.repo.resolution(key, revision)
        if not row or row.subject != subject or not 0 <= position < len(row.items):
            raise not_found("verification")
        checked = await self.check(row, row.items[position], now)
        item = checked.item
        if (
            item.reason in ("access_changed", "reading_changed")
            or item.status == "not_shown"
        ):
            raise not_found("verification")
        need = next(n for n in row.needs if n.key == item.need_key)
        description = item.key if isinstance(item.key, DescriptionKey) else None
        kind = need.reading if isinstance(need, NeedSpec) else "table"
        editions = [
            Edition(
                progress=await self.repo.reading_progress(
                    c, kind, item.key if isinstance(item.key, FactKey) else None
                )
                if kind != "original" and item.status == "awaiting_reading"
                else None,
                in_library=c.basis != "public",
                material_id=c.material_id,
                version_no=c.version_no,
                name=c.name,
                sha256=c.sha256,
                disclosed_on=c.disclosed_on,
                rendition_no=c.rendition_no,
                rendition_sha256=c.rendition_sha256,
                finding=c.finding,
                prior=old.finding if old.finding != c.finding else None,
            )
            for c, old in zip(item.chosen + item.candidates, checked.prior, strict=True)
        ]
        return Verification(
            **_reference(row, position, item, need.name).model_dump(),
            task_ref=row.task_ref,
            need_key=need.key,
            selection=need.selection,
            reading=kind,
            subject=item.key.subject,
            start=description.period_start if description else None,
            end=item.key.period_end,
            topics=description.topics if description else (),
            industry=description.industry if description else None,
            classification_revision=description.classification_revision
            if description
            else None,
            codes=item.key.codes if isinstance(item.key, FactKey) else (),
            editions=editions,
        )

    async def history(
        self, subject: str, material_id: str, version_no: int, page: int, now: datetime
    ) -> References:
        page_size = 10
        offset = (page - 1) * page_size
        result = References(
            material_id=material_id,
            version_no=version_no,
            page=page,
            entries=[],
            more=False,
        )
        async with aclosing(
            self.repo.editions(subject, material_id, version_no)
        ) as records:
            async for row in records:
                for position, item in enumerate(row.items):
                    if not any(
                        c.shown
                        and (c.material_id, c.version_no) == (material_id, version_no)
                        for c in item.chosen + item.candidates
                    ):
                        continue
                    current = await self.check(row, item, now)
                    if not current.prior:
                        continue
                    if offset:
                        offset -= 1
                        continue
                    if len(result.entries) == page_size:
                        result.more = True
                        return result
                    need = next(n for n in row.needs if n.key == item.need_key)
                    result.entries.append(
                        _reference(row, position, current.item, need.name)
                    )
        return result


def _reference(row: Resolution, index: int, item: ResultItem, name: str) -> Reference:
    return Reference(
        reference=f"{row.id}.{row.revision}.{index}",
        name=name,
        created_at=row.created_at,
        status=item.status,
        reason=item.reason,
        app=row.app,
    )
