"""Single writer for the catalog. Reading a draft never reserves its publication."""

from datetime import datetime
from typing import TypedDict
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from app.domain.classification import Catalog, Definition, Industry, Specialty
from app.domain.classification_edit import (
    DimensionDraft,
    Edit,
    Example,
    Publish,
    SpecialtyDraft,
    example_for,
    revise,
)
from app.domain.document_dimensions import Dimension
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.models.classification import (
    ClassificationChange as Change,
)
from app.infrastructure.models.classification import (
    ClassificationGrant as Grant,
)
from app.infrastructure.models.classification import (
    ClassificationNotice as Notice,
)
from app.infrastructure.models.classification import (
    ClassificationRelease as Release,
)
from app.infrastructure.models.classification import (
    IndustryImport,
)
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataResolution as Resolution,
)
from app.infrastructure.repositories.classification import catalog

CONSUMERS = ("knowbench", "knowfeed", "knowlab", "knowmart")


class DraftReceipt(TypedDict):
    operation: UUID
    draft: UUID
    version: int
    base: int
    node: dict[str, JsonValue]
    place_before: str | None
    suggestion: bool


class DraftRow(DraftReceipt):
    mine: bool


class Publication(TypedDict):
    operation: UUID
    revision: int
    change: UUID
    digest: str
    released_at: datetime


class Access(TypedDict):
    industry: str
    edit: bool
    publish: bool


class Adoption(TypedDict):
    app: str
    applied: int | None
    indexed: int | None
    checked_at: datetime | None
    issue: str | None


class Overview(TypedDict):
    example: Example | None
    revision: int
    definition: Definition
    dimensions: list[Dimension]
    rights: list[Access]
    drafts: list[DraftRow]
    unconfirmed: int | None
    sync: list[Adoption]


class Preview(TypedDict):
    example: Example | None
    change: UUID
    base: int
    previous: Industry | Specialty | Dimension | None
    node: dict[str, JsonValue]
    impact: dict[str, int]
    place_before: str | None
    digest: str


def stale() -> ConcurrencyConflictError:
    return ConcurrencyConflictError(
        "Review the updated draft or publication", "classification_changed"
    )


def visible(change: Change, rights: dict[str, Grant]) -> bool:
    return "*" in rights or change.scope in rights


def change_receipt(change: Change) -> DraftReceipt:
    return DraftReceipt(
        operation=change.operation_id,
        draft=change.draft,
        version=change.version,
        base=change.base,
        node=change.node,
        place_before=change.place_before,
        suggestion=change.scope != "*" and change.node["kind"] == "industry",
    )


def publication(row: Release) -> Publication:
    if not row.operation_id or not row.change_id:
        raise NotFoundError()
    return Publication(
        operation=row.operation_id,
        revision=row.revision,
        change=row.change_id,
        digest=row.digest,
        released_at=row.released_at,
    )


