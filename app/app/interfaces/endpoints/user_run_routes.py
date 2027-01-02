"""运行的内部接口 `user-data/v2`（SDD 0043 块 1c）：运行授权、凭授权读、加工、产出区。

身份：
- 本人：`Authorization: Bearer <换来的用户令牌>`，`sub` 是用户，`azp` 是代办的应用；
- 服务：按关系校验的服务令牌（`relation_auth`），调用方就是那个应用。

禁用、恢复与清除由管理端按处置事项独立核权。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import ValidationError

from app.application.errors.exceptions import AppException
from app.application.services.user_resolution_service import UserResolutionService
from app.application.services.user_run_service import UserRunService
from app.domain.edition_request import Reviewed
from app.domain.method_reads import (
    MethodParentRequest,
    MethodReadLookup,
    MethodReadReceipt,
)
from app.domain.personal_filing import Delivery, Filing
from app.domain.processing_order import (
    HandoffItem,
    HandoffResult,
    ProcessingOrder,
    ProcessingProgress,
    SourceReturn,
)
from app.domain.run_consent import ReadWithdrawal, RunTarget, RunUse
from app.domain.user_data import Owner
from app.domain.user_library import Rendition
from app.domain.user_resolution import Resolution
from app.domain.user_runs import (
    GrantRequestItem,
    InputPin,
    InputSet,
    RunGrant,
    output_basis,
)
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_runs import SqlUserRunRepository
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_directory_service,
    require_grant_test_service,
    require_output_service,
    require_read_service,
    require_supply_service,
)
from app.infrastructure.security.user_token import require_user_owner
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.storage.user_objects import S3UserObjects
from app.interfaces.endpoints import supply_checks
from app.interfaces.endpoints.user_data_errors import call as _call
from app.interfaces.endpoints.user_library_routes import (
    _body,
)
from app.interfaces.endpoints.user_resolution_routes import (
    get_user_resolution_service,
)
from app.interfaces.http.internal.host_guard import internal_host_only
from app.interfaces.schemas.user_library import FreezeIn, FrozenVoidRead
from app.interfaces.schemas.user_runs import (
    ConfirmedRunGrantIn,
    GrantedFormatRead,
    GrantItemIn,
    GrantItemRead,
    OutputLookupRead,
    OutputWritten,
    PinRead,
    PlatformEndIn,
    PlatformProcessRead,
    ReadingEdition,
    RenditionRead,
    RunGrantIn,
    RunGrantRead,
    RunGrantView,
    ServiceRunGrantIn,
    SessionRead,
)
from core.config import Settings, get_settings

router = APIRouter(
    prefix="/internal/v2/user-data",
    tags=["内部-资料库-运行"],
    dependencies=[Depends(internal_host_only)],
)

router.include_router(supply_checks.router)

# 凭授权读的执行方：两个干活的应用，加 knowfeed（加工）
READERS = ("knowbench", "knowlab", "knowfeed")


def get_user_run_service(
    settings: Settings = Depends(get_settings),
) -> UserRunService:
    return UserRunService(
        SqlUserLibraryRepository(lambda: get_postgres().session_factory),
        SqlUserRunRepository(lambda: get_postgres().session_factory),
        S3UserObjects(settings),
        prefix=settings.user_data_prefix,
        gate=public_gate(settings),
    )


async def require_executor(
    caller: ServiceCaller = Depends(require_read_service),
) -> tuple[str, str]:
    """凭授权读的一方：（服务身份 sub，以哪个应用的名义）。"""
    if caller.caller not in READERS:
        raise AppException(
            code="service_scope_denied",
            status_code=403,
            msg="this caller does not read by grant",
        )
    return caller.principal.subject, caller.caller


def _items(items: list[GrantItemIn]) -> list[GrantRequestItem]:
    return [
        GrantRequestItem(
            pin=InputPin(
                material_id=i.material_id,
                version_no=i.version_no,
                sha256=i.sha256,
                rendition_kind=i.rendition_kind,
                rendition_no=i.rendition_no,
                rendition_sha256=i.rendition_sha256,
            ),
            basis=i.basis,
            basis_ref=i.basis_ref,
        )
        for i in items
    ]


def _grant(grant: RunGrant) -> RunGrantRead:
    return RunGrantRead(
        grant_id=grant.id,
        reviewed=grant.reviewed,
        process=grant.process,
        executor_app=grant.executor_app,
        beneficiary=grant.beneficiary,
        ref=grant.ref,
        revision=grant.revision,
        reader_role=grant.reader_role,
        scope=grant.scope,
        input_set_id=grant.input_set_id,
        items=[
            GrantItemRead(
                material_id=i.material_id,
                version_no=i.version_no,
                basis=i.basis,
                basis_ref=i.basis_ref,
                content_owner=i.content_owner,
            )
            for i in grant.items
        ],
        issued_at=grant.issued_at,
        expires_at=grant.expires_at,
        revoked_at=grant.revoked_at,
    )


def _view(grant: RunGrant, input_set: InputSet) -> RunGrantView:
    return RunGrantView(
        **_grant(grant).model_dump(),
        pins=[PinRead(**p.as_dict()) for p in input_set.pins],  # type: ignore[arg-type]
    )


def _rendition(r: Rendition) -> RenditionRead:
    return RenditionRead(
        kind=r.kind,
        rendition_no=r.rendition_no,
        processor=r.processor,
        processor_version=r.processor_version,
        status=r.status,
        sha256=r.sha256,
        detail=r.detail,
        created_at=r.created_at,
        ready_at=r.ready_at,
    )


def edition(r: Rendition) -> ReadingEdition:
    return ReadingEdition(**_rendition(r).model_dump(), current=r.current)


def _knowlab(caller: ServiceCaller) -> str:
    if caller.caller != "knowlab":
        raise AppException(
            code="service_scope_denied",
            status_code=403,
            msg="only knowlab signs run grants as a service",
        )
    return caller.caller


# —— 本人 ——


async def _review(
    resolver: UserResolutionService, subject: str, app: str, reviewed: Reviewed | None
) -> Resolution | None:
    if not reviewed:
        return None
    return await _call(
        lambda: resolver.get_for_run(
            app, subject, str(reviewed.resolution_id), reviewed.revision
        )
    )


@router.post(
    "/run-grants", response_model=RunGrantRead, status_code=status.HTTP_201_CREATED
)
async def grant_by_user(
    payload: RunGrantIn,
    owner: Owner = Depends(require_user_owner),
    resolver: UserResolutionService = Depends(get_user_resolution_service),
    service: UserRunService = Depends(get_user_run_service),
) -> RunGrantRead:
    """本人签委托、会话（knowbench）、孵化（knowlab）；开跑时签，与钉住同时完成。"""
    reviewed = await _review(resolver, owner.subject, owner.app, payload.reviewed)
    grant = await _call(
        lambda: service.grant_by_user(
            owner.subject,
            owner.app,
            payload.process,
            payload.ref,
            _items(payload.items),
            payload.ttl_seconds,
            resolution=reviewed,
        )
    )
    return _grant(grant)


@router.post(
    "/sessions", response_model=SessionRead, status_code=status.HTTP_201_CREATED
)
async def register_session(
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
):
    """本人开一段会话（24 小时）；模型首读一份时由 knowbase 当场签小授权。"""
    session = await _call(lambda: service.register_session(owner.subject, owner.app))
    return SessionRead(session_id=session.id, expires_at=session.expires_at)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def end_session(
    session_id: str,
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
):
    """会话结束：小授权一并撤。"""
    await _call(lambda: service.end_session(owner.subject, owner.app, session_id))


_RUN_ITEM = "/run-grants/{grant_id}/materials/{material_id}/versions/{version_no}/use"


async def _no_selection_query(request: Request) -> None:
    if request.query_params:
        raise AppException("material_target_invalid", 422)


@router.get(_RUN_ITEM, dependencies=[Depends(_no_selection_query)])
async def run_use(
    target: RunTarget = Depends(),
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
) -> RunUse:
    """KnowBench checks the original signed input, including the last withdrawal."""
    return await _call(lambda: service.run_use(owner, target))


@router.post(_RUN_ITEM + "/withdraw", dependencies=[Depends(_no_selection_query)])
async def withdraw_run_item(
    decision: ReadWithdrawal,
    target: RunTarget = Depends(),
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
) -> RunUse:
    """The original run can return one version without ending unrelated inputs."""
    return await _call(lambda: service.run_use(owner, target, decision))


@router.get(
    "/materials/{material_id}/versions/{version_no}/renditions",
    response_model=list[ReadingEdition],
)
async def renditions(
    material_id: str,
    version_no: int,
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
):
    found = await _call(
        lambda: service.renditions(owner.subject, material_id, version_no)
    )
    return [edition(r) for r in found]


# —— knowlab：测试、平台过程 ——


@router.post(
    "/service/run-grants",
    response_model=RunGrantRead,
    status_code=status.HTTP_201_CREATED,
)
async def grant_by_service(
    payload: ServiceRunGrantIn,
    caller: ServiceCaller = Depends(require_grant_test_service),
    resolver: UserResolutionService = Depends(get_user_resolution_service),
    service: UserRunService = Depends(get_user_run_service),
) -> RunGrantRead:
    issuer = _knowlab(caller)
    reviewed = await _review(resolver, payload.beneficiary, issuer, payload.reviewed)
    grant = await _call(
        lambda: service.grant_by_service(
            issuer,
            payload.process,
            payload.beneficiary,
            payload.ref,
            _items(payload.items),
            reader_role=payload.reader_role,
            ttl_seconds=payload.ttl_seconds,
            platform=payload.platform_use,
            resolution=reviewed,
        )
    )
    return _grant(grant)


@router.delete("/service/run-grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_by_service(
    grant_id: str,
    caller: ServiceCaller = Depends(require_grant_test_service),
    service: UserRunService = Depends(get_user_run_service),
):
    issuer = _knowlab(caller)
    await _call(lambda: service.revoke_by_service(issuer, grant_id))


@router.post(
    "/service/platform-processes/{kind}/{ref}/end",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def end_platform(
    kind: str,
    ref: str,
    payload: PlatformEndIn,
    caller: ServiceCaller = Depends(require_grant_test_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """过程结束、不受理、取消：依据与授权立即撤。"""
    issuer = _knowlab(caller)
    await _call(
        lambda: service.end_platform(issuer, payload.subject, kind, ref, payload.reason)
    )


@router.get(
    "/service/platform-processes/{kind}/{ref}", response_model=PlatformProcessRead
)
async def platform_process(
    kind: str,
    ref: str,
    subject: str = Query(min_length=1, max_length=255),
    caller: ServiceCaller = Depends(require_grant_test_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """这次平台过程的依据还有几份有效（只读）：knowlab 后台核在审的交付，作者在总栏
    撤了审核授权就照作者撤回处理。"""
    issuer = _knowlab(caller)
    live = await _call(lambda: service.platform_process(issuer, subject, kind, ref))
    return PlatformProcessRead(kind=kind, ref=ref, live=live)


@router.post(
    "/experts/{expert_id}/versions/{version}/freeze/void",
    response_model=FrozenVoidRead,
)
async def void_frozen(
    expert_id: str,
    version: str,
    payload: FreezeIn,
    caller: ServiceCaller = Depends(require_directory_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """作废没交成的那次冻结（作者撤回、平台作废没交到 knowmart 的交付）；有别人凭它
    请过这一版的不许作废（409 frozen_in_use）。"""
    withdrawn = await _call(
        lambda: service.void_frozen(caller.caller, payload.author, expert_id, version)
    )
    return FrozenVoidRead(withdrawn=withdrawn)


# —— 执行的应用：凭授权读、交还 ——


@router.post(
    "/service/run-grants/by-confirmation",
    response_model=RunGrantRead,
    status_code=status.HTTP_201_CREATED,
)
async def grant_by_confirmation(
    payload: ConfirmedRunGrantIn,
    executor: tuple[str, str] = Depends(require_executor),
    resolutions: UserResolutionService = Depends(get_user_resolution_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """等数据的委托数据齐了，knowbench 凭本人那次确认续签（所有者 10-27 定）。"""
    resolution, confirmed_items = await _call(
        lambda: resolutions.confirmed_for_run(
            executor[1],
            payload.subject,
            payload.confirmation_id,
            payload.ref,
            payload.resolution_id,
            payload.revision,
        )
    )
    grant = await _call(
        lambda: service.grant_by_confirmation(
            executor[1],
            payload.subject,
            payload.confirmation_id,
            payload.ref,
            resolution,
            _items(payload.items),
            payload.ttl_seconds,
            confirmed_items,
        )
    )
    return _grant(grant)


@router.get("/method-read-consents/{call_id}", response_model=MethodReadLookup)
async def method_receipt(
    call_id: UUID,
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
):
    """KnowBench reads the owner's original path after reload or a lost reply."""
    receipt = await _call(
        lambda: service.method_receipt(owner.subject, owner.app, str(call_id))
    )
    return MethodReadLookup(receipt=receipt)


