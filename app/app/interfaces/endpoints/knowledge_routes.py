from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.knowledge import (
    IndexPage,
    IndexReceipt,
    IndexRequest,
    RAGFlowConfigCheckRead,
)
from app.domain.security import Principal
from app.infrastructure.external.ragflow import check_ragflow_config as probe_ragflow
from app.infrastructure.repositories import index_cases
from app.infrastructure.repositories.origin_review import Assigned
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import require_knowbase_admin
from core.config import get_settings

router = APIRouter(prefix="/knowledge", tags=["知识入库"])


@router.get("/ragflow/config-check", response_model=RAGFlowConfigCheckRead)
async def check_ragflow_config():
    result = await probe_ragflow(get_settings())
    return {
        "enabled": result.enabled,
        "reachable": result.reachable,
        "has_default_embedding": result.has_default_embedding,
        "ready": result.enabled and result.reachable and result.has_default_embedding,
        "issues": result.issues,
        "details": result.details,
    }


Viewer = Annotated[Principal, Depends(require_knowbase_admin)]
DB = Annotated[AsyncSession, Depends(get_db_session)]


@router.get("/reading-indexes")
async def index_queue(
    user: Viewer,
    db: DB,
    job: UUID | None = None,
    case: UUID | None = None,
    reading: UUID | None = None,
    after: UUID | None = None,
) -> IndexPage:
    """入库岗查看按正文版本分开的网页与取证索引，或从领办工单定位。"""
    return await index_cases.index_page(
        Assigned(db, user), job=job, case=case, reading=reading, after=after
    )


@router.post("/index-cases/{case}")
async def index_decide(
    case: UUID, request: IndexRequest, user: Viewer, db: DB
) -> IndexReceipt:
    """在本人已领异常中按原号核验或只重做已明确失败的索引。"""
    return await index_cases.act(Assigned(db, user), case, request)


@router.get("/index-receipts/{operation}")
async def index_result(operation: UUID, user: Viewer, db: DB) -> IndexReceipt:
    """换端或回执丢失后仅按原操作号核对决定。"""
    return await index_cases.index_receipt(Assigned(db, user), operation)
