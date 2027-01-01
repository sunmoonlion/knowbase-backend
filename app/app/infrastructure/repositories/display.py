"""Read and change exact application candidates under the same lock as issuance."""

import json
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.display import (
    DisplayCheck,
    DisplayDecision,
    DisplayPreference,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
    Outcome,
    PreferenceDecision,
)
from app.domain.platform_consent import AffectedGrant
from app.domain.user_data import UserDataError, conflict, not_found
from app.infrastructure.models.user_data import (
    UserDataDisplayDecision as Decision,
)
from app.infrastructure.models.user_data import (
    UserDataDisplayPreference as Preference,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrant as Grant,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrantItem as Pin,
)
from app.infrastructure.models.user_data import (
    UserDataUse as Use,
)
from app.infrastructure.repositories.library_search import lock_materials
from app.infrastructure.repositories.platform_consent import lock_scope


def _preview_id(
    subject: str, request: DisplayRequest, checks: tuple[DisplayCheck, ...]
) -> UUID:
    # 核对本人看到的目标应用、方向、版本顺序与逐项检查是否仍为同一份。
    return uuid5(
        NAMESPACE_URL,
        json.dumps(
            [
                subject,
                request.model_dump(mode="json"),
                [c.model_dump(mode="json") for c in checks],
            ],
            sort_keys=True,
        ),
    )


async def impact(
    session: AsyncSession, subject: str, request: DisplayRequest, at: datetime
) -> DisplayPreview:
    pins = [(t.material_id, t.version_no) for t in request.targets]
    proofs = defaultdict(list)
    for record in await lock_materials(session, subject, pins):
        proofs[record.item_id, record.version_no].append(tuple(record))
    if len(pins) == 1 and not proofs:
        raise not_found()
    uses = defaultdict(list)
    grants = defaultdict(list)
    independent = {}
    if proofs:
        rows = await session.scalars(
            select(Use)
            .where(
                Use.subject == subject,
                Use.use == f"app:{request.app}",
                tuple_(Use.item_id, Use.version_no).in_(list(proofs)),
            )
            .order_by(Use.id)
            .with_for_update()
        )
        for row in rows:
            uses[row.item_id, row.version_no].append((row.id, row.withdrawn_at))
        active = await session.execute(
            select(Grant, Pin.item_id, Pin.version_no)
            .join(Pin, Pin.grant_id == Grant.id)
            .where(
                Grant.beneficiary == subject,
                Grant.revoked_at.is_(None),
                Pin.revoked_at.is_(None),
                Grant.expires_at > at,
                tuple_(Pin.item_id, Pin.version_no).in_(list(proofs)),
            )
            .order_by(Grant.id)
            .with_for_update()
        )
        for g, item_id, version in active:
            independent[g.id] = AffectedGrant(
                grant_id=g.id,
                revision=g.revision,
                executor_app=g.executor_app,
                ref=g.ref,
                reader_role=g.reader_role,
                expires_at=g.expires_at,
            )
            grants[item_id, version].append(independent[g.id].model_dump(mode="json"))
    checks = []
    for pin in pins:
        if pin not in proofs:
            checks.append(DisplayCheck(state="unavailable", revision=None))
            continue
        live = any(end is None for _, end in uses[pin])
        # 别的行失权、换版或新增授权都不改变这一行的预览。
        revision = uuid5(
            NAMESPACE_URL,
            json.dumps(
                [
                    subject,
                    request.app,
                    request.visible,
                    pin,
                    proofs[pin],
                    uses[pin],
                    grants[pin],
                ],
                default=str,
                sort_keys=True,
            ),
        )
        checks.append(
            DisplayCheck(
                state="change" if live != request.visible else "unchanged",
                revision=revision,
            )
        )
    return DisplayPreview(
        request=request,
        preview_id=_preview_id(subject, request, tuple(checks)),
        checks=tuple(checks),
        unchanged_grants=list(independent.values()),
    )


def receipt(row: Decision) -> DisplayReceipt:
    return DisplayReceipt.model_validate(
        dict(
            operation_id=row.operation_id,
            request=row.preview["request"],
            outcomes=row.outcomes,
            accepted_at=row.effective_at,
        )
    )


async def _apply(
    session: AsyncSession,
    subject: str,
    action: DisplayDecision,
    index: int,
    at: datetime,
) -> Outcome:
    target = action.request.targets[index]
    one = action.request.model_copy(update={"targets": (target,)})
    try:
        check = (await impact(session, subject, one, at)).checks[0]
    except UserDataError as error:
        if error.code != "item_not_found" or len(action.checks) == 1:
            raise
        return "unavailable"
    if check != action.checks[index]:
        if len(action.checks) == 1:
            raise conflict("preview_changed", "review the current display scope")
        return "review"
    if check.state == "unchanged":
        return "unchanged"
    use = f"app:{one.app}"
    if one.visible:
        session.add(
            Use(
                id=uuid4(),
                use=use,
                subject=subject,
                item_id=target.material_id,
                version_no=target.version_no,
                created_at=at,
                created_via="user",
                scope={"operation_id": str(action.operation_id)},
            )
        )
    else:
        row = (
            await session.scalars(
                select(Use).where(
                    Use.subject == subject,
                    Use.item_id == target.material_id,
                    Use.version_no == target.version_no,
                    Use.use == use,
                    Use.withdrawn_at.is_(None),
                )
            )
        ).one()
        row.withdrawn_at = at
    return "changed"


