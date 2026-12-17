"""Open a library citation using this viewer's current access to the source."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.knowledge_retrieval_service import read_citation
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(prefix="/web/v1", tags=["Citations"])


@router.get("/citations/{evidence_id}/source")
async def citation_source(
    evidence_id: UUID,
    principal: Annotated[Principal, Depends(get_web_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await read_citation(session, evidence_id, principal)
