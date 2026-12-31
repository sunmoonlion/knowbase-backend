"""One decision per trial and complete, revalidated set of affected tables."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import ForbiddenError, ServiceUnavailableError
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.standard_release import (
    Affected,
    Impact,
    Reference,
    Review,
    ReviewReceipt,
)
from app.domain.standard_trial import Draft, TrialReceipt
from app.domain.statement_mapping import printed_key
from app.domain.user_data import conflict
from app.infrastructure.external.standard_staff import check_staff
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories import standard_work as work
from app.infrastructure.repositories.standard_fields import (
    Evidence,
    Item,
    Raw,
    Table,
    Version,
    readable,
    source,
    source_row,
)
from app.infrastructure.repositories.user_library import item_description


@dataclass(frozen=True)
class Target:
    item: Affected
    version_id: UUID
    rendition_id: UUID
    description: str


async def targets(db: AsyncSession, actor: Principal, change: Draft) -> list[Target]:
    rule = change.rule
    query = readable(actor).where(
        ApprovedReading.current,
        Item.doc_type == rule.document,
        Item.subject_code.is_not(None),
        Item.description_status == "checked",
        Raw.statement_label == rule.statement,
        Raw.consolidation == rule.scope,
        Raw.period_end >= rule.start,
    )
    if rule.subject:
        query = query.where(Item.subject_code == rule.subject)
    if rule.until:
        query = query.where(Raw.period_end <= rule.until)
    if rule.except_on:
        query = query.where(Raw.period_end.not_in(rule.except_on))
    query = query.order_by(
        Item.id, Version.version_no, Table.id, Raw.ordinal
    ).with_for_update(read=True, of=[Item, ApprovedReading])
    # Bind to the whole disclosure version. A comparative column can refer to
    # another year and can occur again in a different disclosure.
    matches: dict[UUID, tuple[Evidence, set[date]]] = {}
    key = rule.keys()[0]
    async for row in await db.stream(query.execution_options(yield_per=128)):
        raw, table, item, version = row
        if raw.period_end and printed_key(source_row(raw)) == key:
            matches.setdefault(version.id, (Evidence(*row._tuple()), set()))[1].add(
                raw.period_end
            )
    return [
        Target(
            item=Affected(
                material=m.item.id,
                version=m.version.version_no,
                name=m.item.name,
                subject=m.item.subject_code or "",
                edition=m.table.rendition_no,
                original_digest=m.version.sha256,
                table_digest=m.table.sha256 or "",
                periods=tuple(sorted(periods)),
                disclosed=m.version.disclosed_on,
            ),
            version_id=m.version.id,
            rendition_id=m.table.id,
            description=fingerprint(item_description(m.item).as_dict()),
        )
        for m, periods in matches.values()
    ]


@dataclass(frozen=True)
class Scope:
    ref: Reference
    change: Draft
    items: list[Target]
    review: ReviewReceipt | None


async def proposal(
    db: AsyncSession, actor: Principal, draft: UUID
) -> tuple[Draft, TrialReceipt]:
    rev = await work.revision(db, actor, draft)
    change, trial = rev.current, rev.trial
    if (
        not trial
        or not trial.passed
        or trial.digest != change.digest
        or trial.row != change.row
        or trial.version != change.version
        or trial.draft != draft
        or trial.checks["history"].new is None
    ):
        raise conflict(
            "standard_trial",
            "A successful trial including the original value is required",
        )
    evidence = await source(db, actor, change.row)
    await work.verify(db, evidence, change.base, change.table_digest)
    if work.draft_digest(change, evidence) != change.digest:
        raise conflict("standard_changed", "Review this source and draft again")
    return change, trial


async def scope(db: AsyncSession, actor: Principal, draft: UUID) -> Scope:
    change, trial = await proposal(db, actor, draft)
    found = await targets(db, actor, change)
    if not found:
        raise conflict("standard_scope", "No affected table is currently available")
    stamp = fingerprint(
        dict(
            trial=trial.model_dump(mode="json"),
            change=change.digest,
            tables=[
                (
                    str(t.version_id),
                    str(t.rendition_id),
                    t.description,
                    t.item.model_dump(mode="json"),
                )
                for t in found
            ],
        )
    )
    ref = Reference(
        draft=draft,
        version=change.version,
        base=change.base,
        digest=change.digest,
        trial=trial.operation,
        scope=stamp,
    )
    saved = await db.scalar(
        text("""
        SELECT receipt FROM standard_work WHERE kind='review'
            AND receipt->>'trial'=:trial AND receipt->>'scope'=:stamp
    """),
        dict(trial=str(trial.operation), stamp=stamp),
    )
    return Scope(
        ref, change, found, ReviewReceipt.model_validate(saved) if saved else None
    )


Action = Literal["review", "publish"]


async def inquiry(
    db: AsyncSession, actor: Principal, ref: Reference, action: Action
) -> StandardCheck | None:
    people = tuple(
        await db.scalars(
            text("""
        SELECT DISTINCT actor FROM standard_work WHERE draft=:d
            AND kind IN ('draft','trial') ORDER BY actor
    """),
            dict(d=ref.draft),
        )
    )
    if not people or actor.subject in people or len(people) > 128:
        return None
    return StandardCheck(
        issuer=actor.issuer,
        candidate=actor.subject,
        participants=people,
        draft=ref.draft,
        version=ref.version,
        trial=ref.trial,
        action=action,
    )


async def impact(
    db: AsyncSession, actor: Principal, draft: UUID, offset: int
) -> Impact:
    rights = await work.authority(db, actor)
    current = await scope(db, actor, draft)
    result = Impact(
        **current.ref.model_dump(),
        items=[t.item for t in current.items[offset : offset + 20]],
        total=len(current.items),
        review=current.review,
        can_review=False,
        can_publish=False,
        clearance="read_only",
    )
    action: Action
    if current.review is None and rights.can_review:
        action = "review"
    elif current.review and current.review.accept and rights.can_publish:
        action = "publish"
    else:
        return result
    check = await inquiry(db, actor, current.ref, action)
    if not check:
        return result.model_copy(update=dict(clearance="ineligible"))
    # No locks or database sessions held during the service call.
    await db.rollback()
    try:
        verification = await check_staff(check)
    except ServiceUnavailableError:
        verification = None
    # During the call the source can be revoked, or the trial superseded.
    # Recheck even on a timeout before returning any disclosure details.
    latest = await scope(db, actor, draft)
    ensure_scope(latest, current.ref)
    if (
        latest.review != current.review
        or (await work.authority(db, actor)) != rights
        or await inquiry(db, actor, current.ref, action) != check
    ):
        raise conflict("standard_changed", "Review eligibility or decision changed")
    if not verification:
        return result.model_copy(update=dict(clearance="unavailable"))
    if not verification.eligible:
        return result.model_copy(update=dict(clearance="unverified"))
    return result.model_copy(
        update=dict(
            clearance="eligible",
            can_review=action == "review",
            can_publish=action == "publish",
        )
    )


def ensure_scope(current: Scope, command: Reference) -> None:
    if current.ref.model_dump() != command.model_dump(
        include=set(Reference.model_fields)
    ):
        raise conflict(
            "standard_changed", "Review the current trial and all affected versions"
        )


async def verify_parties(
    db: AsyncSession, actor: Principal, ref: Reference, action: Action
) -> Separation:
    check = await inquiry(db, actor, ref, action)
    if not check:
        raise ForbiddenError()
    await db.rollback()
    verification = await check_staff(check)
    if not verification.eligible:
        raise ForbiddenError()
    return verification


async def review(db: AsyncSession, actor: Principal, command: Review) -> ReviewReceipt:
    if not (await work.authority(db, actor)).can_review:
        raise ForbiddenError()
    digest = fingerprint(command.model_dump(mode="json"))
    saved = await work.receipt(db, actor, command.operation, request=digest)
    if isinstance(saved, ReviewReceipt):
        return saved
    current = await scope(db, actor, command.draft)
    ensure_scope(current, command)
    verification = await verify_parties(db, actor, current.ref, "review")
    await db.execute(text("SELECT pg_advisory_xact_lock(4912,1)"))
    if not (await work.authority(db, actor)).can_review:
        raise ForbiddenError()
    saved = await work.receipt(db, actor, command.operation, request=digest)
    if isinstance(saved, ReviewReceipt):
        return saved
    current = await scope(db, actor, command.draft)
    ensure_scope(current, command)
    if current.review:
        raise conflict("standard_review", "This trial already has a decision")
    check = await inquiry(db, actor, current.ref, "review")
    if (
        not check
        or check.digest() != verification.request
        or (datetime.now(UTC) - verification.checked_at).total_seconds() > 15
    ):
        raise ForbiddenError()
    result = ReviewReceipt(
        **command.model_dump(), row=current.change.row, total=len(current.items)
    )
    await work.record(db, actor, result, result.row, digest, verification)
    return result
