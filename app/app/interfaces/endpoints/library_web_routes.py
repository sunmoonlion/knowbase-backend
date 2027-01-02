"""knowbase web端自家的资料库接口 `/api/web/v1/library`（SDD 0044）。

knowbase web端是用户管自己数据的唯一入口（数据拓扑第三节）。身份是本人在 knowbase
网页登录的会话（Cookie，改动要带 CSRF，和模板的 `/api/web/v1` 一样）；会话里的 `sub`
就是别的应用换来的本人令牌里的那个 `sub`。业务一律走 `user-data/v2` 用的同一套服务
（`UserLibraryService`、`UserRunService`），这里只换身份的认法，不另写一份逻辑。

读数留痕里代办的应用记 `knowbase`（本人在 knowbase 网页上自己下载）。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_resolution_service import UserResolutionService
from app.application.services.user_run_service import UserRunService
from app.domain.authorizations import AuthorizationPage, AuthorizationQuery
from app.domain.description_review import Approval, Comparison, Proposal, Receipt
from app.domain.display import (
    DisplayDecision,
    DisplayPreference,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
    PreferenceDecision,
)
from app.domain.edition_views import References, Verification
from app.domain.knowledge_identity import SourcePage
from app.domain.library_reader import ReadingPage, ReadWindow
from app.domain.library_search import ListedEntry, ShelfQuery
from app.domain.personal_table import TablePage, TableWindow
from app.domain.platform_consent import PlatformAction, PlatformPreview, PlatformReceipt
from app.domain.reading_orders import ProcessingChoice, ProcessingItem
from app.domain.security import Principal
from app.domain.user_data import KINDS, MAX_ITEM_BYTES
from app.infrastructure.repositories import description_review
from app.infrastructure.repositories.correction_access import Correction, visible
from app.infrastructure.repositories.reading_indexes import progress
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints import (
    contributions,
    library_uploads,
    object_web,
    organization,
    recycle,
    sharing,
)
from app.interfaces.endpoints.user_data_errors import call as _call
from app.interfaces.endpoints.user_library_routes import (
    _entry,
    _subscription,
    _use,
    get_user_library_service,
)
from app.interfaces.endpoints.user_resolution_routes import get_user_resolution_service
from app.interfaces.endpoints.user_run_routes import edition, get_user_run_service
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.schemas.user_library import (
    ExpertRead,
    LicenseIn,
    SubscriptionRead,
    UseIn,
    UseRead,
    VersionRead,
    VocabularyRead,
)
from app.interfaces.schemas.web_library import (
    ConfirmedConversion,
    ConversionStatus,
    ImpactRead,
    PersonalReceiptQuery,
    ReadPage,
    ReceiptQuery,
    UsageRead,
    WebEntryRead,
    WebHistoryEntry,
    WebReadingEdition,
    WebShelfPage,
)
from core.config import get_settings

router = APIRouter(prefix="/web/v1/library", tags=["Web 资料库"])
router.include_router(library_uploads.router)
router.include_router(organization.router)
router.include_router(object_web.router)
router.include_router(recycle.router)
router.include_router(sharing.router)
router.include_router(contributions.router)

# 本人在 knowbase 网页上自己做的：读数留痕里代办的应用写它
ACTING_APP = "knowbase"

WebUser = Annotated[Principal, Depends(get_web_current_user)]
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]
Runs = Annotated[UserRunService, Depends(get_user_run_service)]
Resolver = Annotated[UserResolutionService, Depends(get_user_resolution_service)]


@router.get("/verifications/{key}.{revision}.{position}")
async def verification(
    key: UUID,
    revision: Annotated[int, Path(ge=1, le=999999999)],
    position: Annotated[int, Path(ge=0, lt=200)],
    user: WebUser,
    resolver: Resolver,
    response: Response,
) -> Verification:
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(
        lambda: resolver.review.detail(
            user.subject, str(key), revision, position, resolver.now()
        )
    )


@router.get("/materials/{material_id}/versions/{version_no}/verifications")
async def edition_history(
    material_id: UUID,
    version_no: Annotated[int, Path(ge=1, le=999999999)],
    user: WebUser,
    service: Library,
    resolver: Resolver,
    response: Response,
    request: Request,
    holding_id: UUID | None = None,
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
) -> References:
    response.headers["Cache-Control"] = "private, no-store"
    material = str(material_id)
    holding = _holding(request, holding_id)
    await _call(
        lambda: service.get(
            user.subject, material, version_no=version_no, holding_id=holding
        )
    )
    return await _call(
        lambda: resolver.review.history(
            user.subject, material, version_no, page, resolver.now()
        )
    )


@router.get("/corrections/{event}")
async def correction(
    event: UUID,
    user: WebUser,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Correction:
    response.headers["Cache-Control"] = "private, no-store"
    result = await visible(db, user.subject, event, public_gate(get_settings()))
    if not result:
        raise NotFoundError()
    return result


async def _web_entry(
    service: UserLibraryService,
    subject: str,
    material_id: str,
    version_no: int | None = None,
    holding_id: str | None = None,
) -> WebEntryRead:
    entry = await _call(
        lambda: service.get(
            subject, material_id, version_no=version_no, holding_id=holding_id
        )
    )
    return _entry_read(entry, subject)


def _entry_read(entry: ListedEntry, subject: str) -> WebEntryRead:
    return WebEntryRead(
        **_entry(entry, subject).model_dump(),
        description_revision=entry.material.description_revision
        if (
            subject == entry.material.owner
            and entry.holding.version_no is None
            and entry.material.current_version == entry.version.version_no
        )
        else None,
        holding_id=UUID(entry.holding.id),
        visible_version_count=entry.visible_version_count,
        ready_readings=entry.ready_readings,
        shown=list(entry.shown),
    )


@router.get("/vocabulary", response_model=VocabularyRead)
async def vocabulary(_: WebUser, service: Library) -> VocabularyRead:
    return VocabularyRead.model_validate(await _call(service.vocabulary))


@router.get("/usage", response_model=UsageRead)
async def usage(user: WebUser, service: Library):
    used, quota = await _call(lambda: service.usage(user.subject))
    return UsageRead(
        bytes_used=used,
        quota_bytes=quota,
        max_item_bytes=MAX_ITEM_BYTES,
        accepted=sorted(KINDS),
    )


@router.get("/materials", response_model=WebShelfPage)
async def shelf(user: WebUser, service: Library, query: Annotated[ShelfQuery, Query()]):
    window, entries = await _call(lambda: service.search(user.subject, query))
    return WebShelfPage(
        **window.model_dump(), items=[_entry_read(e, user.subject) for e in entries]
    )


def _holding(request: Request, holding_id: UUID | None = None) -> str | None:
    if len(request.query_params.getlist("holding_id")) > 1:
        raise AppException(
            code="holding_invalid", status_code=422, msg="Expected one holding"
        )
    return str(holding_id) if holding_id else None


PinnedHolding = Annotated[str | None, Depends(_holding)]


@router.get("/materials/{material_id}", response_model=WebEntryRead)
async def get_material(
    material_id: str,
    user: WebUser,
    service: Library,
    request: Request,
    holding_id: PinnedHolding,
    version_no: str | None = Query(default=None, pattern=r"^[1-9][0-9]{0,8}$"),
):
    if holding_id is not None and version_no is None:
        raise AppException(
            code="holding_invalid",
            status_code=422,
            msg="Expected one holding and version",
        )
    if len(request.query_params.getlist("version_no")) > 1:
        raise AppException(
            code="version_invalid", status_code=422, msg="Expected one version"
        )
    return await _web_entry(
        service,
        user.subject,
        material_id,
        int(version_no) if version_no else None,
        holding_id,
    )


@router.get("/materials/{material_id}/impact", response_model=ImpactRead)
async def impact(material_id: str, user: WebUser, runs: Runs):
    return ImpactRead(**await _call(lambda: runs.impact(user.subject, material_id)))  # type: ignore[arg-type]


@router.post("/materials/{material_id}/description/preview")
async def description_preview(
    material_id: UUID,
    payload: Proposal,
    user: WebUser,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Comparison:
    return await _call(
        lambda: description_review.preview(db, user.subject, material_id, payload)
    )


@router.post("/materials/{material_id}/description/changes")
async def change_description(
    material_id: UUID,
    payload: Approval,
    user: WebUser,
    service: Library,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Receipt:
    return await _call(
        lambda: description_review.approve(
            db, user.subject, material_id, payload, service.now()
        )
    )


@router.get("/materials/{material_id}/description/changes/{operation}")
async def description_receipt(
    material_id: UUID,
    operation: UUID,
    user: WebUser,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Receipt:
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(
        lambda: description_review.receipt(db, user.subject, material_id, operation)
    )


@router.put("/materials/{material_id}/license", response_model=WebEntryRead)
async def set_license(
    material_id: str, payload: LicenseIn, user: WebUser, service: Library
):
    await _call(
        lambda: service.set_license(
            user.subject, material_id, payload.license, attest=payload.attest
        )
    )
    return await _web_entry(service, user.subject, material_id)


@router.get("/materials/{material_id}/history")
async def history(
    material_id: str, user: WebUser, service: Library
) -> list[WebHistoryEntry]:
    return [
        WebHistoryEntry.model_validate(h)
        for h in await _call(lambda: service.history(user.subject, material_id))
    ]


def _read_version(
    request: Request,
    window: ReceiptQuery | PersonalReceiptQuery,
    material_id: UUID | None,
) -> int | None:
    # Material detail starts at the selected edition. Only the personal register
    # can be opened with no material or version selected.
    value = window.version_no
    params = request.query_params
    if (material_id and not value) or len(params) != len(params.multi_items()):
        raise AppException(
            code="read_scope_invalid", status_code=422, msg="Choose one receipt scope"
        )
    return int(value) if value and value != "all" else None


@router.get("/materials/{material_id}/reads", response_model=ReadPage)
async def reads(
    material_id: UUID,
    user: WebUser,
    runs: Runs,
    request: Request,
    query: Annotated[ReceiptQuery, Query()],
) -> dict[str, object]:
    """Material detail, for the owner only."""
    return await _call(
        lambda: runs.reads(
            user.subject,
            str(material_id),
            as_owner=True,
            version_no=_read_version(request, query, material_id),
            before=str(query.before) if query.before else None,
            limit=query.limit,
        )
    )


@router.get("/my-reads", response_model=ReadPage)
async def my_reads(
    user: WebUser,
    runs: Runs,
    request: Request,
    query: Annotated[PersonalReceiptQuery, Query()],
) -> dict[str, object]:
    """My history in the library and in the detail of an acquired material."""
    return await _call(
        lambda: runs.reads(
            user.subject,
            str(query.material_id) if query.material_id else None,
            as_owner=False,
            version_no=_read_version(request, query, query.material_id),
            before=str(query.before) if query.before else None,
            limit=query.limit,
        )
    )


# —— 内容版本与读法 ——


@router.get("/materials/{material_id}/versions/{version_no}/sources")
async def sources(
    material_id: UUID,
    version_no: int,
    user: WebUser,
    service: Library,
    holding_id: UUID | None = None,
    page: int = Query(0, ge=0, le=1000000),
) -> SourcePage:
    return await _call(
        lambda: service.sources(
            user.subject,
            str(material_id),
            version_no,
            str(holding_id) if holding_id else None,
            page,
        )
    )


@router.get("/materials/{material_id}/versions", response_model=list[VersionRead])
async def versions(material_id: str, user: WebUser, service: Library):
    return [
        VersionRead(
            version_no=v.version_no,
            sha256=v.sha256,
            size_bytes=v.size_bytes,
            media_type=v.media_type,
            created_at=v.created_at,
        )
        for v in await _call(lambda: service.versions(user.subject, material_id))
    ]


@router.post(
    "/materials/{material_id}/versions/{version_no}/reader", response_model=ReadingPage
)
async def read_window(
    material_id: str,
    version_no: int,
    query: ReadWindow,
    runs: Runs,
    holding_id: PinnedHolding,
    user: WebUser,
    service: Library,
    response: Response,
):
    # Private search terms stay out of URLs and access logs.
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(
        lambda: service.read_window(
            user.subject,
            material_id,
            version_no,
            query,
            runs.prepared_content,
            holding_id,
        )
    )


@router.get(
    "/materials/{material_id}/versions/{version_no}/reader/{search_id}",
    response_model=ReadingPage,
)
async def search_receipt(
    material_id: str,
    version_no: int,
    search_id: UUID,
    runs: Runs,
    holding_id: PinnedHolding,
    user: WebUser,
    service: Library,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(
        lambda: service.read_window(
            user.subject,
            material_id,
            version_no,
            search_id,
            runs.prepared_content,
            holding_id,
        )
    )


@router.post(
    "/materials/{material_id}/versions/{version_no}/facts", response_model=TablePage
)
async def table_window(
    material_id: str,
    version_no: int,
    query: TableWindow,
    holding_id: PinnedHolding,
    user: WebUser,
    service: Library,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    if not holding_id:
        raise AppException(
            code="holding_invalid", status_code=422, msg="Expected one holding"
        )
    return await _call(
        lambda: service.personal_table(
            user.subject, material_id, version_no, query, holding_id
        )
    )


@router.get("/materials/{material_id}/versions/{version_no}/content")
async def download(
    holding_id: PinnedHolding,
    material_id: str,
    version_no: int,
    user: WebUser,
    service: Library,
):
    version, content = await _call(
        lambda: service.download(
            user.subject, ACTING_APP, material_id, version_no, holding_id=holding_id
        )
    )
    return Response(
        content=content,
        media_type=version.media_type,
        headers={
            "X-Content-SHA256": version.sha256,
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment",
        },
    )


@router.get(
    "/materials/{material_id}/versions/{version_no}/renditions",
    response_model=list[WebReadingEdition],
)
async def renditions(
    material_id: str,
    version_no: int,
    user: WebUser,
    runs: Runs,
    holding_id: PinnedHolding,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[WebReadingEdition]:
    found = await _call(
        lambda: runs.renditions(user.subject, material_id, version_no, holding_id)
    )
    return [
        WebReadingEdition(
            **edition(r).model_dump(),
            indexes=await progress(db, UUID(r.version_id), UUID(r.id))
            if r.current and r.kind == "text"
            else {},
        )
        for r in found
    ]


_PROCESSING = "/materials/{material_id}/versions/{version_no}/processing"


@router.get(_PROCESSING)
async def processing_items(
    material_id: str,
    version_no: int,
    user: WebUser,
    service: Library,
    operation: UUID | None = None,
) -> list[ProcessingItem]:
    """本人从资料版本预览缺项或按原号查回一次决定。"""
    return await _call(
        lambda: service.processing_items(
            user.subject, material_id, version_no, operation
        )
    )


@router.post(_PROCESSING, status_code=status.HTTP_201_CREATED)
async def consent_processing(
    material_id: str,
    version_no: int,
    payload: ProcessingChoice,
    user: WebUser,
    service: Library,
) -> ProcessingItem:
    return await _call(
        lambda: service.consent_processing(
            user.subject, material_id, version_no, payload
        )
    )


@router.delete(_PROCESSING + "/{operation}")
async def withdraw_processing(
    material_id: str, version_no: int, operation: UUID, user: WebUser, service: Library
) -> ProcessingItem:
    return await _call(
        lambda: service.withdraw_processing(
            user.subject, material_id, version_no, operation
        )
    )


# —— 展示按钮、产出转为数据 ——


@router.post("/display/preview", response_model=DisplayPreview)
async def display_preview(payload: DisplayRequest, user: WebUser, service: Library):
    return await _call(lambda: service.display_preview(user.subject, payload))


@router.post("/display/decisions", response_model=DisplayReceipt)
async def decide_display(payload: DisplayDecision, user: WebUser, service: Library):
    return await _call(lambda: service.decide_display(user.subject, payload))


@router.post(
    "/display/decisions/{operation_id}/continue", response_model=DisplayReceipt
)
async def continue_display(operation_id: UUID, user: WebUser, service: Library):
    """本人从原回执继续，只办理尚未提交的行，仍须通过原先的核对。"""
    return await _call(lambda: service.decide_display(user.subject, operation_id))


@router.get("/display/decisions/{operation_id}", response_model=DisplayReceipt)
async def display_receipt(operation_id: UUID, user: WebUser, service: Library):
    return await _call(lambda: service.display_receipt(user.subject, operation_id))


@router.get("/materials/{material_id}/uses", response_model=list[UseRead])
async def list_uses(material_id: str, user: WebUser, service: Library):
    return [
        _use(u) for u in await _call(lambda: service.uses(user.subject, material_id))
    ]


@router.post(
    "/materials/{material_id}/uses",
    response_model=UseRead,
    status_code=status.HTTP_201_CREATED,
)
async def show(material_id: str, payload: UseIn, user: WebUser, service: Library):
    """本人点展示按钮：本人在 knowbase 页面上的这一下就是同意依据。"""
    return _use(
        await _call(lambda: service.show(user.subject, material_id, payload.use))
    )


@router.delete("/materials/{material_id}/uses", status_code=status.HTTP_204_NO_CONTENT)
async def hide(
    material_id: str,
    user: WebUser,
    service: Library,
    use: str = Query(min_length=3, max_length=80),
):
    await _call(lambda: service.hide(user.subject, material_id, use))


@router.get("/materials/{material_id}/conversion")
async def conversion_status(
    material_id: str, user: WebUser, runs: Runs, operation: UUID | None = None
) -> ConversionStatus:
    """原号及原产出版号复核，列出仍可打开的各份旧转换，不抹除历史重复。"""
    source, cap, _ = await _call(
        lambda: runs.filings.history(user.subject, material_id)
    )
    origin = f"history:{source.id}:{source.current_version}"
    prior = await _call(
        lambda: runs.runs.filing(user.subject, operation=operation, origin=origin)
    )
    if prior and prior.origin != origin:
        raise AppException(
            code="filing_conflict", status_code=409, msg="Not this source"
        )
    matches = await runs.runs.conversions(
        user.subject, source.id, source.current_version
    )
    return ConversionStatus(
        source=source.id,
        version=source.current_version,
        maximum=cap,
        saved=bool(prior or matches),
        available=[x for x in matches if x],
    )


@router.post(
    "/materials/{material_id}/convert",
    response_model=WebEntryRead,
    status_code=status.HTTP_201_CREATED,
)
async def convert(
    material_id: str,
    payload: ConfirmedConversion,
    user: WebUser,
    runs: Runs,
    service: Library,
):
    """把一份产出转为数据：新建一份资料，带出处，许可不升档（0044 第 2.5 节）。"""
    material, version = await _call(
        lambda: runs.filings.convert(
            user.subject,
            material_id,
            operation=payload.operation,
            name=payload.name,
            license_=payload.license,
            attest=payload.attest,
        )
    )
    return await _web_entry(service, user.subject, material.id, version.version_no)


# —— 设置、名下专家 ——


@router.get("/display-preference")
async def display_preference(
    user: WebUser,
    service: Library,
    response: Response,
    operation_id: UUID | None = None,
) -> DisplayPreference:
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(lambda: service.display_preference(user.subject, operation_id))


@router.put("/display-preference")
async def change_preference(
    payload: PreferenceDecision, user: WebUser, service: Library, response: Response
) -> DisplayPreference:
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(lambda: service.change_preference(user.subject, payload))


@router.get("/experts", response_model=list[ExpertRead])
async def my_experts(user: WebUser, service: Library):
    return [
        ExpertRead(expert_id=e.expert_id, name=e.name, latest_version=e.latest_version)
        for e in await _call(lambda: service.experts(user.subject))
    ]


# —— 给平台的授权、订阅范围同意（0044 第 2.6 节） ——


@router.get("/authorizations", response_model=AuthorizationPage)
async def authorizations(
    user: WebUser, runs: Runs, query: Annotated[AuthorizationQuery, Query()]
):
    """KnowBase 本人授权页分查授出与取得，可从资料详情预选版本。"""
    return await _call(lambda: runs.authorizations(user.subject, query))


@router.get(
    "/platform-consents/{app}/{kind}/{ref}/preview", response_model=PlatformPreview
)
async def preview_platform(app: str, kind: str, ref: str, user: WebUser, runs: Runs):
    return await _call(lambda: runs.preview_platform(user.subject, app, kind, ref))


@router.post(
    "/platform-consents/{app}/{kind}/{ref}/withdraw", response_model=PlatformReceipt
)
async def withdraw_platform(
    app: str, kind: str, ref: str, payload: PlatformAction, user: WebUser, runs: Runs
):
    return await _call(
        lambda: runs.withdraw_platform(user.subject, app, kind, ref, payload)
    )


@router.get("/platform-withdrawals", response_model=list[PlatformReceipt])
async def platform_withdrawals(
    user: WebUser, runs: Runs, operation_id: UUID | None = None
):
    """默认列本人待同步决定。断线时按原操作号查回，包括已同步的决定。"""
    return await _call(lambda: runs.platform_receipts(user.subject, operation_id))


@router.get("/subscriptions", response_model=list[SubscriptionRead])
async def subscriptions(user: WebUser, service: Library):
    return [
        _subscription(u)
        for u in await _call(lambda: service.subscriptions(user.subject))
    ]
