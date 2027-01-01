"""Test mapping revisions without issuing orders or changing official facts."""

from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import column, exists, select, table, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.standard_policy import Policy
from app.domain.standard_release import ControlReceipt, Release, ReviewReceipt
from app.domain.standard_rule import Operand, targets
from app.domain.standard_trial import (
    Draft,
    Edit,
    Trial,
    TrialReceipt,
    inputs,
    run_trial,
)
from app.domain.statement_mapping import ACCOUNTS, NAMES
from app.domain.statement_meaning import Definition, definition
from app.domain.user_data import conflict, refused
from app.domain.user_facts import RawFact
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories import standard_meanings
from app.infrastructure.repositories.standard_fields import (
    Account,
    Evidence,
    Raw,
    readable,
    source,
    stored_rows,
)
from app.infrastructure.repositories.statement_tables import (
    current_rule,
    lock_policy,
    policy,
)
from app.infrastructure.repositories.user_library import item_description


class Revision(BaseModel):
    current: Draft
    trial: TrialReceipt | None


class Choices(BaseModel):
    base: str
    account_digest: str
    account_revision: str
    definitions: list[Definition]
    can_draft: bool
    revision: Revision | None
    current: bool
    inputs: list[Operand]


class Rules(BaseModel):
    base: str
    can_draft: bool
    active: dict[str, dict[str, Account]]
    drafts: list[Draft]
    more: bool


Receipt = Draft | TrialReceipt | ReviewReceipt | Release | ControlReceipt
READ_RECEIPT = TypeAdapter(Receipt)


class Authority(BaseModel):
    can_draft: bool = False
    can_review: bool = False
    can_publish: bool = False

    def may_act(self, kind: str) -> bool:
        if kind in ("trial", "draft"):
            return self.can_draft
        if kind == "review":
            return self.can_review
        if kind in ("control", "release"):
            return self.can_publish
        return False


