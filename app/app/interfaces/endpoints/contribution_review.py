"""Only the current contribution reviewer can see the submitted disclosure."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.application.dto import contributions as m
from app.infrastructure.repositories import contribution_review as review
from app.infrastructure.repositories.contribution_record import DUTY
from app.infrastructure.repositories.intake_case import Assigned
from app.interfaces.endpoints.access_review import assignment
from app.interfaces.endpoints.sharing import Library
from app.interfaces.endpoints.user_data_errors import call

router = APIRouter(prefix="/admin/v1/user-data/contributions", tags=["管理-公开贡献"])


def reviewer(source: Annotated[Assigned, Depends(assignment)]) -> Assigned:
    return Assigned(source.db, source.operator, duty=DUTY)


Reviewer = Annotated[Assigned, Depends(reviewer)]


@router.get("")
async def contribution_history(
    a: Reviewer, query: Annotated[m.ArchiveQuery, Query()]
) -> m.Archive:
    return await review.archive(a, query)


@router.get("/receipts/{operation}")
async def contribution_review_receipt(operation: UUID, a: Reviewer) -> m.Reviewed:
    return await review.resolution(a, operation)


@router.get("/{case}")
async def review_contribution(
    case: UUID, revision: Annotated[int, Query(ge=1)], a: Reviewer
) -> m.ReviewCopy:
    return await review.review(a, case, revision)


@router.post("/{case}")
async def decide_contribution(case: UUID, body: m.Review, a: Reviewer) -> m.Reviewed:
    return await review.resolution(a, body.operation, (case, body))


@router.get("/{case}/attachment")
async def contribution_attachment(
    a: Reviewer,
    case: UUID,
    revision: Annotated[int, Query(ge=1)],
    preview: m.Digest,
    lib: Library,
) -> Response:
    content, receipt = await call(
        lambda: review.attachment(a, case, revision, preview, lib)
    )
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment",
            "X-Read-Id": str(receipt),
        },
    )
