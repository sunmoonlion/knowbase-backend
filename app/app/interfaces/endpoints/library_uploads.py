"""The personal upload panel resumes a batch from these receipts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.application.services.user_library_service import UserLibraryService
from app.domain.library_intake import (
    PART,
    Candidate,
    IntakeDecision,
    IntakeReceipt,
    Manifest,
    RecentBatch,
    Supplement,
    Transfer,
)
from app.domain.recognition import Recognition
from app.domain.security import Principal
from app.domain.vocabulary import class_of
from app.infrastructure.repositories import library_intake as intake
from app.infrastructure.repositories import library_transfers as transfers
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.reading_returns import supplement
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import (
    _body,
    _description,
    get_user_library_service,
)
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.schemas.user_library import DescriptionIn
from app.interfaces.schemas.web_library import RecognitionRead, RecognizedDescription

router = APIRouter(prefix="/uploads")
DB = Annotated[AsyncSession, Depends(get_db_session)]
User = Annotated[Principal, Depends(get_web_current_user)]
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]


@router.get("")
async def recent(user: User, db: DB) -> list[RecentBatch]:
    return await transfers.recent(db, user.subject)


@router.get("/{batch}")
async def status(batch: UUID, user: User, db: DB, service: Library) -> list[Transfer]:
    return await call(
        lambda: transfers.read_batch(db, user.subject, batch, service.uploads)
    )


@router.post("/{batch}/{item}/returns/{request}")
async def answer(
    batch: UUID, item: UUID, request: UUID, user: User, db: DB, payload: Supplement
) -> Supplement:
    """本人从原批次补交该项的说明，在同一行查回，不派工。"""
    return await call(
        lambda: supplement(db, user.subject, batch, item, request, payload)
    )


@router.post("/{batch}/{item}")
async def reserve(
    batch: UUID, item: UUID, file: Manifest, user: User, db: DB, service: Library
) -> Transfer:
    return await call(
        lambda: transfers.reserve(db, user.subject, batch, item, file, service.now())
    )


@router.put("/{batch}/{item}/parts/{index}")
async def transfer(
    batch: UUID,
    item: UUID,
    index: int,
    request: Request,
    user: User,
    db: DB,
    service: Library,
) -> Transfer:
    content = await _body(request, PART)
    return await call(
        lambda: transfers.receive(
            db,
            user.subject,
            batch,
            item,
            index,
            content,
            service.uploads,
        )
    )


@router.delete("/{batch}/{item}")
async def remove(
    batch: UUID, item: UUID, user: User, db: DB, service: Library
) -> Transfer:
    return await call(
        lambda: transfers.withdraw(db, user.subject, batch, item, service.now())
    )


def _recognition(found: Recognition) -> RecognitionRead:
    d = found.description
    return RecognitionRead(
        description=RecognizedDescription(
            subject=d.subject,
            doc_type=d.doc_type,
            doc_class=class_of(d.doc_type) if d.doc_type else None,
            period_start=d.period_start,
            period_end=d.period_end,
            disclosed_on=d.disclosed_on,
            data_format=d.data_format,
            edition=d.edition,
            topics=list(d.topics),
            industry=d.industry,
            classification_revision=d.classification_revision,
            language=d.language,
            attributes=dict(d.attributes),
        ),
        fields=list(found.fields),
        rules_version=found.rules_version,
        read_first_page=found.read_first_page,
    )


class Review(BaseModel):
    review: str
    recognition: RecognitionRead
    candidates: list[Candidate]
    more: bool


class Save(IntakeDecision):
    description: DescriptionIn | None = None


@router.get("/{batch}/{item}/review")
async def review(
    batch: UUID,
    item: UUID,
    user: User,
    db: DB,
    service: Library,
    page: int = Query(ge=0, le=100000, default=0),
) -> Review:
    row = await call(lambda: transfers.lookup(db, user.subject, batch, item))
    content, _ = await call(lambda: intake.ready(service.uploads, row))
    stamp, choices, more = await call(lambda: intake.compare(db, row, page))
    current = await call(lambda: catalog(db))
    found = await call(
        lambda: service.uploads.recognize(
            Manifest.model_validate(row.manifest).name, content, catalog=current
        )
    )
    return Review(
        review=stamp, candidates=choices, more=more, recognition=_recognition(found)
    )


@router.post("/{batch}/{item}/save")
async def save(
    batch: UUID, item: UUID, user: User, db: DB, service: Library, request: Save
) -> IntakeReceipt:
    details = request.description
    if details and request.action != "new":
        raise AppException(
            code="upload_choice_invalid",
            status_code=422,
            msg="check the selected action",
        )
    return await call(
        lambda: intake.save(
            db,
            service.uploads,
            user.subject,
            batch,
            item,
            request,
            _description(details) if details else None,
            details.confirm if details else False,
        )
    )
