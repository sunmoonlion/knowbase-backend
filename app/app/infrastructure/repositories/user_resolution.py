"""解析的记录：候选、解析清单、确认、偏好（SDD 0043 第三节）。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace

from sqlalchemy import case, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import array, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.chart_of_accounts import CHART, standard_unit
from app.domain.classification import Catalog, Industry
from app.domain.edition_selection import Use
from app.domain.edition_views import Progress
from app.domain.fact_needs import DatedFact, FactKey
from app.domain.processing_order import Kind
from app.domain.statement_mapping import DURATIONS
from app.domain.user_data import conflict, not_found
from app.domain.user_facts import FactRow
from app.domain.user_library import PUBLIC_OWNER, RESOLVABLE, Holding, require_industry
from app.domain.user_resolution import (
    BoundEdition,
    Candidate,
    Confirmation,
    DescriptionKey,
    IndustryPins,
    Preference,
    Resolution,
    industry_pins,
    item_dict,
    item_from,
    need_from,
    params_from,
)
from app.domain.user_runs import DISPLAY_APP_OF, RUNTIME_APP, RunGrant
from app.domain.vocabulary import VOCAB_VERSION, format_of_media, is_periodic, types_of
from app.infrastructure.models.user_data import (
    UserDataConfirmation,
    UserDataFact,
    UserDataHolding,
    UserDataItem,
    UserDataPreference,
    UserDataResolution,
    UserDataUse,
    UserDataVersion,
)
from app.infrastructure.repositories import reading_content
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.editions import assess, require_current
from app.infrastructure.repositories.handoff_readings import inspect_readings
from app.infrastructure.repositories.restrictions import (
    covers,
    current_readings,
    usable,
)
from app.infrastructure.repositories.user_library import record_holding


def _resolution(row: UserDataResolution) -> Resolution:
    return Resolution(
        id=str(row.id),
        revision=row.revision,
        subject=row.subject,
        app=row.app,
        consumer=row.consumer,
        contract_version=row.contract_version,
        vocab_version=row.vocab_version,
        needs=tuple(need_from(n) for n in row.needs),
        params=params_from(row.params),
        items=tuple(item_from(i) for i in row.items),
        created_at=row.created_at,
        task_ref=row.task_ref,
    )


def _confirmation(row: UserDataConfirmation) -> Confirmation:
    return Confirmation(
        id=str(row.id),
        subject=row.subject,
        app=row.app,
        kind=row.kind,  # type: ignore[arg-type]
        items=tuple(row.items),
        supply=dict(row.supply),
        created_at=row.created_at,
        expires_at=row.expires_at,
        task_ref=row.task_ref,
        resolution_id=str(row.resolution_id) if row.resolution_id else None,
        resolution_revision=row.resolution_revision,
        needs=tuple(row.needs or ()),
    )


async def _check_industries(
    session: AsyncSession,
    pins: IndustryPins,
    *,
    continuing: bool = False,
    writing: bool = True,
) -> None:
    if not pins:
        return
    current = await catalog(session, writing=writing)
    prior: dict[int, Catalog] = {}
    for code, revision in sorted(pins, key=lambda p: p[1] or 0):
        if continuing and revision != current.revision:
            if not revision or revision > current.revision:
                raise conflict(
                    "classification_changed", "review the original classification"
                )
            if revision not in prior:
                prior[revision] = await catalog(session, revision=revision)
            original = prior[revision].definition.nodes.get(code)
            active = current.definition.nodes.get(code)
            # The original key denotes this exact industry, never its descendants.
            if (
                not isinstance(original, Industry)
                or not isinstance(active, Industry)
                or not original.active
                or not active.active
                or (original.meaning, original.boundary)
                != (active.meaning, active.boundary)
            ):
                raise conflict(
                    "classification_changed", "review the original classification"
                )
        else:
            require_industry(current, code, revision)


async def lock_list(db: AsyncSession, key: uuid.UUID) -> int:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"user_data_resolution:{key}"},
    )
    return (
        await db.scalar(
            select(func.max(UserDataResolution.revision)).where(
                UserDataResolution.id == key
            )
        )
        or 0
    )


async def lock_assignment(db: AsyncSession, app: str, ref: str) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"user_data_run_grant:{app}:{ref}"},
    )


async def require_revision(
    db: AsyncSession, key: uuid.UUID, revision: int | None
) -> None:
    if await lock_list(db, key) != revision:
        raise conflict(
            "resolution_changed", "Review the latest revision of the request"
        )


async def require_reviewed(db: AsyncSession, grant: RunGrant) -> None:
    if grant.process not in ("delegation", "test"):
        return
    reviewed = grant.reviewed
    if reviewed:
        await require_revision(db, reviewed.resolution_id, reviewed.revision)
    elif await db.scalar(
        select(UserDataResolution.id)
        .where(
            UserDataResolution.subject == grant.beneficiary,
            UserDataResolution.app == DISPLAY_APP_OF[grant.process],
            UserDataResolution.task_ref == grant.ref,
        )
        .limit(1)
    ):
        raise conflict(
            "resolution_required", "This assignment requires its reviewed list"
        )


class SqlUserResolutionRepository:
    def __init__(
        self, sessions: Callable[[], async_sessionmaker[AsyncSession]]
    ) -> None:
        self._sessions = sessions

    async def candidates(
        self,
        subject: str,
        app: str,
        key: DescriptionKey,
        *,
        public_access: bool = False,
        use: Use | None = None,
    ) -> list[Candidate]:
        async with self._sessions()() as session:
            records = await _visible(session, subject, app, key, public_access, use)
            return [c for c, _, _ in records]

    async def fact_candidates(
        self,
        subject: str,
        app: str,
        key: FactKey,
        *,
        public_access: bool = False,
        use: Use | None = None,
    ) -> list[tuple[Candidate, list[DatedFact]]]:
        """Select editions before evaluating their approved table readings."""
        async with self._sessions()() as session:
            records = await _visible(session, subject, app, key, public_access, use)
            if not records:
                return []
            versions = [v.id for _, _, v in records]
            renditions = await session.scalars(current_readings(versions, "table"))
            chosen = {r.version_id: r for r in renditions}
            facts = (
                await session.execute(
                    select(UserDataFact).where(
                        UserDataFact.rendition_id.in_([r.id for r in chosen.values()]),
                        UserDataFact.code.in_(key.codes),
                        UserDataFact.period_end == key.period_end,
                        UserDataFact.duration == key.duration,
                        UserDataFact.consolidation == key.consolidation,
                    )
                )
            ).scalars()
            by_rendition: dict[uuid.UUID, list[UserDataFact]] = {}
            for fact in facts:
                by_rendition.setdefault(fact.rendition_id, []).append(fact)
            matched = {
                item.id
                for _, item, version in records
                if (table := chosen.get(version.id)) and table.id in by_rendition
            }
            out: list[tuple[Candidate, list[DatedFact]]] = []
            for candidate, item, version in records:
                period = DURATIONS.get(item.doc_type or "")
                if (
                    period
                    and key.disclosure == "first"
                    and item.period_end != key.period_end
                ):
                    # A comparative column is not the period's original statement.
                    continue
                rendition = chosen.get(version.id)
                rows = by_rendition.get(rendition.id, []) if rendition else []
                if rendition is None or not rows:
                    # A recognised statement, another edition with this field or
                    # a named input can be waiting for processing. An unrelated
                    # file with the same period end cannot establish that.
                    statement = (
                        period is not None
                        and key.duration in (period, "instant")
                        and item.period_end == key.period_end
                    )
                    if (
                        statement
                        or item.id in matched
                        or (
                            candidate.finding
                            and candidate.finding.state == "satisfied"
                            and use
                            and use.selection
                            and use.selection.mode in ("fixed", "subscription")
                        )
                    ):
                        out.append((candidate, []))
                    continue
                # A need can be satisfied by more than one document. Verify only
                # these fields, with the same evidence the supplier must present.
                present = replace(key, codes=tuple(dict.fromkeys(f.code for f in rows)))
                reason, _ = await reading_content.review(
                    session, item, version, rendition, present
                )
                if reason:
                    out.append((candidate, []))
                    continue
                dated = [
                    DatedFact(
                        FactRow(
                            subject=item.subject_code,
                            code=fact.code,
                            label=CHART[fact.code].name,
                            value=fact.value,
                            unit=standard_unit(fact.code),
                            currency=fact.currency,
                            period_end=fact.period_end,
                            duration=fact.duration,
                            consolidation=fact.consolidation,
                            material_id=str(item.id),
                            material_name=item.name,
                            version_no=fact.version_no,
                            rendition_no=rendition.rendition_no,
                            page=fact.page,
                            layer="standard",
                            reading_status="current",
                            ref=f"fact:{fact.id}",
                        ),
                        version.disclosed_on
                        if item.content_origin == "disclosure"
                        else item.disclosed_on,
                    )
                    for fact in rows
                ]
                out.append(
                    (
                        replace(
                            candidate,
                            rendition_kind="table",
                            rendition_no=rendition.rendition_no,
                            rendition_sha256=rendition.sha256,
                        ),
                        dated,
                    )
                )
            return out

    # —— 解析清单 ——

    async def check_industries(self, pins: IndustryPins, *, continuing: bool) -> None:
        async with self._sessions()() as session:
            await _check_industries(session, pins, continuing=continuing, writing=False)

    async def add_resolution(
        self,
        resolution: Resolution,
        *,
        expected_revision: int,
        continuing: bool = False,
    ) -> Resolution:
        """在既有修订锁内核对基版，再取新编号；不让旧解析覆盖并发提交的需求。"""
        async with self._sessions()() as session:
            if resolution.task_ref:
                await lock_assignment(session, RUNTIME_APP, resolution.task_ref)
            key = uuid.UUID(resolution.id)
            latest = await lock_list(session, key)
            await _check_industries(
                session, industry_pins(resolution.needs), continuing=continuing
            )
            if latest != expected_revision:
                raise conflict(
                    "resolution_changed",
                    "The data list changed while resolving; reload it before retrying.",
                )
            row = UserDataResolution(
                id=key,
                revision=latest + 1,
                subject=resolution.subject,
                app=resolution.app,
                consumer=resolution.consumer,
                contract_version=resolution.contract_version,
                vocab_version=resolution.vocab_version,
                task_ref=resolution.task_ref,
                needs=[n.as_dict() for n in resolution.needs],
                params=resolution.params.as_dict(),
                items=[item_dict(i) for i in resolution.items],
                created_at=resolution.created_at,
            )
            session.add(row)
            await session.flush()
            entity = _resolution(row)
            await session.commit()
            return entity

    async def reading_progress(
        self, candidate: Candidate, kind: Kind, key: FactKey | None
    ) -> Progress:
        async with self._sessions()() as db:
            row = (
                await db.execute(
                    select(UserDataItem, UserDataVersion)
                    .join(UserDataVersion, UserDataVersion.item_id == UserDataItem.id)
                    .where(
                        UserDataItem.id == uuid.UUID(candidate.material_id),
                        UserDataVersion.version_no == candidate.version_no,
                        UserDataVersion.sha256 == candidate.sha256,
                        UserDataItem.disabled_at.is_(None),
                        UserDataItem.purged_at.is_(None),
                        usable(UserDataVersion.id),
                    )
                )
            ).one_or_none()
            if not row:
                raise not_found("verification")
            result = (await inspect_readings(db, row[0], row[1], (kind,), key))[kind]
            return Progress(
                state=result.state,
                reason=result.reason,
                rule=result.rule,
                missing=result.missing,
            )

    async def editions(
        self, subject: str, material_id: str, version_no: int
    ) -> AsyncGenerator[Resolution]:
        # Intersect the owner's existing decisions with this exact edition.
        table = UserDataResolution
        pin = {"material_id": material_id, "version_no": version_no}
        query = (
            select(table)
            .where(
                table.subject == subject,
                or_(
                    table.items.contains([{"chosen": [pin]}]),
                    table.items.contains([{"candidates": [pin]}]),
                ),
            )
            .order_by(table.created_at.desc(), table.id, table.revision.desc())
        )
        async with self._sessions()() as session:
            stream = await session.stream_scalars(query.execution_options(yield_per=12))
            try:
                async for row in stream:
                    yield _resolution(row)
            finally:
                await stream.close()

    async def resolution(
        self, resolution_id: str, revision: int | None = None
    ) -> Resolution | None:
        try:
            key = uuid.UUID(resolution_id)
        except (ValueError, TypeError):
            return None
        async with self._sessions()() as session:
            query = select(UserDataResolution).where(UserDataResolution.id == key)
            if revision is not None:
                query = query.where(UserDataResolution.revision == revision)
            row = await session.scalar(
                query.order_by(UserDataResolution.revision.desc()).limit(1)
            )
            return _resolution(row) if row is not None else None

    # —— 确认 ——

    async def add_confirmation(
        self,
        confirmation: Confirmation,
        ready: tuple[BoundEdition, ...],
        references: tuple[Holding, ...],
    ) -> None:
        async with self._sessions()() as session:
            if confirmation.resolution_id is not None:
                await require_revision(
                    session,
                    uuid.UUID(confirmation.resolution_id),
                    confirmation.resolution_revision,
                )
            await _check_industries(session, confirmation.industry_pins())
            for holding in sorted(references, key=lambda h: h.material_id):
                await record_holding(session, holding)
            if ready:
                await require_current(
                    session,
                    confirmation.subject,
                    confirmation.app,
                    ready,
                    confirmation.created_at,
                )
            session.add(
                UserDataConfirmation(
                    id=uuid.UUID(confirmation.id),
                    subject=confirmation.subject,
                    app=confirmation.app,
                    kind=confirmation.kind,
                    task_ref=confirmation.task_ref,
                    resolution_id=uuid.UUID(confirmation.resolution_id)
                    if confirmation.resolution_id
                    else None,
                    resolution_revision=confirmation.resolution_revision,
                    needs=list(confirmation.needs),
                    items=list(confirmation.items),
                    supply=dict(confirmation.supply),
                    created_at=confirmation.created_at,
                    expires_at=confirmation.expires_at,
                )
            )
            await session.commit()

    async def confirmation(self, confirmation_id: str) -> Confirmation | None:
        try:
            key = uuid.UUID(confirmation_id)
        except (ValueError, TypeError):
            return None
        async with self._sessions()() as session:
            row = await session.get(UserDataConfirmation, key)
            return _confirmation(row) if row is not None else None

    # —— 偏好 ——

    async def preferences(self, subject: str, consumer: str) -> list[Preference]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataPreference)
                .where(
                    UserDataPreference.subject == subject,
                    UserDataPreference.consumer == consumer,
                )
                .order_by(UserDataPreference.key_id)
            )
            return [
                Preference(
                    subject=r.subject,
                    consumer=r.consumer,
                    key_id=r.key_id,
                    material_ids=tuple(r.material_ids),
                    vocab_version=r.vocab_version,
                    updated_at=r.updated_at,
                )
                for r in rows.scalars()
            ]

    async def save_preference(
        self, preference: Preference, key: DescriptionKey
    ) -> Preference:
        async with self._sessions()() as session:
            await _check_industries(session, industry_pins([key]))
            values = {
                "subject": preference.subject,
                "consumer": preference.consumer,
                "key_id": preference.key_id,
                "material_ids": list(preference.material_ids),
                "vocab_version": preference.vocab_version,
                "updated_at": preference.updated_at,
            }
            await session.execute(
                insert(UserDataPreference)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["subject", "consumer", "key_id"],
                    set_={
                        "material_ids": values["material_ids"],
                        "vocab_version": values["vocab_version"],
                        "updated_at": values["updated_at"],
                    },
                )
            )
            await session.commit()
            return preference


async def _visible(
    session: AsyncSession,
    subject: str,
    app: str,
    key: DescriptionKey | FactKey,
    public_access: bool,
    use: Use | None,
) -> list[tuple[Candidate, UserDataItem, UserDataVersion]]:
    """Use the same eligibility, origin and edition for documents and facts."""
    shown = exists().where(
        UserDataUse.subject == subject,
        UserDataUse.item_id == UserDataItem.id,
        UserDataUse.use == f"app:{app}",
        UserDataUse.version_no == UserDataVersion.version_no,
        UserDataUse.withdrawn_at.is_(None),
    )
    visible = [
        UserDataItem.description_status.in_(RESOLVABLE),
        UserDataItem.vocab_version == VOCAB_VERSION,
        UserDataItem.purged_at.is_(None),
        usable(UserDataVersion.id),
        *(
            _key_conditions(key)
            if isinstance(key, DescriptionKey)
            else [UserDataItem.subject_code == key.subject]
        ),
    ]
    held = (
        select(UserDataHolding, UserDataItem, UserDataVersion, shown.label("shown"))
        .join(UserDataItem, UserDataItem.id == UserDataHolding.item_id)
        .join(UserDataVersion, UserDataVersion.item_id == UserDataItem.id)
        .where(
            UserDataHolding.subject == subject,
            UserDataHolding.ended_at.is_(None),
            covers(UserDataHolding, UserDataVersion.version_no),
            or_(
                UserDataHolding.version_no.is_not(None),
                UserDataHolding.basis == "reference",
                shown,
                UserDataVersion.version_no == UserDataItem.current_version,
            ),
            or_(
                UserDataItem.content_origin != "output",
                UserDataItem.provenance.has_key("converted_from"),
                UserDataItem.provenance.has_key("workspace"),
            ),
            *visible,
        )
        .order_by(
            UserDataItem.created_at,
            UserDataItem.id,
            UserDataVersion.version_no,
            UserDataHolding.id,
        )
    )
    seen: dict[tuple[str, int], tuple[Candidate, UserDataItem, UserDataVersion]] = {}

    def remember(
        item: UserDataItem, version: UserDataVersion, basis: str, allowed: bool
    ) -> None:
        identity = (str(item.id), version.version_no)
        if identity in seen and (seen[identity][0].shown or not allowed):
            return
        found = Candidate(
            material_id=str(item.id),
            version_no=version.version_no,
            sha256=version.sha256,
            content_origin=item.content_origin,
            disclosed_on=version.disclosed_on
            if item.content_origin == "disclosure"
            else item.disclosed_on,
            created_at=item.created_at,
            shown=allowed,
            data_format=format_of_media(version.media_type),
            usable=item.disabled_at is None,
            basis=basis,
            name=item.name,
            media_type=version.media_type,
            size_bytes=version.size_bytes,
        )
        seen[identity] = (found, item, version)

    for holding, item, version, is_shown in (await session.execute(held)).all():
        reference = holding.basis == "reference"
        remember(
            item,
            version,
            "reference" if reference else "display",
            bool(is_shown) or reference,
        )
    if public_access:
        public = (
            select(UserDataItem, UserDataVersion)
            .join(UserDataVersion, UserDataVersion.item_id == UserDataItem.id)
            .where(UserDataItem.owner_subject == PUBLIC_OWNER, *visible)
            .order_by(UserDataItem.id, UserDataVersion.version_no)
        )
        for item, version in (await session.execute(public)).all():
            remember(item, version, "public", True)
    if use is not None:
        checked = await assess(
            session,
            subject,
            app,
            [c for c, _, _ in seen.values() if c.shown and c.usable],
            use,
        )
        for identity, finding in checked.items():
            c, item, version = seen[identity]
            seen[identity] = replace(c, finding=finding), item, version
    return list(seen.values())


def _key_conditions(key: DescriptionKey) -> list:
    """一条描述在资料表上的条件（SDD 0049）：主体（不限主体的不筛）；类型（大类展开成
    它的细类）；版本形态；定期报告按报告期，其余按披露日落在披露时间窗里；事项任一
    对上；行业。"""
    conditions = [
        UserDataItem.doc_type.in_(types_of(key.doc_type)),
        UserDataItem.doc_edition == key.edition,
    ]
    if key.source_query is not None:
        conditions.append(
            UserDataItem.provenance["source_query"].astext == key.source_query
        )
    if key.subject is not None:
        conditions.append(UserDataItem.subject_code == key.subject)
    if key.period_end is not None:
        if is_periodic(key.doc_type):
            conditions += [
                UserDataItem.period_start == key.period_start,
                UserDataItem.period_end == key.period_end,
            ]
        else:
            stamp = case(
                (
                    UserDataItem.content_origin == "disclosure",
                    UserDataVersion.disclosed_on,
                ),
                else_=UserDataItem.disclosed_on,
            )
            conditions += [
                stamp >= key.period_start,
                stamp <= key.period_end,
            ]
    # 定期报告本身披露业绩；采集器按报告期取同一原件，不要求它另挂 results 标签。
    # 仅这一隐含事项可由报告类型满足，其余事项仍按原来的任一命中语义筛选。
    if key.topics and not (is_periodic(key.doc_type) and "results" in key.topics):
        conditions.append(UserDataItem.topics.has_any(array(list(key.topics))))
    if key.industry is not None:
        conditions.append(UserDataItem.industry == key.industry)
    return conditions
