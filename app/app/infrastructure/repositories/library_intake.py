"""Recheck the user's actual comparison and file one item under its original receipt."""

from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.upload_preparation import UploadPreparation
from app.domain.library_intake import Candidate, IntakeDecision, IntakeReceipt, Manifest
from app.domain.personal_filing import digest
from app.domain.user_data import check_size, conflict, kind_of, not_found, refused
from app.domain.user_library import PUBLIC_OWNER, Description
from app.infrastructure.models.library_intake import UploadItem
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import library_folders as folders
from app.infrastructure.repositories import library_transfers as transfers
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.library_search import lock_materials
from app.infrastructure.repositories.user_library import (
    append_version,
    insert_upload,
    next_version,
    space_used,
)


async def compare(
    db: AsyncSession, row: UploadItem, page: int
) -> tuple[str, list[Candidate], bool]:
    file = Manifest.model_validate(row.manifest)
    exact = Version.sha256 == file.sha256
    current = Item.current_version == Version.version_no
    target = Item.id == file.base.material_id if file.base else Item.name == file.name
    visible = (
        transfers.visible_versions(row.subject)
        .add_columns(next_version)
        .where(
            or_(
                (Item.owner_subject == row.subject) & (Item.content_origin == "upload"),
                (Item.owner_subject == PUBLIC_OWNER)
                & (Item.content_origin == "disclosure"),
            ),
            or_(exact, target & current),
        )
        .order_by(
            (target & current).desc(),
            exact.desc(),
            current.desc(),
            Item.id,
            Version.version_no.desc(),
        )
    )
    rows = (await db.execute(visible.offset(page * 50).limit(51))).all()
    if page and not rows:
        raise conflict("upload_review_changed", "return to the first comparison")
    choices = [
        Candidate(
            material_id=m.id,
            version_no=v.version_no,
            name=m.name,
            subject=m.subject_code,
            doc_type=m.doc_type,
            period_start=m.period_start,
            period_end=m.period_end,
            disclosed_on=v.disclosed_on or m.disclosed_on,
            edition=m.doc_edition or "full",
            same_name=m.name == file.name,
            same_content=v.sha256 == file.sha256,
            public=m.owner_subject == PUBLIC_OWNER,
            next_version=following
            if m.owner_subject == row.subject
            and (file.base is None or m.id == file.base.material_id)
            and v.version_no == m.current_version
            and v.sha256 != file.sha256
            else None,
        )
        for m, v, following in rows[:50]
    ]
    stamp = digest(
        {
            "upload": str(row.id),
            "file": row.manifest,
            "page": page,
            "versions": [
                (
                    str(m.id),
                    m.current_version,
                    m.updated_at.isoformat(),
                    str(v.id),
                    v.sha256,
                    following,
                )
                for m, v, following in rows
            ],
        }
    )
    return stamp, choices, len(rows) > 50


async def ready(
    service: UploadPreparation, row: UploadItem
) -> tuple[bytes, dict[str, str]]:
    transfers.require_open(row, service.now())
    parts = await transfers.observed_parts(row, service)
    return await transfers.assembled(row, service, parts), parts


async def _destination(db: AsyncSession, subject: str, request: IntakeDecision) -> None:
    await folders.lock_folders(db, subject)
    if not request.folder:
        return
    nodes = {n.id: n for n in (await folders.tree(db, subject)).items}
    path = []
    key = request.folder
    while key:
        if key not in nodes:
            raise not_found("folder")
        path.append(nodes[key].name)
        key = nodes[key].parent
    if path[::-1] != request.folder_path:
        raise conflict("folder_changed", "check destination again")


async def _target(
    db: AsyncSession, row: UploadItem, request: IntakeDecision
) -> int | None:
    if request.material_id and request.expected_version:
        if not await lock_materials(
            db, row.subject, [(request.material_id, request.expected_version)]
        ):
            raise not_found()
    stamp, choices, _ = await compare(db, row, request.page)
    if request.review != stamp:
        raise conflict("upload_review_changed", "review the current comparison")
    if request.action == "new":
        return None
    for c in choices:
        if (c.material_id, c.version_no) == (
            request.material_id,
            request.expected_version,
        ):
            if request.action == "reference" and c.same_content:
                return None
            if request.action == "append" and c.next_version:
                return c.next_version
    raise refused("upload_choice_invalid", "select a permitted comparison")


async def _write(
    db: AsyncSession,
    service: UploadPreparation,
    row: UploadItem,
    request: IntakeDecision,
    description: Description | None,
    confirm: bool,
    content: bytes,
    following: int | None,
) -> tuple[UUID, int]:
    file = Manifest.model_validate(row.manifest)
    owner = row.subject
    if request.action == "reference":
        assert request.material_id and request.expected_version
        return request.material_id, request.expected_version
    check_size(file.size, await space_used(db, owner))
    key = f"{transfers.root(service.prefix, row)}/original"
    if request.action == "new":
        material, version, holding, uses, logs = await service.prepare_upload(
            owner,
            file.name,
            content,
            description,
            confirm,
            request.license,
            request.attest,
            request.process,
            await catalog(db),
            key,
        )
        await insert_upload(db, material, version, holding, uses, logs)
    else:
        assert request.material_id and following
        version = service.content_version(
            owner,
            str(request.material_id),
            following,
            kind_of(file.name, content),
            content,
            service.now(),
            key,
        )
        uses = [service.processing_basis(owner, version)] if request.process else []
        await append_version(db, version, uses)
    await service.objects.put(key, content, version.media_type)
    return UUID(version.material_id), version.version_no


async def save(
    db: AsyncSession,
    service: UploadPreparation,
    subject: str,
    batch: UUID,
    item: UUID,
    request: IntakeDecision,
    description: Description | None,
    confirm: bool,
) -> IntakeReceipt:
    decision = digest(request.model_dump(mode="json"))
    async with db.begin():
        row = await transfers.lookup(db, subject, batch, item)
        if row.receipt:
            if row.decision != decision:
                raise conflict("upload_saved", "read the original receipt")
            return IntakeReceipt.model_validate(row.receipt)
        content, row.parts = await ready(service, row)
        await _destination(db, subject, request)
        following = await _target(db, row, request)
        mid, version = await _write(
            db, service, row, request, description, confirm, content, following
        )
        if request.folder:
            await folders.file_upload(db, subject, request.folder, mid, version, row.id)
        result = IntakeReceipt(
            action=request.action,
            material_id=mid,
            version_no=version,
            folder=request.folder,
            process=request.process,
        )
        row.state = "saved"
        row.decision = decision
        row.receipt = result.model_dump(mode="json")
        return result
