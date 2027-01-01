"""页面目的地和本人当前清单允许的直达上传。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response

from app.application.services.user_resolution_service import UserResolutionService
from app.domain.cross_app import UPLOAD_REF
from app.domain.security import Principal
from app.domain.user_data import UserDataError, not_found
from app.domain.vocabulary import DOC_TYPES
from app.infrastructure.repositories.upload_references import locate
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_resolution_routes import get_user_resolution_service
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.schemas.cross_app import (
    LinksRead,
    TargetRead,
    UploadFields,
    UploadRequestRead,
)
from core.config import Settings, get_settings

router = APIRouter(prefix="/web/v1/cross-app", tags=["Cross-app links"])


WebUser = Annotated[Principal, Depends(get_web_current_user)]
Config = Annotated[Settings, Depends(get_settings)]


@router.get("/links", response_model=LinksRead)
async def links(_: WebUser, settings: Config) -> LinksRead:
    """这个应用会把用户带去哪些应用、各自网页端的地址。页面只在一处用它拼链接。"""
    return LinksRead(
        app=settings.app_slug,
        targets={
            name: TargetRead(web_base_url=target.web_base_url)
            for name, target in settings.cross_app_targets().items()
        },
    )


@router.get("/uploads/{ref}", response_model_exclude_none=True)
async def upload_request(
    user: WebUser,
    settings: Config,
    ref: Annotated[str, Path(pattern=UPLOAD_REF.pattern)],
    response: Response,
    service: Annotated[UserResolutionService, Depends(get_user_resolution_service)],
) -> UploadRequestRead:
    """Resume a draft without binding it or changing display rights."""
    response.headers["Cache-Control"] = "private, no-store"

    async def read() -> UploadRequestRead:
        page, index = await locate(ref)
        source = settings.cross_app_sources().get("knowbench")
        if not source:
            raise not_found("upload_link")
        try:
            current = await service.get_resolution(
                user.subject, source.app, str(page.resolution), None
            )
        except UserDataError as exc:
            if exc.status == 404:
                raise not_found("upload_link") from exc
            raise
        key = current.uploads().get(index)
        if current.revision != page.revision or key is None or not key.subject:
            raise not_found("upload_link")
        return UploadRequestRead(
            app="knowbench",
            expires=page.expires,
            return_url=source.back_to(page.task),
            prefill=UploadFields(
                subject=key.subject,
                doc_type=key.doc_type if key.doc_type in DOC_TYPES else None,
                period_start=key.period_start,
                period_end=key.period_end,
                edition=key.edition,
            ),
        )

    return await call(read)
