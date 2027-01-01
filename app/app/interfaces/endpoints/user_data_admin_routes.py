"""资料查询与处置分岗核验。禁用、清除还须记录原因与删除事件。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import member_review as members
from app.application.dto.origin_review import (
    Assessment,
    Confirm,
    Proposal,
    Resolution,
    Review,
)
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain import meaning_import as mi
from app.domain import meaning_work as mw
from app.domain.chart_of_accounts import CHART_VERSION
from app.domain.classification_edit import Edit, Publish
from app.domain.fact_members import MemberRules
from app.domain.knowledge_identity import PublicationRules
from app.domain.security import Principal
from app.domain.standard_release import Impact, ReviewReceipt
from app.domain.standard_release import Publication as MappingPublication
from app.domain.standard_release import Release as MappingRelease
from app.domain.standard_release import Review as StandardReview
from app.domain.standard_trial import Edit as MappingEdit
from app.domain.standard_trial import Trial
from app.domain.user_data import QUOTA_BYTES
from app.domain.vocabulary import VOCAB_VERSION
from app.infrastructure.repositories import meaning_import as imports
from app.infrastructure.repositories import meaning_work as governance
from app.infrastructure.repositories import semantic_directory as sd
from app.infrastructure.repositories import standard_controls as sc
from app.infrastructure.repositories import standard_fields as sf
from app.infrastructure.repositories import standard_reviews as sr
from app.infrastructure.repositories import standard_work as sw
from app.infrastructure.repositories.classification_admin import (
    DraftReceipt,
    Editor,
    NodeReferences,
    Overview,
    Preview,
    Publication,
)
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.knowledge_arrivals import policies
from app.infrastructure.repositories.meaning_desk import Workspace
from app.infrastructure.repositories.member_review import MemberReview, member_policies
from app.infrastructure.repositories.origin_review import OriginReview
from app.infrastructure.repositories.reading_decision import (
    Accept,
    Acceptance,
    Result,
    Retry,
    RetryReceipt,
    Return,
    Returned,
    decide,
    decision_receipt,
)
from app.infrastructure.repositories.reading_review import ReadingReview, reading_review
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call as _call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.endpoints.user_run_routes import get_user_run_service
from app.interfaces.http.middleware.auth import (
    require_knowbase_admin,
)
from app.interfaces.schemas.user_library import VocabularyRead

router = APIRouter(prefix="/admin/v1/user-data", tags=["管理-用户资料"])

DB = Annotated[AsyncSession, Depends(get_db_session)]
Viewer = Annotated[Principal, Depends(require_knowbase_admin)]
Disposer = Annotated[Principal, Depends(require_knowbase_admin)]
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]
Runs = Annotated[UserRunService, Depends(get_user_run_service)]


class UsageRowRead(BaseModel):
    subject: str
    bytes_used: int
    materials: int


class UsageRead(BaseModel):
    quota_bytes: int
    users: list[UsageRowRead]


class DescriptionStatRead(BaseModel):
    vocab_version: int | None
    status: str
    doc_type: str | None
    count: int


class AdminVocabularyRead(BaseModel):
    """词表（在代码里，带版本号；改名、删除、改词义才升版本，0049 第二节）
    与描述的分布。"""

    version: int
    vocabulary: VocabularyRead
    publication: PublicationRules
    members: MemberRules
    descriptions: list[DescriptionStatRead]


class AdminMaterialRead(BaseModel):
    material_id: str
    owner: str
    name: str
    content_origin: str
    license: str
    doc_type: str | None
    description_status: str
    vocab_version: int
    current_version: int
    created_at: datetime
    deleted_at: datetime | None
    disabled_at: datetime | None


class DeletionRead(BaseModel):
    id: str
    material_id: str | None
    action: str
    reason: str
    state: str
    pending: list[str]


class DisposeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=80)


class PurgeIn(DisposeIn):
    # 内容本身是必须删的个人信息：别人还合法用着也删（通知、补偿买家在 knowmart）
    personal_info: bool = False


class PurgeRead(BaseModel):
    # 真删了内容；别人还合法用着又不是必须删的个人信息时只撤所有者的关系
    purged: bool
    result: Literal["purged", "relation_only"]


@router.get("/usage", response_model=UsageRead)
async def usage(
    _: Viewer,
    service: Library,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    rows = await _call(lambda: service.usage_overview(limit, offset))
    return UsageRead(
        quota_bytes=QUOTA_BYTES,
        users=[UsageRowRead(**r) for r in rows],  # type: ignore[arg-type]
    )


@router.get("/vocabulary", response_model=AdminVocabularyRead)
async def vocabulary(_: Viewer, service: Library, db: DB) -> AdminVocabularyRead:
    stats = await _call(lambda: service.description_overview())
    return AdminVocabularyRead(
        version=VOCAB_VERSION,
        vocabulary=VocabularyRead.model_validate(await _call(service.vocabulary)),
        publication=await _call(lambda: policies(db)),
        members=await _call(lambda: member_policies(db)),
        descriptions=[DescriptionStatRead.model_validate(s) for s in stats],
    )


@router.get("/materials", response_model=list[AdminMaterialRead])
async def materials(
    viewer: Viewer,
    service: Library,
    owner: str | None = Query(default=None, min_length=1, max_length=255),
    material_id: str | None = Query(default=None, min_length=1, max_length=64),
    disabled: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):

    found = await _call(
        lambda: service.find_for_admin(
            owner=owner,
            material_id=material_id,
            disabled=disabled,
            limit=limit,
            offset=offset,
        )
    )
    return [
        AdminMaterialRead(
            material_id=m.id,
            owner=m.owner,
            name=m.name,
            content_origin=m.content_origin,
            license=m.license,
            doc_type=m.description.doc_type,
            description_status=m.description.status,
            vocab_version=m.description.vocab_version,
            current_version=m.current_version,
            created_at=m.created_at,
            deleted_at=m.deleted_at,
            disabled_at=m.disabled_at,
        )
        for m in found
    ]


@router.get("/materials/{material_id}/deletions", response_model=list[DeletionRead])
async def deletions(material_id: str, _: Viewer, runs: Runs):
    events = await _call(lambda: runs.deletions_of_material(material_id))
    return [DeletionRead(**e) for e in events]  # type: ignore[arg-type]


@router.post("/materials/{material_id}/disable", status_code=204)
async def disable(material_id: str, payload: DisposeIn, user: Disposer, runs: Runs):
    """禁用（违规处置）：停一切新读取，在跑的授权也撤；留删除事件。"""
    await _call(lambda: runs.disable(user.subject, material_id, payload.reason))


@router.post("/materials/{material_id}/purge", response_model=PurgeRead)
async def purge(material_id: str, payload: PurgeIn, user: Disposer, runs: Runs):
    """依法清除：没有别人的使用权，或内容是必须删的个人信息时真删。"""
    purged = await _call(
        lambda: runs.purge_material(
            user.subject,
            material_id,
            payload.reason,
            personal_info=payload.personal_info,
        )
    )
    return PurgeRead(purged=purged, result="purged" if purged else "relation_only")


class HoldingMatchRead(BaseModel):
    material_id: str
    content_version: int
    digest: str


class PublicHoldingsRead(BaseModel):
    queried_at: datetime
    chart_version: int
    matches: list[HoldingMatchRead]


materials_router = APIRouter(prefix="/admin/v1/materials", tags=["管理-资料主档"])


@materials_router.get("/holdings", response_model=PublicHoldingsRead)
async def public_holdings(
    _: Viewer,
    service: Library,
    subject: str = Query(min_length=1, max_length=64),
    doc_type: str = Query(min_length=1, max_length=32),
    period: str = Query(min_length=4, max_length=21),
    edition: Literal["full", "summary", "english"] = "full",
) -> PublicHoldingsRead:
    """核验公开披露原件的可用主档；空集不代表私有库或外部渠道没有资料。"""
    queried_at, matches = await _call(
        lambda: service.public_holdings(
            subject=subject, doc_type=doc_type, period=period, edition=edition
        )
    )
    return PublicHoldingsRead(
        queried_at=queried_at,
        chart_version=CHART_VERSION,
        matches=[HoldingMatchRead(**match.__dict__) for match in matches],
    )


@router.get("/meaning-work")
async def meaning_desk(
    filters: Annotated[mw.Filter, Query()], user: Viewer, db: DB
) -> mw.Desk:
    """词表与分类按经办范围选已收条目，查当前稿、历史和处理权限。"""
    return await (await Workspace.open(db, user)).desk(filters)


@router.post("/meaning-work/preview")
async def meaning_impact(change: mw.Change, user: Viewer, db: DB) -> mw.Impact:
    """每项治理决定前对照原文、同名项、依赖和受影响的引用。"""
    return await governance.preview(db, user, change)


@router.post("/meaning-work")
async def decide_meaning(command: mw.Confirm, user: Viewer, db: DB) -> mw.Receipt:
    """维护人和复核人在原稿确认变更，发布和停用随决定登记序号。"""
    try:
        return await governance.decide(db, user, command)
    except NotFoundError as exc:
        # Losing access after preview is a rejection, not a field error.
        raise ForbiddenError() from exc


@router.get("/meaning-work/{operation}")
async def meaning_receipt(operation: UUID, user: Viewer, db: DB) -> mw.Receipt:
    """换端和中断后按原号核对当时的决定。"""
    return await (await Workspace.open(db, user)).read(operation)


@router.get("/meaning-imports")
async def import_desk(user: Viewer, db: DB, operation: UUID | None = None) -> mi.Desk:
    """词表与分类的专业维护人选择获准来源，返回同范围的批次。"""
    return await imports.desk(db, user, operation)


@router.post("/meaning-imports/preview")
async def preview_import(request: mi.Selection, user: Viewer, db: DB) -> mi.Preview:
    """导入前查重或从原批次只查异常行，无暂存副作用。"""
    return await imports.preview(db, user, request)


@router.post("/meaning-imports")
async def stage_source(request: mi.Confirm, user: Viewer, db: DB) -> mi.Receipt:
    """确认本次来源和差异，只建立待核条目。"""
    return await imports.stage(db, user, request)


@router.get("/meaning-imports/{operation}")
async def read_import(operation: UUID, user: Viewer, db: DB) -> mi.Receipt:
    """原批次换端继续及丢失答复后查回。"""
    return await imports.read(db, user, operation)


@router.get("/meanings")
async def semantic_candidates(
    filters: Annotated[sd.Browse, Query()], user: Viewer, db: DB, response: Response
) -> sd.Directory:
    response.headers["Cache-Control"] = "private, no-store"
    return await sd.browse(db, user, filters)


@router.get("/standards/fields")
async def standard_fields(
    filters: Annotated[sf.Filters, Query()], user: Viewer, db: DB
) -> sf.FieldPage:
    """标准化管理按资料版和口径定位公开原行，默认列待核项。"""
    return await sf.fields(db, user, filters)


@router.get("/standards/fields/{row}")
async def standard_field(row: UUID, user: Viewer, db: DB) -> sf.Comparison:
    """核对当时参与转换的原行和获准查看的其他来源。"""
    return await sf.compare(db, user, row)


@router.get("/standards/rules")
async def standard_rules(
    user: Viewer, db: DB, offset: int = Query(0, ge=0, le=2147483647)
) -> sw.Rules:
    """标准化岗核现行规则和可查的草稿。"""
    return await sw.rules(db, user, offset)


@router.get("/standards/choices/{row}")
async def standard_choices(row: UUID, user: Viewer, db: DB) -> sw.Choices:
    """从指定原行读取可用科目修订和最新草稿。"""
    return await _call(lambda: sw.choices(db, user, row))


@router.get("/standards/drafts/{draft}")
async def standard_revision(draft: UUID, user: Viewer, db: DB) -> sw.Revision:
    """管理页重开原稿，冲突时并列显示双方内容。"""
    return await sw.revision(db, user, draft)


@router.post("/standards/drafts")
async def draft_standard(change: MappingEdit, user: Viewer, db: DB) -> sw.Receipt:
    """维护岗按当前草稿版保存，不改变正式映射。"""
    return await _call(lambda: sw.submit(db, user, change))


@router.post("/standards/trials")
async def standard_trial(request: Trial, user: Viewer, db: DB) -> sw.Receipt:
    """维护岗提交独立预期并比较新旧结果。"""
    return await _call(lambda: sw.submit(db, user, request))


@router.get("/standards/impact/{draft}")
async def standard_impact(
    draft: UUID, user: Viewer, db: DB, offset: int = Query(0, ge=0, le=2147483647)
) -> Impact:
    """标准化岗复核前逐页核对当前试算和全部受影响的资料版。"""
    return await _call(lambda: sr.impact(db, user, draft, offset))


@router.post("/standards/reviews")
async def standard_review(
    request: StandardReview, user: Viewer, db: DB
) -> ReviewReceipt:
    """复核人按试算与影响清单给出同意或退回依据。"""
    return await _call(lambda: sr.decide(db, user, request))


@router.post("/standards/releases")
async def standard_release(
    request: MappingPublication, user: Viewer, db: DB
) -> MappingRelease:
    """发布岗在管理端确认复核号和作用范围，同时登记各资料版重算任务。"""
    return await _call(lambda: sr.decide(db, user, request))


@router.get("/standards/releases")
async def standard_publications(
    user: Viewer, db: DB, offset: int = Query(0, ge=0, le=2147483647)
) -> sc.Publications:
    """标准化岗按发布号逐批查看已派、待办与异常数。"""
    return await sc.publications(db, user, offset)


@router.get("/standards/releases/{publication}")
async def standard_progress(
    publication: UUID, user: Viewer, db: DB, offset: int = Query(0, ge=0, le=2147483647)
) -> sc.Progress:
    """查证各版表格的重算尝试与当前可继续的工作。"""
    return await sc.progress(db, user, publication, offset)


@router.get("/standards/releases/{publication}/rollback")
async def standard_rollback(
    publication: UUID, user: Viewer, db: DB, offset: int = Query(0, ge=0, le=2147483647)
) -> sc.rollback.Rollback:
    """发布岗回退前核对原版本、可恢复结果、已撤来源和待处理项。"""
    return await _call(lambda: sc.preview(db, user, publication, offset))


@router.post("/standards/controls")
async def standard_control(
    request: sc.Control, user: Viewer, db: DB
) -> sc.ControlReceipt:
    """发布岗暂停或恢复未派项，单项重试明确失败任务，或按核过的范围回退。"""
    return await _call(lambda: sc.control(db, user, request))


@router.get("/standards/receipts/{operation}")
async def standard_receipt(operation: UUID, user: Viewer, db: DB) -> sw.Receipt:
    """断线后由原经办人只按操作号查回保存、试算、复核或发布回执。"""
    result = await sw.receipt(db, user, operation)
    if not result:
        raise NotFoundError()
    return result


@router.get("/classification")
async def classification_overview(
    user: Viewer, db: DB, revision: int | None = Query(None, gt=0)
) -> Overview:
    editor = await _call(lambda: Editor.open(db, user))
    return await _call(lambda: editor.overview(revision))


@router.get("/classification/nodes/{code}")
async def classification_node(
    code: str, user: Viewer, db: DB, revision: int = Query(gt=0)
) -> NodeReferences:
    """词表维护人打开指定修订的节点，核对引用范围和已发布历史。"""
    editor = await _call(lambda: Editor.open(db, user))
    return await _call(lambda: editor.node(code, revision))


@router.post("/classification/draft")
async def classification_draft(change: Edit, user: Viewer, db: DB) -> DraftReceipt:
    editor = await _call(lambda: Editor.open(db, user, write=True))
    return await _call(lambda: editor.save(change))


@router.get("/classification/receipts/{operation}")
async def classification_receipt(
    operation: UUID, user: Viewer, db: DB
) -> DraftReceipt | Publication:
    editor = await _call(lambda: Editor.open(db, user))
    return await editor.receipt(operation)


@router.get("/classification/preview/{operation}")
async def classification_preview(operation: UUID, user: Viewer, db: DB) -> Preview:
    editor = await _call(lambda: Editor.open(db, user))
    return await _call(lambda: editor.preview(operation))


@router.post("/classification/publish")
async def classification_publish(request: Publish, user: Viewer, db: DB) -> Publication:
    editor = await _call(lambda: Editor.open(db, user, write=True))
    return await _call(lambda: editor.publish(request))


@router.get("/quality/cases/{case}")
async def quality_case(
    case: UUID, revision: int, user: Viewer, db: DB
) -> ReadingReview:
    """入库岗从本人领取的读法异常查看本次检查，原文权限独立。"""
    return await _call(lambda: reading_review(Assigned(db, user), case, revision))


@router.post("/quality/cases/{case}/retry", response_model=RetryReceipt)
async def quality_retry(case: UUID, request: Retry, user: Viewer, db: DB) -> Result:
    """当前领办人从质检详情仅补做原来明确失败的一种读法。"""
    return await _call(lambda: decide(Assigned(db, user), case, request))


@router.post("/quality/cases/{case}/accept", response_model=Acceptance)
async def quality_accept(case: UUID, request: Accept, user: Viewer, db: DB) -> Result:
    """当前领办人从原异常核验后续合格读法，只办结本项。"""
    return await _call(lambda: decide(Assigned(db, user), case, request))


@router.post("/quality/cases/{case}/return", response_model=Returned)
async def quality_return(case: UUID, request: Return, user: Viewer, db: DB) -> Result:
    """入库岗退回原批次项或原交接，保留收件责任并等候补证。"""
    return await _call(lambda: decide(Assigned(db, user), case, request))


@router.get("/quality/decisions/{operation}")
async def quality_receipt(operation: UUID, user: Viewer, db: DB) -> Result:
    """经办人在入库工作台按原决定号查回质检凭据。"""
    return await _call(lambda: decision_receipt(Assigned(db, user), operation))


# Only the current assignee in the intake desk can compare source evidence.
@router.get("/origins/cases/{case}")
async def origin_case(
    case: UUID, revision: int, user: Viewer, db: DB, library: Library
) -> Review:
    _, detail = await _call(
        lambda: OriginReview(db, user, library.uploads).current(case, revision)
    )
    return detail


@router.post("/origins/cases/{case}/preview")
async def origin_preview(
    case: UUID, change: Proposal, user: Viewer, db: DB, library: Library
) -> Assessment:
    preview, _ = await _call(
        lambda: OriginReview(db, user, library.uploads).assess(case, change)
    )
    return preview


@router.post("/origins/cases/{case}/decide")
async def origin_decide(
    case: UUID, change: Confirm, user: Viewer, db: DB, library: Library
) -> Resolution:
    return await _call(
        lambda: OriginReview(db, user, library.uploads).decide(case, change)
    )


@router.get("/origins/receipts/{operation}")
async def origin_receipt(
    operation: UUID, user: Viewer, db: DB, library: Library
) -> Resolution:
    return await _call(
        lambda: OriginReview(db, user, library.uploads).receipt(operation)
    )


@router.get("/members/cases/{case}")
async def member_case(
    case: UUID,
    revision: int,
    user: Viewer,
    db: DB,
    library: Library,
    sheet: Annotated[int, Query(ge=0, lt=50)] = 0,
) -> members.Review:
    """已领办的入库岗核对这一版原表、列和身份条件。"""
    table = await _call(
        lambda: MemberReview(db, user, library.uploads).inspect(case, revision, sheet)
    )
    return table.view


@router.post("/members/cases/{case}/preview")
async def member_preview(
    case: UUID,
    change: members.Proposal,
    user: Viewer,
    db: DB,
    library: Library,
    offset: Annotated[int, Query(ge=0, lt=100000)] = 0,
) -> members.Preview:
    """同一张原表试比全部行，分段查看结果。"""
    preview, _ = await _call(
        lambda: MemberReview(db, user, library.uploads).assess(case, change, offset)
    )
    return preview


@router.post("/members/cases/{case}/decide")
async def member_decide(
    case: UUID, change: members.Confirm, user: Viewer, db: DB, library: Library
) -> members.Receipt:
    """按核过的版本和差异登记事实，依据不全只保留待核。"""
    return await _call(
        lambda: MemberReview(db, user, library.uploads).decide(case, change)
    )


@router.get("/members/receipts/{operation}")
async def member_receipt(
    operation: UUID, user: Viewer, db: DB, library: Library
) -> members.Receipt:
    """入库工作台按原号查回本人决定。"""
    return await _call(
        lambda: MemberReview(db, user, library.uploads).receipt(operation)
    )
