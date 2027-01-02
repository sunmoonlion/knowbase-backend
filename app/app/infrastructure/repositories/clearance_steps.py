"""Claim durable steps. Once a DELETE might have left, only observe that object."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.dto import disposal as m
from app.application.ports.knowledge_provider import (
    ProviderError,
    ProviderProtocolError,
)
from app.application.ports.user_data import UserObjects
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import UserDataError
from app.infrastructure.repositories import (
    clearance,
    clearance_index,
    clearance_local,
    staging_cleanup,
)
from app.infrastructure.repositories.disposal_actions import Actions
from app.infrastructure.repositories.disposal_inventory import inventory

Sessions = async_sessionmaker[AsyncSession]
_RECHECK = timedelta(minutes=2)


@dataclass(frozen=True)
class Job:
    operation: UUID
    record: UUID
    edition: UUID
    part: m.Part
    source: UUID
    state: m.StepState
    attempt: UUID | None
    tag: str | None
    subject: str
    item: UUID
    version: int
    key: str
    digest: str
    attempts: int
    special: bool
    revision: int
    deadline: datetime | None

    def lapsed(self, at: datetime) -> bool:
        return self.special and (self.deadline is None or at >= self.deadline)


# The last execution (including a renewal) controls new work. A previously
# issued copy check remains identified by the original request.
CURRENT_APPROVAL = """
   LEFT JOIN disposal_action approval ON approval.record=c.id
     AND approval.revision=c.revision
     AND approval.kind IN ('execute','resume') AND approval.duty='knowbase.erase'
"""
DEADLINE = "CAST(approval.evidence->'mandate'->>'until' AS timestamptz)"

_SELECT = f"""
 SELECT s.operation,s.record,s.edition,s.part,s.source,s.state,s.attempt,s.tag,
        c.subject,c.item_id AS item,t.version_no AS version,t.object_key AS key,
        t.digest,s.attempts,c.kind='special' AS special,c.revision,
        {DEADLINE} AS deadline
   FROM disposal_step s JOIN disposal_case c ON c.id=s.record
   JOIN disposal_target t USING(record,edition)
   {CURRENT_APPROVAL}
"""


async def mark(
    db: AsyncSession,
    job: Job,
    state: m.StepState,
    finding: str,
    at: datetime,
    *,
    tag: str | None = None,
    due: datetime | None = None,
) -> None:
    issuing = state == "executing"
    attempt = uuid4() if issuing else job.attempt
    args = dict(
        op=job.operation,
        state=state,
        at=at,
        attempt=attempt,
        count=job.attempts + int(issuing),
        tag=tag or job.tag,
        due=due,
        reason=finding,
    )
    await db.execute(
        text("""
        UPDATE disposal_step SET state=:state,updated=:at,attempt=:attempt,
           attempts=:count,tag=:tag,due=:due WHERE operation=:op
    """),
        args,
    )
    await db.execute(
        text("""
        INSERT INTO disposal_step_event(operation,attempt,state,finding,at)
          VALUES(:op,:attempt,:state,:reason,:at)
    """),
        args,
    )
    if state == "cleared" and job.part == "original":
        await clearance_local.retire_current(db, job.item, job.version, at)
    if state in {"cleared", "released", "retained"}:
        await finish(db, job, at)


async def finish(db: AsyncSession, job: Job, at: datetime) -> None:
    if await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM disposal_step WHERE record=:key
          AND state NOT IN ('cleared','released','retained'))
    """),
        dict(key=job.record),
    ):
        return
    row = (
        await db.execute(
            text("""
        SELECT revision FROM disposal_case WHERE id=:key AND state='clearing'
         FOR UPDATE
    """),
            dict(key=job.record),
        )
    ).one_or_none()
    if not row:
        return
    retained = await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM disposal_step WHERE record=:key
         AND state='retained')
    """),
        dict(key=job.record),
    )
    remaining = await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM user_data_version v WHERE v.item_id=:item
          AND NOT EXISTS(SELECT FROM retiring_edition e
               WHERE e.edition=v.id AND e.state='cleared'))
    """),
        dict(item=job.item),
    )
    if not remaining:
        await clearance_local.remove_description(db, job.item, at)
    await Actions(db, "knowbase", "worker").record(
        job.record,
        uuid4(),
        row.revision,
        "settle",
        "retained" if retained else "cleared",
        at,
        fingerprint([str(job.record), row.revision, "settle"]),
        {},
    )


