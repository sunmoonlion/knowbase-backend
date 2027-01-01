"""Seed holdings through the web app's reservation, comparison and decision."""

from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.services.user_library_service import UserLibraryService
from app.domain.library_intake import PART, IntakeDecision, Manifest, UploadBase
from app.domain.user_library import ContentVersion, Description, Material
from app.infrastructure.repositories import library_intake as intake
from app.infrastructure.repositories import library_transfers as transfers
from app.infrastructure.repositories import staging_cleanup


async def stage_file(
    db: async_sessionmaker[AsyncSession],
    library: UserLibraryService,
    subject: str,
    name: str,
    content: bytes,
    base: UploadBase | None = None,
) -> tuple[UUID, UUID, str]:
    batch, item = uuid4(), uuid4()
    file = Manifest(
        path=name, size=len(content), sha256=sha256(content).hexdigest(), base=base
    )
    async with db() as session:
        state = await transfers.reserve(
            session, subject, batch, item, file, library.now()
        )
        for index in state.missing:
            part = content[index * PART : (index + 1) * PART]
            await transfers.receive(
                session, subject, batch, item, index, part, library.uploads
            )
        row = await transfers.lookup(session, subject, batch, item)
        stamp, _, _ = await intake.compare(session, row, 0)
    return batch, item, stamp


async def place_file(
    db: async_sessionmaker[AsyncSession],
    library: UserLibraryService,
    subject: str,
    name: str | None,
    content: bytes,
    *,
    base: tuple[str, int] | None = None,
    description: Description | None = None,
    confirm: bool = False,
    license_: Literal["self", "via_expert", "sale"] = "self",
    attest: bool = False,
    process: bool = False,
    clean_parts: bool = True,
) -> tuple[Material, ContentVersion]:
    target = UploadBase(material_id=UUID(base[0]), version_no=base[1]) if base else None
    if not name and base:
        name = (await library.get(subject, base[0], version_no=base[1])).material.name
    assert name
    batch, item, stamp = await stage_file(db, library, subject, name, content, target)
    decision = IntakeDecision(
        review=stamp,
        action="append" if target else "new",
        material_id=target.material_id if target else None,
        expected_version=target.version_no if target else None,
        process=process,
        license=license_,
        attest=attest,
    )
    async with db() as session:
        saved = await intake.save(
            session,
            library.uploads,
            subject,
            batch,
            item,
            decision,
            description,
            confirm,
        )
        if clean_parts:
            await staging_cleanup.clean(
                session, library.now(), library.objects, library.prefix
            )
    entry = await library.get(
        subject, str(saved.material_id), version_no=saved.version_no
    )
    return entry.material, entry.version
