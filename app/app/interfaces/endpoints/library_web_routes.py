"""knowbase web端自家的资料库接口 `/api/web/v1/library`（SDD 0044）。

knowbase web端是用户管自己数据的唯一入口（数据拓扑第三节）。身份是本人在 knowbase
网页登录的会话（Cookie，改动要带 CSRF，和模板的 `/api/web/v1` 一样）；会话里的 `sub`
就是别的应用换来的本人令牌里的那个 `sub`。业务一律走 `user-data/v2` 用的同一套服务
（`UserLibraryService`、`UserRunService`），这里只换身份的认法，不另写一份逻辑。

读数留痕里代办的应用记 `knowbase`（本人在 knowbase 网页上自己下载）。
"""

from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.application.errors.exceptions import AppException
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.authorizations import AuthorizationPage, AuthorizationQuery
from app.domain.display import (
    DisplayDecision,
    DisplayPreference,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
    PreferenceDecision,
)
from app.domain.library_reader import ReadingPage, ReadWindow
from app.domain.library_search import ListedEntry, ShelfQuery
from app.domain.personal_table import TablePage, TableWindow
from app.domain.platform_consent import PlatformAction, PlatformPreview, PlatformReceipt
from app.domain.recognition import Recognition
from app.domain.security import Principal
from app.domain.user_data import KINDS, MAX_ITEM_BYTES
from app.domain.user_library import Description
from app.domain.vocabulary import (
    MAX_ANALYSTS,
    MAX_OPEN_TEXT,
    RESEARCH_CLASS,
    class_of,
)
from app.interfaces.endpoints.user_data_errors import call as _call
from app.interfaces.endpoints.user_library_routes import (
    _body,
    _description,
    _entry,
    _subscription,
    _use,
    get_user_library_service,
)
from app.interfaces.endpoints.user_run_routes import _rendition, get_user_run_service
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.schemas.user_library import (
    DescriptionIn,
    ExpertRead,
    HistoryEntryRead,
    LicenseIn,
    SubscriptionRead,
    UseIn,
    UseRead,
    VersionRead,
    VocabularyRead,
)
from app.interfaces.schemas.user_runs import RenditionRead
from app.interfaces.schemas.web_library import (
    AddVersionQuery,
    ConfirmedConversion,
    ConversionStatus,
    ImpactRead,
    ReadPage,
    RecognitionRead,
    RecognizedDescription,
    UploadQuery,
    UsageRead,
    WebEntryRead,
    WebShelfPage,
)

router = APIRouter(prefix="/web/v1/library", tags=["Web 资料库"])

# 本人在 knowbase 网页上自己做的：读数留痕里代办的应用写它
ACTING_APP = "knowbase"

WebUser = Annotated[Principal, Depends(get_web_current_user)]
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]
Runs = Annotated[UserRunService, Depends(get_user_run_service)]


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
        holding_id=UUID(entry.holding.id),
        visible_version_count=entry.visible_version_count,
        ready_readings=entry.ready_readings,
        shown=list(entry.shown),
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


def _attributes(raw: str | None) -> dict[str, object]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AppException(
            code="attributes_invalid", status_code=422, msg="attributes is not JSON"
        ) from exc
    if not isinstance(parsed, dict):
        raise AppException(
            code="attributes_invalid", status_code=422, msg="attributes is an object"
        )
    return parsed


# —— 词表、用量、识别 ——


@router.get("/vocabulary", response_model=VocabularyRead)
async def vocabulary(_: WebUser, service: Library) -> VocabularyRead:
    definition = VocabularyRead.model_validate(await _call(service.vocabulary))
    definition.research.update(
        applies_to=RESEARCH_CLASS, max_analysts=MAX_ANALYSTS, max_text=MAX_OPEN_TEXT
    )
    return definition


@router.get("/usage", response_model=UsageRead)
async def usage(user: WebUser, service: Library):
    used, quota = await _call(lambda: service.usage(user.subject))
    return UsageRead(
        bytes_used=used,
        quota_bytes=quota,
        max_item_bytes=MAX_ITEM_BYTES,
        accepted=sorted(KINDS),
    )


@router.post("/recognitions", response_model=RecognitionRead)
async def recognize(
    request: Request,
    user: WebUser,
    service: Library,
    name: str = Query(min_length=1, max_length=200),
):
    """选文件后先识别描述：请求体是文件本身，只读不存（0044 第 2.3 节）。"""
    content = await _body(request)
    # 读 PDF 首页是算力活，放到线程里，不卡住别的请求
    found = await _call(lambda: service.recognize(name, content))
    return _recognition(found)


# —— 总栏、上传、详情 ——