async def lock_supply(db: AsyncSession, operation: UUID) -> Job | None:
    row = (
        (
            await db.execute(
                text(
                    _SELECT
                    + """
       WHERE s.operation=:op AND s.part='supply' FOR UPDATE OF c,s
    """
                ),
                dict(op=operation),
            )
        )
        .mappings()
        .one_or_none()
    )
    return Job(**row) if row else None


async def pick(db: AsyncSession, at: datetime) -> Job | None:
    row = (
        (
            await db.execute(
                text(
                    _SELECT
                    + f"""
        WHERE (c.kind='special' AND c.state='clearing'
            AND s.state IN ('waiting','failed')
            AND ({DEADLINE} IS NULL OR {DEADLINE}<=:current))
           OR ((c.state IN ('clearing','stopped') OR
                 (c.kind='special' AND s.state IN ('executing','unknown')))
            AND s.due<=:at
          AND s.part<>'supply'
          AND NOT EXISTS(SELECT FROM disposal_step copy WHERE copy.record=s.record
            AND copy.edition=s.edition AND copy.part='supply'
            AND copy.state NOT IN ('cleared','retained'))
          AND (s.part='original' OR EXISTS(
           SELECT FROM disposal_step original WHERE original.record=s.record
            AND original.edition=s.edition AND original.part='original'
            AND original.state IN ('cleared','retained'))))
        ORDER BY s.due,s.record,t.version_no,s.part
        LIMIT 1 FOR UPDATE OF c,s SKIP LOCKED
    """
                ),
                dict(at=at, current=max(at, datetime.now(UTC))),
            )
        )
        .mappings()
        .first()
    )
    return Job(**row) if row else None


async def identify(db: AsyncSession, job: Job, objects: UserObjects) -> str | None:
    if job.part == "index":
        return await clearance_index.check(db, job.source, job.edition, job.tag)
    return await objects.identify(job.key, job.digest)


async def expired(db: AsyncSession, job: Job, at: datetime) -> bool:
    current = max(at, datetime.now(UTC))
    if not job.lapsed(current):
        return False
    await clearance.hold(
        Actions(db, "knowbase", "worker"),
        job.record,
        uuid4(),
        job.revision,
        "expired",
        fingerprint([str(job.record), job.revision, "expired"]),
        job.edition,
        {"reason": "approval_expired"},
        current,
    )
    return True