class Editor:
    def __init__(self, db: AsyncSession, actor: str, rights: dict[str, Grant]) -> None:
        self.db = db
        self.actor = actor
        self.rights = rights

    @classmethod
    async def open(
        cls, db: AsyncSession, user: Principal, *, write: bool = False
    ) -> "Editor":
        if user.roles != ("knowbase.knowledge",):
            raise ForbiddenError()
        if write:
            # Catalog edits are infrequent. Serialize creation, stale checks and
            # receipts, including two commands that use the same operation id.
            await db.execute(text("SELECT pg_advisory_xact_lock(4909,1)"))
        query = (
            select(Grant).where(Grant.subject == user.subject).order_by(Grant.industry)
        )
        if write:
            query = query.with_for_update(read=True)
        grants = {g.industry: g for g in await db.scalars(query)}
        if any(key != "*" for key in grants):
            current = await catalog(db)
            active = {n.code for n in current.definition.industries if n.active}
            grants = {
                key: g for key, g in grants.items() if key == "*" or key in active
            }
        if not grants:
            raise ForbiddenError()
        return cls(db, user.subject, grants)

    async def overview(self, revision: int | None) -> Overview:
        current = await catalog(self.db, revision=revision)
        notices = await self.db.scalars(
            select(Notice)
            .where(Notice.revision == current.revision)
            .order_by(Notice.app)
        )
        pending = select(Change).where(Change.base == current.revision)
        if "*" not in self.rights:
            pending = pending.where(Change.scope.in_(self.rights))
        pending = pending.distinct(Change.draft).order_by(
            Change.draft, Change.version.desc()
        )
        drafts = [
            DraftRow(**change_receipt(row), mine=row.actor == self.actor)
            for row in await self.db.scalars(pending)
        ]
        return Overview(
            example=example_for(current),
            revision=current.revision,
            definition=current.definition,
            dimensions=[r.bind() for r in current.definition.policies.rules],
            rights=[
                Access(industry=g.industry, edit=g.can_edit, publish=g.can_publish)
                for g in self.rights.values()
            ],
            drafts=drafts,
            unconfirmed=await self.db.scalar(
                select(func.count())
                .select_from(IndustryImport)
                .join(Item, Item.id == IndustryImport.item_id)
                .where(
                    IndustryImport.resolved_code.is_(None),
                    Item.classification_revision.is_(None),
                    Item.deleted_at.is_(None),
                )
            )
            if "*" in self.rights
            else None,
            sync=[
                Adoption(
                    app=n.app,
                    applied=n.applied,
                    indexed=n.indexed,
                    checked_at=n.checked_at,
                    issue=n.issue,
                )
                for n in notices
            ],
        )

    async def receipt(self, operation: UUID) -> DraftReceipt | Publication:
        row = await self.db.get(Change, operation)
        if row and row.actor == self.actor and visible(row, self.rights):
            return change_receipt(row)
        release = await self.db.scalar(
            select(Release).where(
                Release.operation_id == operation, Release.actor == self.actor
            )
        )
        if release and release.change_id:
            row = await self.db.get(Change, release.change_id)
            if row and visible(row, self.rights):
                return publication(release)
        raise NotFoundError()

    async def _latest(self, draft: UUID) -> Change:
        row = await self.db.scalar(
            select(Change)
            .where(Change.draft == draft)
            .order_by(Change.version.desc())
            .limit(1)
        )
        if row is None or not visible(row, self.rights):
            raise NotFoundError()
        return row

    @staticmethod
    def _apply(base: Catalog, change: Change) -> Definition:
        if change.base != base.revision:
            raise stale()
        try:
            return revise(base.definition, change.node, change.place_before)
        except ValueError as e:
            raise ValidationError(
                "Check node, parent, meaning and order", "classification_invalid"
            ) from e

    async def save(self, req: Edit) -> DraftReceipt:
        public = self.rights.get("*")
        local = isinstance(req.node, SpecialtyDraft)
        if isinstance(req.node, SpecialtyDraft):
            grant = public or self.rights.get(req.node.industry)
        else:
            grant = public or next(
                (g for g in self.rights.values() if g.can_edit), None
            )
        if not grant or not grant.can_edit:
            raise ForbiddenError()
        if isinstance(req.node, DimensionDraft):
            if not public:
                raise ForbiddenError()
        elif not public and not isinstance(req.node, SpecialtyDraft):
            if req.node.mappings or (req.node.code and not req.draft):
                raise ForbiddenError()
        digest = fingerprint(req.model_dump(mode="json"))
        previous = await self.db.get(Change, req.operation)
        if previous:
            if (
                previous.actor != self.actor
                or not visible(previous, self.rights)
                or previous.request_digest != digest
            ):
                raise stale()
            return change_receipt(previous)
        if await self.db.scalar(
            select(Release.revision).where(Release.operation_id == req.operation)
        ):
            raise stale()
        current = await catalog(self.db)
        if current.revision != req.base:
            raise stale()
        node = req.node.model_dump(mode="json")
        if req.draft:
            head = await self._latest(req.draft)
            if (
                head.version != req.version
                or head.actor != self.actor
                or head.node["code"] != req.node.code
                or head.scope != grant.industry
                or head.node["kind"] != req.node.kind
            ):
                raise stale()
        elif isinstance(req.node, DimensionDraft):
            if not any(
                x.code == req.node.code for x in current.definition.policies.rules
            ):
                raise ValidationError(
                    "Choose a registered attribute", "classification_invalid"
                )
        elif req.node.code:
            if req.node.code not in current.definition.nodes:
                raise ValidationError("Only the platform assigns codes")
        else:
            prefix = "spc_" if local else "ind_"
            node["code"] = prefix + uuid4().hex[:12]
            if node["code"] in current.definition.nodes:
                raise stale()
        change = Change(
            operation_id=req.operation,
            draft=req.draft or req.operation,
            version=req.version + 1,
            base=req.base,
            actor=self.actor,
            scope=grant.industry,
            node=node,
            place_before=req.place_before,
            request_digest=digest,
        )
        self._apply(current, change)
        self.db.add(change)
        result = change_receipt(change)
        await self.db.commit()
        return result

    async def _review(self, operation: UUID) -> tuple[Change, Definition, Preview]:
        change = await self.db.get(Change, operation)
        if not change or not visible(change, self.rights):
            raise NotFoundError()
        head = await self._latest(change.draft)
        if head.operation_id != operation:
            raise stale()
        current = await catalog(self.db)
        definition = self._apply(current, head)
        code = head.node["code"]
        before: Industry | Specialty | Dimension | None = current.definition.nodes.get(
            code
        )
        # No names of private assets or unverified remote counts in a preview.
        impact: dict[str, int] = {}
        if "*" in self.rights:
            if head.node["kind"] == "dimension":
                before = next(
                    r.bind()
                    for r in current.definition.policies.rules
                    if r.code == code
                )
                assigned = Item.attributes.op("?")(code)
            elif head.node["kind"] == "industry":
                impact["research"] = (
                    await self.db.execute(
                        select(func.count(Item.id)).where(
                            Item.industry == code, Item.deleted_at.is_(None)
                        )
                    )
                ).scalar_one()
                impact["requests"] = (
                    await self.db.execute(
                        select(func.count())
                        .select_from(Resolution)
                        .where(Resolution.needs.contains([{"industry": code}]))
                    )
                ).scalar_one()
                assigned = Item.affiliations.op("?")(code)
            else:
                assigned = Item.affiliations.contains({head.node["industry"]: [code]})
            impact["assigned"] = (
                await self.db.execute(
                    select(func.count(Item.id)).where(
                        Item.deleted_at.is_(None), assigned
                    )
                )
            ).scalar_one()
        example = example_for(Catalog(head.base + 1, definition), code)
        if example and (not all(example.results[:2]) or example.results[2]):
            raise ValidationError("Check affiliation rules", "classification_invalid")
        view = Preview(
            example=example,
            change=operation,
            base=change.base,
            previous=before,
            node=change.node,
            impact=impact,
            place_before=head.place_before,
            digest=fingerprint(
                dict(
                    change=str(operation),
                    actor=self.actor,
                    revision=head.base,
                    example=example.model_dump(mode="json") if example else None,
                    definition=definition.model_dump(mode="json"),
                    impact=impact,
                )
            ),
        )
        return head, definition, view

    async def preview(self, operation: UUID) -> Preview:
        return (await self._review(operation))[2]

    async def publish(self, req: Publish) -> Publication:
        change = await self.db.get(Change, req.change)
        if not change or not visible(change, self.rights):
            raise NotFoundError()
        right = self.rights.get("*")
        if change.node["kind"] == "specialty":
            right = right or self.rights.get(change.node["industry"])
        if not right or not right.can_publish:
            raise ForbiddenError()
        previous = await self.db.scalar(
            select(Release).where(Release.operation_id == req.operation)
        )
        if previous:
            if (previous.actor, previous.change_id, previous.preview) != (
                self.actor,
                req.change,
                req.preview,
            ):
                raise stale()
            return publication(previous)
        if await self.db.get(Change, req.operation):
            raise stale()
        _, definition, view = await self._review(req.change)
        if view["digest"] != req.preview:
            raise stale()
        raw = definition.model_dump(mode="json")
        revision = change.base + 1
        release = Release(
            revision=revision,
            operation_id=req.operation,
            change_id=req.change,
            preview=req.preview,
            actor=self.actor,
            definition=raw,
            digest=fingerprint(raw),
        )
        self.db.add(release)
        await self.db.flush()
        self.db.add_all(Notice(revision=revision, app=app) for app in CONSUMERS)
        result = publication(release)
        await self.db.commit()
        return result