async def decide(
    session: AsyncSession,
    subject: str,
    action: DisplayDecision | UUID,
    now: Callable[[], datetime],
) -> DisplayReceipt:
    """每行和结果同一事务。重复提交只读原回执，继续只能用原号和原预览。"""
    operation = action if isinstance(action, UUID) else action.operation_id
    first = True
    while True:
        async with session.begin():
            await lock_scope(session, subject)
            row = await session.get(
                Decision, (subject, operation), populate_existing=True
            )
            if row is None:
                if isinstance(action, UUID) or not first:
                    raise not_found("decision")
                if action.preview_id != _preview_id(
                    subject, action.request, action.checks
                ):
                    pins = [
                        (t.material_id, t.version_no) for t in action.request.targets
                    ]
                    if not await lock_materials(session, subject, pins):
                        raise not_found()
                    raise conflict(
                        "preview_changed", "review the current display scope"
                    )
                row = Decision(
                    subject=subject,
                    operation_id=operation,
                    preview=action.model_dump(mode="json", exclude={"operation_id"}),
                    outcomes=["pending"] * len(action.checks),
                    effective_at=now(),
                )
                session.add(row)
            elif first and isinstance(action, DisplayDecision):
                if row.preview != action.model_dump(
                    mode="json", exclude={"operation_id"}
                ):
                    raise conflict("decision_conflict", "operation already used")
                return receipt(row)
            if "pending" not in row.outcomes:
                return receipt(row)
            if isinstance(action, UUID):
                action = DisplayDecision(operation_id=operation, **row.preview)
            index = row.outcomes.index("pending")
            results = row.outcomes.copy()
            results[index] = await _apply(session, subject, action, index, now())
            row.outcomes = results
            if "pending" not in results:
                return receipt(row)
        first = False


async def preference(
    session: AsyncSession, subject: str, operation_id: UUID | None = None
) -> DisplayPreference:
    q = select(Preference).where(Preference.subject == subject, Preference.revision > 0)
    if operation_id is not None:
        q = q.where(Preference.operation_id == operation_id)
    row = await session.scalar(q.order_by(Preference.revision.desc()).limit(1))
    if row is None:
        if operation_id is not None:
            raise not_found("decision")
        return DisplayPreference(
            revision=0, decided_at=None, operation_id=None, upload=(), collected=()
        )
    return DisplayPreference.model_validate(
        dict(
            row.choices,
            revision=row.revision,
            decided_at=row.decided_at,
            operation_id=row.operation_id,
        )
    )


async def _lock_preference(
    session: AsyncSession, subject: str, *, writing: bool
) -> None:
    # A delivery can have multiple recipients. Shared locks on reads keep independent
    # deliveries compatible while a settings change locks just its deciding owner.
    lock = func.pg_advisory_xact_lock if writing else func.pg_advisory_xact_lock_shared
    await session.execute(
        select(lock(func.hashtextextended("kb-display:" + subject, 0)))
    )


async def change_preference(
    session: AsyncSession, subject: str, action: PreferenceDecision, at: datetime
) -> DisplayPreference:
    await _lock_preference(session, subject, writing=True)
    choices = action.model_dump(mode="json", include={"upload", "collected"})
    previous = await session.scalar(
        select(Preference).where(
            Preference.subject == subject,
            Preference.operation_id == action.operation_id,
        )
    )
    if previous:
        if previous.revision != action.revision + 1 or previous.choices != choices:
            raise conflict("decision_conflict", "operation already used")
    else:
        if (await preference(session, subject)).revision != action.revision:
            raise conflict("preview_changed", "review the current preference")
        session.add(
            Preference(
                subject=subject,
                operation_id=action.operation_id,
                revision=action.revision + 1,
                decided_at=at,
                choices=choices,
            )
        )
        await session.flush()
    return await preference(session, subject, action.operation_id)


async def apply_preference(
    session: AsyncSession, subject: str, material_id: UUID, source: str, at: datetime
) -> None:
    await _lock_preference(session, subject, writing=False)
    decided = await preference(session, subject)
    apps = {"upload": decided.upload, "collected": decided.collected}[source]
    for app in apps:
        session.add(
            Use(
                id=uuid4(),
                subject=subject,
                item_id=material_id,
                version_no=1,
                use=f"app:{app}",
                created_at=at,
                created_via="default-display",
                scope={"source": source, "revision": decided.revision},
            )
        )