async def authority(db: AsyncSession, actor: Principal) -> Authority:
    if actor.roles != ("knowbase.standards",):
        raise ForbiddenError()
    rights = (
        (
            await db.execute(
                text("""
        SELECT can_draft,can_review,can_publish FROM standard_authority
        WHERE subject=:actor FOR SHARE
    """),
                {"actor": actor.subject},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Authority.model_validate(rights) if rights else Authority()


async def original(db: AsyncSession, evidence: Evidence) -> list[RawFact]:
    raw, _ = await stored_rows(db, evidence.table, evidence.item, evidence.version)
    if not raw:
        raise conflict("standard_incomplete", "Source rows are incomplete")
    return raw


async def latest(
    db: AsyncSession, *, draft: UUID | None = None, field: UUID | None = None
) -> Revision | None:
    if (draft is None) == (field is None):
        raise ValueError("Choose a draft or field")
    content = await db.scalar(
        text("""
        SELECT receipt FROM standard_work WHERE kind='draft'
            AND (draft=:draft OR row_id=:row) ORDER BY version DESC LIMIT 1
    """),
        dict(draft=draft, row=field),
    )
    if not content:
        return None
    current = Draft.model_validate(content)
    trial = await db.scalar(
        text("""
        SELECT receipt FROM standard_work
        WHERE draft=:d AND version=:v AND kind='trial'
        ORDER BY created_at DESC,operation DESC LIMIT 1
    """),
        dict(d=current.draft, v=current.version),
    )
    return Revision(
        current=current, trial=TrialReceipt.model_validate(trial) if trial else None
    )


async def revision(db: AsyncSession, actor: Principal, draft: UUID) -> Revision:
    await authority(db, actor)
    data = await latest(db, draft=draft)
    if not data:
        raise NotFoundError()
    await source(db, actor, data.current.row)
    return data


async def selected_table(db: AsyncSession, source: Evidence) -> bool:
    return bool(
        await db.scalar(
            select(ApprovedReading.current)
            .where(ApprovedReading.rendition_id == source.table.id)
            .with_for_update(read=True)
        )
    )


async def choices(db: AsyncSession, actor: Principal, row: UUID) -> Choices:
    rights = await authority(db, actor)
    granted = rights.can_draft
    evidence = await source(db, actor, row)
    selected = evidence.raw
    raw = await original(db, evidence)
    live = (
        await standard_meanings.active(db)
        if granted or rights.can_review or rights.can_publish
        else {}
    )
    codes = targets(selected.statement_label or "")
    previous = await latest(db, field=row)
    baseline = await policy(db)
    return Choices(
        base=baseline.base,
        account_digest=ACCOUNTS.digest,
        account_revision=ACCOUNTS.revision,
        definitions=[
            option
            for ref in live.values()
            if ref.code in codes
            if (option := definition(ref, live, evidence.item.doc_type or ""))
            and selected.period_end
            and (not option.since or selected.period_end >= option.since)
            and (not option.until or selected.period_end <= option.until)
        ],
        can_draft=granted
        and await selected_table(db, evidence)
        and selected.unit_source in ("row", "statement_page")
        and selected.currency == "CNY"
        and evidence.item.current_version == evidence.version.version_no
        and evidence.item.description_status == "checked"
        and evidence.table.detail.get("account_digest") == ACCOUNTS.digest,
        inputs=[
            Operand(label=r.label, unit=r.unit)
            for r in raw
            if r.unit_source in ("row", "statement_page") and r.currency == "CNY"
            if (r.statement_label, r.period_end, r.duration, r.consolidation)
            == (
                selected.statement_label,
                selected.period_end,
                selected.duration,
                selected.consolidation,
            )
        ],
        revision=previous,
        current=bool(
            previous
            and previous.current.base == baseline.base
            and standard_meanings.valid(
                live, previous.current.rule, previous.current.meaning
            )
            and draft_digest(previous.current, evidence, baseline)
            == previous.current.digest
        ),
    )


async def rules(db: AsyncSession, actor: Principal, offset: int) -> Rules:
    allowed = (await authority(db, actor)).can_draft
    # Apply the public source check before counting or paging any draft.
    w = table(
        "standard_work",
        column("receipt", JSONB),
        column("created_at"),
        column("operation"),
        column("row_id"),
        column("kind"),
        column("draft"),
        column("version"),
    )
    newer = w.alias("newer")
    pending = await db.scalars(
        readable(actor)
        .join(w, w.c.row_id == Raw.id)
        .with_only_columns(w.c.receipt)
        .where(
            w.c.kind == "draft",
            ~exists(
                select(newer.c.operation)
                .where(
                    newer.c.draft == w.c.draft,
                    newer.c.kind == "draft",
                    newer.c.version > w.c.version,
                )
                .correlate(w)
            ),
        )
        .order_by(w.c.created_at.desc(), w.c.operation.desc())
        .limit(21)
        .offset(offset)
    )
    drafts = [Draft.model_validate(item) for item in pending]
    by_statement: dict[str, dict[str, Account]] = {}
    for (statement, label), code in NAMES.items():
        by_statement.setdefault(statement, {})[label] = Account.from_code(code)
    return Rules(
        base=await current_rule(db),
        can_draft=allowed,
        active=by_statement,
        drafts=drafts[:20],
        more=len(drafts) > 20,
    )


async def receipt(
    db: AsyncSession, actor: Principal, operation: UUID, *, request: str | None = None
) -> Receipt | None:
    rights = await authority(db, actor)
    if not (rights.can_draft or rights.can_review or rights.can_publish):
        raise ForbiddenError()
    saved = (
        await db.execute(
            text("""
        SELECT kind,actor,row_id,request_digest,receipt
          FROM standard_work WHERE operation=:op
    """),
            dict(op=operation),
        )
    ).one_or_none()
    if saved is None:
        return None
    if saved.actor != actor.subject:
        raise NotFoundError()
    if not rights.may_act(saved.kind):
        raise ForbiddenError()
    await source(db, actor, saved.row_id)
    if request and request != saved.request_digest:
        raise conflict("standard_operation", "The request differs from its original")
    return READ_RECEIPT.validate_python(saved.receipt)


async def verify(db: AsyncSession, evidence: Evidence, base: str, digest: str) -> None:
    if (
        not await selected_table(db, evidence)
        or base != await current_rule(db)
        or evidence.table.sha256 != digest
        or evidence.item.current_version != evidence.version.version_no
        or evidence.item.description_status != "checked"
        or not evidence.raw.unit_source
        or evidence.table.detail.get("account_digest") != ACCOUNTS.digest
    ):
        raise conflict("standard_changed", "Review this version and its rule again")


def draft_digest(change: Edit | Draft, evidence: Evidence, baseline: Policy) -> str:
    return fingerprint(
        dict(
            base=change.base,
            permitted=sorted(baseline.permitted()),
            table=change.table_digest,
            row=str(change.row),
            description=item_description(evidence.item).as_dict(),
            rule=change.rule.model_dump(mode="json"),
            meaning=change.meaning.model_dump(mode="json") if change.meaning else None,
        )
    )


async def save(db: AsyncSession, actor: Principal, command: Edit) -> Draft:
    evidence = await source(db, actor, command.row)
    await verify(db, evidence, command.base, command.table_digest)
    await standard_meanings.verify(db, command)
    current = await latest(db, field=command.row)
    if (current.current.draft if current else None) != command.draft or (
        current.current.version if current else 0
    ) != command.version:
        raise conflict("standard_changed", "Review the other editor's revision")
    digest = draft_digest(command, evidence, await policy(db))
    if current and current.current.digest == digest:
        raise refused("standard_unchanged", "No change to the draft")
    inputs(
        command.rule,
        await original(db, evidence),
        evidence.raw.ordinal,
        item_description(evidence.item),
    )
    return Draft(
        operation=command.operation,
        draft=command.draft or command.operation,
        version=command.version + 1,
        base=command.base,
        row=command.row,
        table_digest=command.table_digest,
        rule=command.rule,
        meaning=command.meaning,
        digest=digest,
    )


async def submit(db: AsyncSession, actor: Principal, command: Edit | Trial) -> Receipt:
    # A short editorial transaction serializes revision checks, uniqueness and
    # receipts across both actions. No worker or external call runs under it.
    await lock_policy(db, writing=True)
    if not (await authority(db, actor)).can_draft:
        raise ForbiddenError()
    request = fingerprint(command.model_dump(mode="json"))
    saved = await receipt(db, actor, command.operation, request=request)
    if saved:
        return saved
    result: Receipt
    if isinstance(command, Edit):
        result = await save(db, actor, command)
        row = command.row
    else:
        change = (await revision(db, actor, command.draft)).current
        row = change.row
        evidence = await source(db, actor, row)
        await verify(db, evidence, change.base, change.table_digest)
        baseline = await policy(db)
        if (
            command.version != change.version
            or command.digest != change.digest
            or draft_digest(change, evidence, baseline) != change.digest
        ):
            raise conflict("standard_changed", "Run examples against the current draft")
        await standard_meanings.verify(db, change)
        result = run_trial(
            command,
            change.rule,
            await original(db, evidence),
            evidence.raw.ordinal,
            item_description(evidence.item),
            row,
            baseline,
        )
    await record(db, actor, result, row, request)
    await db.commit()
    return result


async def record(
    db: AsyncSession,
    actor: Principal,
    result: Receipt,
    row: UUID,
    request: str,
    verification: Separation | None = None,
) -> None:
    await db.execute(
        text("""
       INSERT INTO standard_work(
           operation,actor,kind,draft,version,row_id,request_digest,receipt,verification)
       VALUES(:op,:actor,:kind,:draft,:version,:row,:digest,
             CAST(:receipt AS jsonb),CAST(:verification AS jsonb))
    """),
        dict(
            op=result.operation,
            actor=actor.subject,
            kind=result.kind,
            draft=result.draft,
            version=result.version,
            row=row,
            digest=request,
            receipt=result.model_dump_json(),
            verification=verification.model_dump_json() if verification else None,
        ),
    )