@router.post("/method-read-consents", response_model=MethodReadReceipt)
async def approve_method_read(
    request: MethodParentRequest,
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
):
    """The KnowBench material card submits a single pinned path."""
    return await _call(
        lambda: service.approve_method_read(owner.subject, owner.app, request)
    )


@router.post(
    "/run-grants/{grant_id}/method-read-consents/{call_id}/withdraw",
    response_model=MethodReadReceipt,
    dependencies=[Depends(_no_selection_query)],
)
async def revoke_method_read(
    grant_id: UUID,
    call_id: UUID,
    withdrawal: ReadWithdrawal,
    owner: Owner = Depends(require_user_owner),
    service: UserRunService = Depends(get_user_run_service),
) -> MethodReadReceipt:
    """Withdraw one previewed path from the KnowBench material card."""
    return await _call(
        lambda: service.revoke_method_read(
            owner.subject, owner.app, str(grant_id), str(call_id), withdrawal
        )
    )


@router.get("/run-grants/{grant_id}", response_model=RunGrantView)
async def grant_view(
    grant_id: str,
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    grant, input_set = await _call(lambda: service.grant_view(executor[1], grant_id))
    return _view(grant, input_set)


@router.get("/run-grants/{grant_id}/materials/{material_id}/content")
async def read_content(
    grant_id: str,
    material_id: str,
    version_no: int | None = Query(default=None, ge=1),
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    reader, app = executor
    got = await _call(
        lambda: service.read(app, reader, grant_id, material_id, version_no, "content")
    )
    return Response(
        content=got.content,
        media_type=got.media_type,
        headers={"X-Content-SHA256": got.version.sha256, "Cache-Control": "no-store"},
    )


@router.get("/run-grants/{grant_id}/materials/{material_id}/rendition")
async def read_rendition(
    grant_id: str,
    material_id: str,
    version_no: int | None = Query(default=None, ge=1),
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    """读钉住的那个读法版本。

    正文回文字，按页文字回 `[{page, text}]`（同写回的格式）。
    """
    reader, app = executor
    got = await _call(
        lambda: service.read(
            app, reader, grant_id, material_id, version_no, "rendition"
        )
    )
    return Response(
        content=got.content,
        media_type=got.media_type,
        headers={
            "X-Content-SHA256": hashlib.sha256(got.content).hexdigest(),
            "X-Rendition-SHA256": got.rendition.sha256 or "",
            "X-Rendition": f"{got.rendition.kind}/{got.rendition.rendition_no}",
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/run-grants/{grant_id}/materials/{material_id}/format",
    response_model=GrantedFormatRead,
)
async def read_format(
    grant_id: str,
    material_id: str,
    version_no: int | None = Query(default=None, ge=1),
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    reader, app = executor
    got = await _call(
        lambda: service.read(app, reader, grant_id, material_id, version_no, "format")
    )
    return GrantedFormatRead(
        material_id=got.item.material_id,
        version_no=got.version.version_no,
        media_type=got.version.media_type,
        size_bytes=got.version.size_bytes,
        sha256=got.version.sha256,
        sheets=list(got.format.sheets),
        header=got.format.header,
    )


@router.post("/run-grants/{grant_id}/release", status_code=status.HTTP_204_NO_CONTENT)
async def release(
    grant_id: str,
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    await _call(lambda: service.release(executor[1], grant_id))


@router.post("/runs/{ref}/release", status_code=status.HTTP_204_NO_CONTENT)
async def release_ref(
    ref: str,
    beneficiary: str | None = Query(default=None, max_length=255),
    executor: tuple[str, str] = Depends(require_executor),
    service: UserRunService = Depends(get_user_run_service),
):
    """会话、任务结束：这件事签过的全部交还。"""
    await _call(lambda: service.release_ref(executor[1], ref, beneficiary=beneficiary))


def require_workbench_filing(
    caller: ServiceCaller = Depends(require_output_service),
) -> None:
    if caller.caller != "knowbench":
        raise AppException(
            code="service_scope_denied",
            status_code=403,
            msg="Only KnowBench confirms workspace deliveries",
        )


@router.get(
    "/personal-filings/{operation}", dependencies=[Depends(require_workbench_filing)]
)
async def filing_receipt(
    operation: UUID,
    beneficiary: str = Query(min_length=1, max_length=255),
    service: UserRunService = Depends(get_user_run_service),
) -> Filing | None:
    """Resolve the original owner decision even after a local file disappeared."""
    return await _call(lambda: service.runs.filing(beneficiary, operation=operation))


@router.post(
    "/personal-filings/check", dependencies=[Depends(require_workbench_filing)]
)
async def filing_preview(
    file: Delivery, service: UserRunService = Depends(get_user_run_service)
) -> Filing | None:
    """Check the exact source and retention conditions before reading any bytes."""
    return await _call(lambda: service.filings.workspace(file.beneficiary, file))


@router.put(
    "/personal-filings/{operation}", dependencies=[Depends(require_workbench_filing)]
)
async def file_delivery(
    operation: UUID,
    request: Request,
    file: Annotated[Delivery, Query()],
    service: UserRunService = Depends(get_user_run_service),
) -> Filing:
    content = await _body(request)
    receipt = await _call(
        lambda: service.filings.workspace(
            file.beneficiary, file, operation=operation, content=content
        )
    )
    if not receipt:
        raise AppException(
            code="filing_unresolved", status_code=503, msg="Missing receipt"
        )
    return receipt


# —— 工坊送测存证及原产出只读回查 ——


@router.post(
    "/outputs", response_model=OutputWritten, status_code=status.HTTP_201_CREATED
)
async def record_evidence(
    request: Request,
    beneficiary: str = Query(min_length=1, max_length=255),
    task_ref: str = Query(min_length=1, max_length=255),
    run_ref: str = Query(min_length=1, max_length=255),
    name: str = Query(min_length=1, max_length=200),
    evidence: bool = False,
    expert_id: str | None = Query(default=None, max_length=64),
    expert_version: str | None = Query(default=None, max_length=32),
    input_set_id: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    grant_ref: str | None = Query(default=None, max_length=255),
    incomplete: bool = False,
    task_started_at: datetime | None = None,
    task_finished_at: datetime | None = None,
    caller: ServiceCaller = Depends(require_output_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """Reject retired writers before taking trial evidence."""
    if not service.accepts_evidence(caller.caller, evidence):
        raise AppException(
            code="service_scope_denied",
            status_code=403,
            msg="Only KnowLab trial evidence is accepted",
        )
    content = await _body(request)
    provenance = {
        "expert_id": expert_id,
        "expert_version": expert_version,
        "input_set_id": input_set_id,
        "grant_ref": grant_ref,
        "incomplete": incomplete,
        "task_started_at": task_started_at.isoformat() if task_started_at else None,
        "task_finished_at": task_finished_at.isoformat() if task_finished_at else None,
    }
    material, version = await _call(
        lambda: service.record_evidence(
            caller.caller,
            beneficiary,
            task_ref,
            run_ref,
            name,
            content,
            evidence=evidence,
            provenance={k: v for k, v in provenance.items() if v is not None},
        )
    )
    return OutputWritten(
        material_id=material.id,
        version_no=version.version_no,
        sha256=version.sha256,
        provenance_basis=output_basis(material.provenance or {}),
    )


@router.get("/outputs/lookup", response_model=OutputLookupRead)
async def lookup_output(
    beneficiary: str = Query(min_length=1, max_length=255),
    task_ref: str = Query(min_length=1, max_length=255),
    run_ref: str = Query(min_length=1, max_length=255),
    name: str = Query(min_length=1, max_length=200),
    caller: ServiceCaller = Depends(require_output_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """查询同一次运行写下的产出：返回真实 material_id, version_no, sha256。"""
    found = await _call(
        lambda: service.lookup_output(
            caller.caller, beneficiary, task_ref, run_ref, name
        )
    )
    return OutputLookupRead(**found)


@router.get("/outputs/available", response_model=OutputLookupRead)
async def available_output(
    beneficiary: str = Query(min_length=1, max_length=255),
    task_ref: str = Query(min_length=1, max_length=255),
    run_ref: str = Query(min_length=1, max_length=255),
    name: str = Query(min_length=1, max_length=200),
    caller: ServiceCaller = Depends(require_output_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """核对上期成稿仍可供该受益人使用。"""
    found = await _call(
        lambda: service.lookup_output(
            caller.caller, beneficiary, task_ref, run_ref, name, require_available=True
        )
    )
    return OutputLookupRead(**found)


# —— 加工：knowfeed ——


@router.get("/processing/pending", response_model=list[ProcessingOrder])
async def pending_processing(
    limit: int = Query(default=50, ge=1, le=200),
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
):
    return await _call(lambda: service.pending_processing(caller.caller, limit))


@router.get("/processing/returns")
async def source_returns(
    response: Response,
    after: int = Query(ge=0, le=9223372036854775807),
    limit: int = Query(default=50, ge=1, le=200),
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
) -> list[SourceReturn]:
    """KnowFeed 核对退回的本渠道交接，本人上传不进入供给队列。"""
    response.headers["Cache-Control"] = "no-store"
    return await _call(lambda: service.source_returns(caller.caller, after, limit))


@router.get("/processing/handoffs/{handoff}")
async def handoff_readings(
    handoff: UUID,
    response: Response,
    item: Annotated[str, Header(alias="X-SunMoon-Item", max_length=8192)],
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
) -> HandoffResult:
    """KnowFeed checks one beneficiary's readings, including after a correction."""
    response.headers["Cache-Control"] = "no-store"
    try:
        request = HandoffItem.model_validate_json(item)
    except ValidationError as error:
        raise AppException("handoff_item_invalid", 422) from error
    if request.handoff != handoff:
        raise AppException("handoff_item_invalid", 422)
    return await _call(lambda: service.handoff_readings(caller.caller, request))


@router.get("/processing/attempts/{operation}")
async def processing_progress(
    operation: UUID,
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
) -> ProcessingProgress:
    """KnowFeed 遇到领取或回执响应丢失时只查原尝试。"""
    return await _call(lambda: service.processing_progress(caller.caller, operation))


@router.post("/processing/withdrawals")
async def withdraw_delivery(
    payload: ProcessingOrder,
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
) -> ProcessingProgress:
    """KnowFeed 对已撤回需求停止原交接项，不扩大至同一版的其他读法。"""
    return await _call(lambda: service.withdraw_delivery(caller.caller, payload))


@router.post(
    "/processing/grants",
    response_model=RunGrantRead,
    status_code=status.HTTP_201_CREATED,
)
async def issue_processing(
    payload: ProcessingOrder,
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
):
    grant = await _call(lambda: service.issue_processing(caller.caller, payload))
    return _grant(grant)


@router.post(
    "/processing/grants/{grant_id}/renditions/{kind}",
    response_model=RenditionRead,
    status_code=status.HTTP_201_CREATED,
)
async def write_rendition(
    grant_id: str,
    kind: str,
    request: Request,
    processor_version: str = Query(min_length=1, max_length=40),
    failed_reason: str | None = Query(default=None, max_length=500),
    title: str | None = Query(default=None, max_length=500),
    published_on: date | None = None,
    caller: ServiceCaller = Depends(require_supply_service),
    service: UserRunService = Depends(get_user_run_service),
):
    """写回读法，存进 knowbase 的 PostgreSQL（SDD 0043 第五节）：正文的请求体是 UTF-8
    文字，可带标题、发布日期；按页文字的请求体是 `[{"page": 1, "text": "…"}]`。
    表格写成事实行（`/facts`）。没成的不带请求体，给 `failed_reason`。"""
    content = await _body(request)
    if failed_reason is not None and content:
        raise AppException(
            code="rendition_ambiguous",
            status_code=422,
            msg="a failed rendition has no content",
        )
    rendition = await _call(
        lambda: service.write_rendition(
            caller.caller,
            grant_id,
            kind,
            processor_version,
            None if failed_reason is not None else content,
            {"reason": failed_reason} if failed_reason is not None else None,
            title=title,
            published_on=published_on,
        )
    )
    return _rendition(rendition)