async def prepare(
    db: AsyncSession, job: Job, objects: UserObjects, at: datetime
) -> str | None:
    if job.state in {"executing", "unknown"}:
        await observe(db, job, objects, at)
        return None
    if await expired(db, job, at):
        return None
    scope = await inventory(
        db, job.item, at, lock=True, include_retiring=True, current=job.record
    )
    plan = clearance.plan(scope, job.record, 0)
    entry = next(v for v in plan.versions if v.version == job.version)
    version = next(v for v in scope.versions if v.id == job.edition)
    if (version.object_key, version.sha256) != (job.key, job.digest) or (
        entry.effect != "erase" and job.part != "relations"
    ):
        await mark(db, job, "failed", "dependency_changed", at)
        return None
    if job.part == "cache":
        try:
            if not await staging_cleanup.temporary_absent(
                db, objects, job.item, job.version, job.key
            ):
                await mark(
                    db, job, "waiting", "temporary_objects", at, due=at + _RECHECK
                )
                return None
        except (UserDataError, TimeoutError):
            await mark(db, job, "failed", "temporary_unverified", at, due=at + _RECHECK)
            return None
    if job.part not in ("original", "index"):
        if await expired(db, job, at):
            return None
        await clearance_local.apply(
            db, job.part, job.edition, job.subject, at, job.operation
        )
        await mark(
            db, job, "released" if job.part == "relations" else "cleared", "local", at
        )
        return None
    if job.part == "original" and await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM user_data_version WHERE object_key=:key AND id<>:v)
    """),
        dict(key=job.key, v=job.edition),
    ):
        await mark(db, job, "failed", "shared_object", at)
        return None
    try:
        if job.part == "original":
            await clearance_index.verify_all(db, job.record, job.edition)
        tag = await identify(db, job, objects)
    except (UserDataError, TimeoutError, ProviderError) as exc:
        changed = isinstance(exc, ProviderProtocolError) or (
            isinstance(exc, UserDataError) and exc.code == "object_changed"
        )
        await mark(
            db,
            job,
            "failed",
            "changed" if changed else "unavailable",
            at,
            due=None if changed else at + _RECHECK,
        )
        return None
    if not tag:
        await mark(db, job, "unknown", "missing_before_start", at)
        return None
    if await expired(db, job, at):
        return None
    await mark(db, job, "executing", "intent", at, tag=tag, due=at + _RECHECK)
    return tag


async def observe(
    db: AsyncSession, job: Job, objects: UserObjects, at: datetime
) -> None:
    if not job.attempt or not job.tag:
        return
    try:
        tag = await identify(db, job, objects)
    except (UserDataError, TimeoutError, ProviderError) as exc:
        changed = isinstance(exc, ProviderProtocolError) or (
            isinstance(exc, UserDataError) and exc.code == "object_changed"
        )
        await mark(
            db,
            job,
            "unknown",
            "changed" if changed else "unavailable",
            at,
            due=None if changed else at + _RECHECK,
        )
    else:
        if tag is None:
            await mark(db, job, "cleared", "absence_verified", at)
        else:
            await mark(db, job, "unknown", "still_present", at, due=at + _RECHECK)


class _ExpiredBeforeSend(Exception):
    """The intent was saved, but no external write has been made."""


async def dispatch(
    sessions: Sessions, job: Job, objects: UserObjects, tag: str, at: datetime
) -> None:
    def authorize() -> None:
        if job.lapsed(max(at, datetime.now(UTC))):
            raise _ExpiredBeforeSend

    uncertain = unsent = False
    try:
        if job.part == "index":
            async with sessions() as snapshot:
                await clearance_index.check(
                    snapshot, job.source, job.edition, tag, before_erase=authorize
                )
        else:
            authorize()
            await objects.erase(job.key, tag)
    except _ExpiredBeforeSend:
        unsent = True
    except (UserDataError, TimeoutError, ProviderError):
        uncertain = True
    async with sessions() as db, db.begin():
        row = (
            (
                await db.execute(
                    text(
                        _SELECT
                        + """
            WHERE s.operation=:op AND s.state='executing' AND s.tag=:tag
              AND s.attempts=:attempts FOR UPDATE OF c,s
        """
                    ),
                    dict(op=job.operation, tag=tag, attempts=job.attempts + 1),
                )
            )
            .mappings()
            .first()
        )
        if row:
            issued = Job(**row)
            if unsent:
                now = max(at, datetime.now(UTC))
                await mark(db, issued, "waiting", "approval_expired", now, due=now)
                if issued.revision == job.revision:
                    await expired(db, issued, now)
            elif uncertain:
                await mark(
                    db, issued, "unknown", "no_confirmation", at, due=at + _RECHECK
                )
            else:
                await observe(db, issued, objects, at)


async def advance(
    sessions: Sessions, objects: UserObjects, at: datetime, limit: int = 64
) -> int:
    count = 0
    for _ in range(limit):
        async with sessions() as db, db.begin():
            job = await pick(db, at)
            if not job:
                break
            tag = await prepare(db, job, objects, at)
        if tag:
            await dispatch(sessions, job, objects, tag, at)
        count += 1
    return count
