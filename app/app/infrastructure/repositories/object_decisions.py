"""A submitted identifier and a second person's decision have separate receipts."""

from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_identities as i
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.external.standard_staff import check_staff, require_separation
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories import object_evidence as evidence
from app.infrastructure.repositories import object_matching
from app.infrastructure.repositories import object_scans as scans


async def receipt(db: AsyncSession, user: Principal, operation: UUID) -> i.Receipt:
    row = (
        await db.execute(
            text("""
       SELECT a.operation,a.domain,a.rule,a.action,a.recorded,
           e.candidate,e.revision,e.identity
       FROM graph_operation a LEFT JOIN graph_identity_event e USING(operation)
       WHERE a.operation=:op AND a.actor=:actor
    """),
            dict(op=operation, actor=user.subject),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    await access.assigned(db, user, row.domain, receipt=True)
    coverage = (
        await scans.coverage(db, row.domain, row.rule, operation)
        if row.action == "scan"
        else None
    )
    return i.Receipt(**row._mapping, coverage=coverage)


async def _check(
    db: AsyncSession, user: Principal, domain: str, cmd: i.Command, digest: str
) -> i.Receipt | None:
    grant = await access.assigned(db, user, domain, cmd.assignment)
    permitted = (
        grant.can_review
        if isinstance(cmd, i.Review)
        else grant.can_publish
        if isinstance(cmd, i.Withdraw)
        else grant.can_edit
    )
    if not permitted:
        raise ForbiddenError()
    previous = await db.scalar(
        text("""
        SELECT request FROM graph_operation WHERE operation=:op
        UNION ALL SELECT 'other' FROM graph_rule_event WHERE operation=:op
    """),
        dict(op=cmd.operation),
    )
    if not previous:
        return None
    if previous != digest:
        raise conflict("object_operation_changed", "Check the original operation")
    return await receipt(db, user, cmd.operation)


async def _log(
    db: AsyncSession,
    user: Principal,
    domain: str,
    rule: UUID,
    cmd: i.Command,
    digest: str,
    proof: Separation | None = None,
) -> None:
    await db.execute(
        text("""
        INSERT INTO graph_operation(operation,domain,rule,actor,assignment,
             action,reason,request,separation)
        VALUES(:op,:domain,:rule,:actor,:assignment,:action,:reason,:request,:proof)
    """),
        dict(
            op=cmd.operation,
            domain=domain,
            rule=rule,
            actor=user.subject,
            assignment=cmd.assignment,
            action=cmd.action,
            reason=cmd.reason,
            request=digest,
            proof=proof.model_dump_json() if proof else None,
        ),
    )


async def _current(
    db: AsyncSession, subject: str, domain: str, cmd: i.Choice
) -> i.Comparison:
    case = await evidence.comparison(db, domain, cmd.candidate, subject, lock=True)
    if case.revision != cmd.expected or case.digest != cmd.digest:
        raise conflict("object_identity_changed", "Compare the current evidence")
    if not case.active and not isinstance(cmd, i.Withdraw):
        raise conflict("object_rule_inactive", "Review the current rules")
    return case


async def _review(
    db: AsyncSession, user: Principal, cmd: i.Review, case: i.Comparison
) -> StandardCheck:
    if case.status != "submitted" or case.history[0].operation != cmd.proposal:
        raise conflict("object_identity_changed", "Review this submission again")
    people = tuple(
        await db.scalars(
            text("""
        SELECT DISTINCT a.actor FROM graph_identity_event e
          JOIN graph_operation a USING(operation)
        WHERE e.candidate=:candidate AND a.action='submit'
        ORDER BY a.actor
    """),
            dict(candidate=cmd.candidate),
        )
    )
    if user.subject in people or not 0 < len(people) <= 128:
        raise ForbiddenError()
    return StandardCheck(
        issuer=user.issuer,
        candidate=user.subject,
        participants=people,
        draft=cmd.proposal,
        version=cmd.expected,
        kind="graph",
        reference=cmd.operation,
        scope=fingerprint([case.digest, cmd.model_dump(mode="json")]),
        action="review",
    )


def _target(case: i.Comparison, proposal: i.Proposal) -> UUID | None:
    if not proposal.aligned(ZoneInfo(case.zone)):
        raise conflict("object_date_precision", "Align the term with the business zone")
    target = None
    if proposal.basis:
        target = next(
            (
                ref.identity
                for ref in case.references
                if ref.operation == proposal.basis
            ),
            None,
        )
        if target is None:
            raise conflict("object_target_changed", "Compare this identity again")
    if case.reliable and any(
        ref.reliable and ref.identity != target and proposal.overlaps(ref)
        for ref in case.references
    ):
        raise conflict(
            "object_identifier_conflict", "Resolve the overlapping identifier"
        )
    return target


async def _decide(
    db: AsyncSession,
    user: Principal,
    domain: str,
    cmd: i.Submit | i.Review | i.Withdraw,
    digest: str,
    proof: Separation | None,
) -> None:
    case = await _current(db, user.subject, domain, cmd)
    claim = None
    identity = None
    proposal = None
    if isinstance(cmd, i.Submit):
        if case.status not in ("pending", "returned", "linked"):
            raise conflict("object_identity_changed", "Compare this candidate again")
        claim = cmd.claim
        identity = _target(case, claim)
    elif isinstance(cmd, i.Review):
        if not proof:
            raise ForbiddenError()
        require_separation(await _review(db, user, cmd, case), proof)
        proposal = cmd.proposal
        if cmd.action == "approve":
            claim = case.history[0].claim
            if not claim:
                raise ForbiddenError()
            identity = _target(case, claim)
    elif case.status not in ("approved", "linked"):
        raise conflict(
            "object_identity_changed", "Only current evidence can be withdrawn"
        )
    await _log(db, user, domain, case.rule, cmd, digest, proof)
    if cmd.action == "approve" and not identity:
        identity = uuid4()
        await db.execute(
            text("""
           INSERT INTO graph_identity(id,domain,entity,created)
           VALUES(:identity,:domain,:entity,:operation)
        """),
            dict(
                identity=identity,
                domain=domain,
                entity=case.entity,
                operation=cmd.operation,
            ),
        )
    await db.execute(
        text("""
        INSERT INTO graph_identity_event
            (operation,candidate,revision,proposal,identity,authority,
             label,since,until,ending,precision)
        VALUES(:op,:candidate,:revision,:proposal,:identity,:basis,
             :label,:since,:until,:ending,:precision)
    """),
        dict(
            op=cmd.operation,
            candidate=cmd.candidate,
            revision=cmd.expected + 1,
            identity=identity,
            proposal=proposal,
            basis=claim.basis if claim else None,
            label=claim.label if claim else None,
            since=claim.since if claim else None,
            until=claim.until if claim else None,
            ending=claim.ending if claim else None,
            precision=claim.precision if claim else None,
        ),
    )
    if cmd.action in ("approve", "withdraw"):
        await object_matching.changed(db, cmd.operation)


async def decide(
    db: AsyncSession, user: Principal, domain: str, cmd: i.Command
) -> i.Receipt:
    digest = fingerprint([domain, user.subject, cmd.model_dump(mode="json")])
    proof = None
    if isinstance(cmd, i.Review):
        if prior := await _check(db, user, domain, cmd, digest):
            return prior
        case = await _current(db, user.subject, domain, cmd)
        check = await _review(db, user, cmd, case)
        await db.rollback()
        proof = await check_staff(check)
    await access.lock(db, domain, cmd.operation)
    if prior := await _check(db, user, domain, cmd, digest):
        return prior
    if isinstance(cmd, i.Scan):
        current = await scans.active(db, domain)
        if not current or current[0] != cmd.rule:
            raise conflict("object_rule_changed", "Check the published rule")
        preview, page = await scans.preview(db, domain, cmd.rule, lock=True)
        if not page or preview.digest != cmd.digest:
            raise conflict("object_impact_changed", "Preview current editions")
        await _log(db, user, domain, cmd.rule, cmd, digest)
        await scans.register(db, cmd, page)
    else:
        await _decide(db, user, domain, cmd, digest, proof)
    result = await receipt(db, user, cmd.operation)
    await db.commit()
    return result