@router.get("/materials", response_model=WebShelfPage)
async def shelf(user: WebUser, service: Library, query: Annotated[ShelfQuery, Query()]):
    window, entries = await _call(lambda: service.search(user.subject, query))
    return WebShelfPage(
        **window.model_dump(), items=[_entry_read(e, user.subject) for e in entries]
    )


@router.post(
    "/materials", response_model=WebEntryRead, status_code=status.HTTP_201_CREATED
)
async def upload(
    request: Request,
    user: WebUser,
    service: Library,
    query: Annotated[UploadQuery, Query()],
):
    """上传：请求体是文件本身，描述在查询参数里（研报的几维 `attributes` 是一段 JSON）。

    勾了 `confirm` 才算本人确认过；许可档选高档要勾 `attest`；`process` 是本人采用加工。
    """
    content = await _body(request)
    description = Description(
        subject=query.subject,
        doc_type=query.doc_type,
        period_start=query.period_start,
        period_end=query.period_end,
        disclosed_on=query.disclosed_on,
        edition=query.edition,
        topics=tuple(query.topics),
        industry=query.industry,
        classification_revision=query.classification_revision,
        service_industries=tuple(query.service_industries),
        specialties=tuple(query.specialties),
        language=query.language,
        attributes=_attributes(query.attributes),
    )
    material, version = await _call(
        lambda: service.upload(
            user.subject,
            query.name,
            content,
            description=description,
            confirm=query.confirm,
            license_=query.license,
            attest=query.attest,
            process=query.process,
        )
    )
    return await _web_entry(service, user.subject, material.id, version.version_no)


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


@router.delete("/materials/{material_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove(material_id: str, user: WebUser, service: Library):
    await _call(lambda: service.remove(user.subject, material_id))


@router.get("/materials/{material_id}/impact", response_model=ImpactRead)
async def impact(material_id: str, user: WebUser, runs: Runs):
    return ImpactRead(**await _call(lambda: runs.impact(user.subject, material_id)))  # type: ignore[arg-type]


@router.put("/materials/{material_id}/description", response_model=WebEntryRead)
async def describe(
    material_id: str, payload: DescriptionIn, user: WebUser, service: Library
):
    await _call(
        lambda: service.describe(
            user.subject, material_id, _description(payload), confirm=payload.confirm
        )
    )
    return await _web_entry(service, user.subject, material_id)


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


@router.get("/materials/{material_id}/history", response_model=list[HistoryEntryRead])
async def history(material_id: str, user: WebUser, service: Library):
    return [
        HistoryEntryRead(**h)  # type: ignore[arg-type]
        for h in await _call(lambda: service.history(user.subject, material_id))
    ]


@router.get("/materials/{material_id}/reads", response_model=ReadPage)
async def reads(
    material_id: UUID,
    user: WebUser,
    runs: Runs,
    before: UUID | None = None,
    limit: int = Query(40, ge=1, le=100),
):
    """Material detail, for the owner only."""
    return await _call(
        lambda: runs.reads(
            user.subject,
            str(material_id),
            as_owner=True,
            before=str(before) if before else None,
            limit=limit,
        )
    )


@router.get("/my-reads", response_model=ReadPage)
async def my_reads(
    user: WebUser,
    runs: Runs,
    material_id: UUID | None = None,
    version_no: int | None = Query(None, ge=1),
    before: UUID | None = None,
    limit: int = Query(40, ge=1, le=100),
):
    """My history in the library and in the detail of an acquired material."""
    return await _call(
        lambda: runs.reads(
            user.subject,
            str(material_id) if material_id else None,
            as_owner=False,
            version_no=version_no,
            before=str(before) if before else None,
            limit=limit,
        )
    )


# —— 内容版本与读法 ——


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
    "/materials/{material_id}/versions",
    response_model=WebEntryRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_version(
    material_id: str,
    request: Request,
    user: WebUser,
    service: Library,
    query: Annotated[AddVersionQuery, Query()],
):
    content = await _body(request)
    _, version = await _call(
        lambda: service.add_version(
            user.subject,
            material_id,
            query.name,
            content,
            process=query.process,
        )
    )
    return await _web_entry(service, user.subject, material_id, version.version_no)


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
    response_model=list[RenditionRead],
)
async def renditions(
    material_id: str,
    version_no: int,
    user: WebUser,
    runs: Runs,
    holding_id: PinnedHolding,
):
    found = await _call(
        lambda: runs.renditions(user.subject, material_id, version_no, holding_id)
    )
    return [_rendition(r) for r in found]


@router.post(
    "/materials/{material_id}/versions/{version_no}/processing",
    response_model=UseRead,
    status_code=status.HTTP_201_CREATED,
)
async def consent_processing(
    material_id: str, version_no: int, user: WebUser, service: Library
):
    """对已传的一版补采用加工（上传时没勾的）。"""
    return _use(
        await _call(
            lambda: service.consent_processing(user.subject, material_id, version_no)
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
