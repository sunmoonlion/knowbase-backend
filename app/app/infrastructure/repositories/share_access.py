"""Read through a single grant. Check it again after retrieving and verifying bytes."""

import asyncio
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.application.dto import sharing as m
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.library_reader import (
    ReadingPage,
    ReadingPin,
    ReadingRow,
    ReadWindow,
    reading_page,
)
from app.domain.user_library import ContentVersion
from app.infrastructure.models.user_data import (
    UserDataFactRaw as Raw,
)
from app.infrastructure.models.user_data import (
    UserDataRead,
)
from app.infrastructure.models.user_data import (
    UserDataRendition as Rendition,
)
from app.infrastructure.repositories.personal_table import table_row
from app.infrastructure.repositories.share_scope import (
    Context,
    binding,
    lock,
    pins,
    stale,
)
from app.infrastructure.repositories.user_library import content_version


@dataclass(frozen=True)
class Selection:
    version: ContentVersion
    owner: str
    pin: m.Pin


async def _select(
    a: Context, key: UUID, query: m.Open, download: bool = False
) -> Selection:
    asset = await lock(a, key)
    g = asset.grant
    if not g or g.recipient != a.actor or not await binding(a, g):
        raise NotFoundError()
    if g.revision != query.revision:
        raise stale()
    pin = (await pins(a, asset)).get(query.kind)
    if not pin or g.state(a.now()) != "active":
        raise ForbiddenError()
    if download and g.terms.use != "download":
        raise ForbiddenError()
    return Selection(content_version(asset.version), asset.item.owner_subject, pin)


async def _record(
    a: Context,
    key: UUID,
    s: Selection,
    q: m.Open,
    id: UUID,
    evidence: dict[str, object],
    download: bool = False,
) -> None:
    async with a.db.begin():
        latest = await _select(a, key, q, download)
        if latest != s:
            raise stale()
        a.db.add(
            UserDataRead(
                id=id,
                owner_subject=s.owner,
                app="knowbase",
                item_id=UUID(s.version.material_id),
                sha256=s.version.sha256,
                version_no=s.version.version_no,
                reader=a.actor,
                at=a.now(),
                operation="content" if q.kind == "original" else "rendition",
                reading={
                    "kind": "sharing",
                    "range": evidence,
                    "share": str(key),
                    "revision": q.revision,
                    "reading": q.kind,
                    "pin": s.pin.model_dump(),
                    "delivery": "download" if download else "read",
                },
            )
        )


async def download(
    a: Context, key: UUID, revision: int, lib: UserLibraryService
) -> tuple[bytes, UUID]:
    q = m.Open(revision=revision, kind="original")
    async with a.db.begin():
        s = await _select(a, key, q, True)
    content = await lib.verified_blob(s.version)
    id = uuid4()
    await _record(a, key, s, q, id, {"kind": "original"}, True)
    return content, id


async def _table(a: Context, s: Selection, offset: int) -> ReadingPage:
    """Only the approved raw table. Never include library links, notes or analysis."""
    raw = (
        select(Raw)
        .join(Rendition, Raw.rendition_id == Rendition.id)
        .where(
            Raw.item_id == UUID(s.version.material_id),
            Raw.version_no == s.version.version_no,
            Rendition.version_id == UUID(s.version.id),
            Rendition.kind == "table",
            Rendition.rendition_no == s.pin.revision,
            Rendition.sha256 == s.pin.sha256,
        )
    )
    total = await a.db.scalar(select(func.count()).select_from(raw.subquery())) or 0
    rows = []
    for row in await a.db.scalars(raw.order_by(Raw.ordinal).offset(offset).limit(20)):
        f = table_row(row, row.ordinal + 1)
        rows.append(
            ReadingRow(
                number=f.number,
                values=[
                    f.label,
                    f.value,
                    f.unit,
                    f.currency,
                    f.period_end.isoformat() if f.period_end else None,
                ],
            )
        )
    return ReadingPage(
        offset=offset,
        version_no=s.version.version_no,
        sha256=s.version.sha256,
        rendition=None,
        kind="table",
        sheets=["1"],
        sheet=0,
        columns=["label", "value", "unit", "currency", "period"],
        rows=rows,
        scanned=total,
        total=total,
    )


async def read(
    a: Context, key: UUID, q: m.Open, lib: UserLibraryService, runs: UserRunService
) -> ReadingPage:
    async with a.db.begin():
        s = await _select(a, key, q)
        table = await _table(a, s, q.offset) if q.kind == "table" else None
    pin = None
    if q.kind in ("text", "pages"):
        pin = ReadingPin(kind=q.kind, rendition_no=s.pin.revision, sha256=s.pin.sha256)
    window = ReadWindow(
        sha256=s.version.sha256, rendition=pin, sheet=q.sheet, offset=q.offset
    )
    if table is not None:
        page = table
    else:
        content = (
            await runs.prepared_content(s.version.id, pin)
            if pin
            else await lib.verified_blob(s.version)
        )
        page = await asyncio.to_thread(reading_page, s.version, content, window)
    await _record(a, key, s, q, page.read_id, page.evidence(window))
    return page
