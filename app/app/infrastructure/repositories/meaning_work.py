"""One current preview and immutable proof for every governance operation."""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from pydantic import ValidationError as DataError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import (
    ForbiddenError,
    ServiceUnavailableError,
    ValidationError,
)
from app.domain import meaning_checks as rules
from app.domain import meaning_work as m
from app.domain.security import Principal
from app.domain.semantic_catalog import CatalogConflict, fingerprint
from app.infrastructure.external.standard_staff import check_staff, require_separation
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.meaning_desk import Workspace, stale, summary
from app.infrastructure.repositories.standard_references import usage
from app.infrastructure.semantic_foundation import approved_index

DOCUMENT = TypeAdapter(m.Document)
DECISIONS = ("approve", "return", "publish")
EVENTS = ("publish", "retire", "block")


async def proposal(work: Workspace, change: m.Change) -> m.Receipt | None:
    if not change.base:
        return None
    stopping = change.action in ("retire", "block")
    current = await work.read(change.base, current=not stopping)
    if stopping:
        # A pending amendment must not prevent withdrawal of a published version.
        latest = await work.db.scalar(
            text("""
             SELECT operation FROM semantic_action WHERE version=:version
             ORDER BY step DESC LIMIT 1
        """),
            dict(version=current.version),
        )
        if latest != change.base:
            raise stale()
    if current.operation != change.base or (current.batch, current.code) != (
        change.batch,
        change.code,
    ):
        raise stale()
    if change.action not in await work.actions(current):
        raise ForbiddenError()
    return current


async def inquiry(work: Workspace, user: Principal, change: m.Change) -> StandardCheck:
    head = await proposal(work, change)
    if not head:
        raise stale()
    rows = await work.db.scalars(
        text("""
         SELECT DISTINCT a.actor
           FROM semantic_action a JOIN semantic_revision v USING(version)
          WHERE v.term=:term AND a.action IN ('save','submit') ORDER BY a.actor
    """),
        dict(term=head.term),
    )
    participants = tuple(rows)
    if user.subject in participants or not participants or len(participants) > 128:
        raise ForbiddenError()
    # Use the submission that fixed the checks and examples for this revision.
    trial = head.base if head.action == "approve" else head.operation
    if not trial:
        raise stale()
    return StandardCheck(
        issuer=user.issuer,
        candidate=user.subject,
        participants=participants,
        draft=head.term,
        version=head.revision,
        kind="meaning",
        reference=trial,
        scope=fingerprint(change.model_dump(mode="json")),
        action="publish" if change.action == "publish" else "review",
    )


async def peers(
    work: Workspace,
    source: m.Source,
    document: m.Document,
    term: UUID | None,
    *,
    editing: bool,
) -> list[m.Summary]:
    rows = await work.db.execute(
        text("""
        WITH latest AS (
            SELECT DISTINCT ON (v.term) v.*,a.operation,a.action,a.created_at
              FROM semantic_revision v JOIN semantic_action a USING(version)
             WHERE v.context=:ctx AND v.term IS DISTINCT FROM :term
             ORDER BY v.term,v.revision DESC,a.step DESC
        )
        SELECT operation,term,version,revision,batch,code,kind,context,document,
               document->>'name' AS name,digest,action,created_at
          FROM latest
         WHERE names && CAST(:names AS text[]) OR (batch=:batch AND code=:code)
         ORDER BY term
    """),
        dict(
            ctx=source.context,
            term=term,
            names=document.labels(),
            batch=source.batch,
            code=source.code,
        ),
    )
    result = []
    key = rules.identity(document)
    for raw in rows.mappings():
        data = dict(raw)
        other = DOCUMENT.validate_python(data.pop("document"))
        item = m.Summary.model_validate(data)
        if (
            editing
            and item.action not in ("cancel", "retire", "block")
            and item.batch == source.batch
            and item.code == source.code
            and rules.identity(other) == key
        ):
            raise stale()
        result.append(item)
    return result


@dataclass(frozen=True)
class Checked:
    change: m.Change
    source: m.Source
    head: m.Receipt | None
    document: m.Document
    impact: m.Impact


async def inspect(
    work: Workspace,
    change: m.Change,
    proof: Separation | None,
) -> Checked:
    head = await proposal(work, change)
    source = (await work.sources(change))[0]
    access = work.scopes[source.context]
    origin = access.origin
    if change.action == "save" and not access.rights.draft:
        raise ForbiddenError()
    if head and head.context != source.context:
        raise ForbiddenError()
    doc = change.document or (head.document if head else None)
    if not doc or (head and doc.kind != head.kind):
        raise ValidationError()
    directory = await catalog(work.db, writing=True)
    term = head.term if head else None
    releases = await work.released(source.context)
    prior = next((r for r in releases if r.term == term), None)
    visible = rules.usable(releases)
    issues: list[m.Issue] = []
    if change.action in ("save", "submit", "approve", "publish"):
        try:
            await approved_index(work.db)
        except (CatalogConflict, DataError) as exc:
            raise ServiceUnavailableError(code="catalog_unavailable") from exc
        if doc.classification.revision != directory.revision:
            raise stale()
        if head:
            old = await work.db.scalar(
                text("""
                SELECT v.document FROM semantic_revision v
                  JOIN semantic_action a USING(version)
                 WHERE v.term=:term AND a.action='publish'
                 ORDER BY v.revision DESC LIMIT 1
            """),
                dict(term=head.term),
            )
            if old and not rules.same_question(DOCUMENT.validate_python(old), doc):
                raise ValidationError(
                    "New meaning needs a new identifier", "meaning_identity"
                )
        try:
            rules.check(doc, directory, visible)
        except LookupError as exc:
            raise stale() from exc
        except ValueError as exc:
            raise ValidationError(
                "Check scope or references", "meaning_invalid"
            ) from exc
        if any(
            r.term != term and rules.conflicting(doc, r.document)
            for r in visible.values()
        ):
            issues.append("conflict")
    refs = await work.db.scalars(
        text("""
        SELECT application||' / '||location FROM semantic_reference
         WHERE release_id=:release AND edition=:edition AND source=:source
           AND revision=:revision AND code=:code AND purpose=:purpose ORDER BY 1
    """),
        dict(
            release=origin.release_id,
            edition=origin.edition,
            source=origin.source,
            revision=origin.revision,
            code=source.code,
            purpose=origin.purpose,
        ),
    )
    sequence = await work.db.scalar(
        text("""
        SELECT coalesce(max(sequence),0) FROM semantic_publication WHERE context=:ctx
    """),
        dict(ctx=source.context),
    )
    relevant = (
        head.version
        if head and change.action in ("retire", "block")
        else prior.version
        if prior
        else None
    )
    uses = await usage(
        work.db, work.user, source.context, [relevant] if relevant else []
    )
    affected, stamp = uses.get(relevant, (None, None)) if relevant else (None, None)
    impact = m.Impact(
        usage=affected,
        usage_digest=stamp,
        current=prior.version if prior else None,
        dependencies=[summary(visible[k]) for k in doc.dependencies() if k in visible],
        similar=await peers(work, source, doc, term, editing=change.action == "save"),
        affected=[summary(r) for r in rules.affected(releases, term)],
        references=list(refs),
        sequence=sequence or 0,
        clearance=fingerprint([proof.request, proof.revisions]) if proof else None,
        checked=proof.checked_at if proof else None,
        issues=issues,
        digest="0" * 64,
    )
    if head and change.action in ("approve", "publish"):
        if impact.evidence() != head.impact.evidence():
            issues.append("review")
    digest = fingerprint(
        [
            work.user.subject,
            origin.permission,
            source.digest,
            change.model_dump(mode="json"),
            impact.evidence(),
            impact.clearance,
            impact.sequence,
            issues,
        ]
    )
    return Checked(
        change,
        source,
        head,
        doc,
        impact.model_copy(update=dict(issues=issues, digest=digest)),
    )


async def receipt(
    work: Workspace,
    command: m.Confirm,
    digest: str,
) -> m.Receipt | None:
    row = (
        await work.db.execute(
            text("""
        SELECT request_digest,actor,mandate FROM semantic_action WHERE operation=:op
    """),
            dict(op=command.operation),
        )
    ).one_or_none()
    if not row:
        return None
    if row.actor != work.user.subject or row.request_digest != digest:
        raise stale()
    result = await work.read(command.operation)
    access = work.scopes[result.context]
    rights = access.rights
    if access.mandate != row.mandate or not (
        rights.publish
        if result.action in EVENTS
        else rights.review or (rights.publish and result.action == "return")
        if result.action in DECISIONS
        else rights.draft
    ):
        raise ForbiddenError()
    return result


async def save(
    work: Workspace,
    command: m.Confirm,
    checked: Checked,
    digest: str,
) -> m.Receipt:
    head, source, doc, impact = (
        checked.head,
        checked.source,
        checked.document,
        checked.impact,
    )
    change = command.change
    op = command.operation
    access = work.scopes[source.context]
    if impact.digest != command.preview or (
        impact.issues and change.action in ("approve", "publish")
    ):
        raise stale()
    if change.action == "save":
        version = op
        term = head.term if head else uuid4()
        number = head.revision + 1 if head else 1
        content = fingerprint(
            [
                str(term),
                number,
                source.digest,
                source.context,
                doc.model_dump(mode="json"),
            ]
        )
        await work.db.execute(
            text("""
            INSERT INTO semantic_revision(version,term,revision,batch,code,
                context,kind,document,digest,names,dependencies)
            VALUES(:version,:term,:num,:batch,:code,:ctx,:kind,
              CAST(:doc AS jsonb),:digest,:names,:refs)
        """),
            dict(
                version=version,
                term=term,
                num=number,
                batch=source.batch,
                code=source.code,
                ctx=source.context,
                kind=doc.kind,
                doc=doc.model_dump_json(),
                digest=content,
                names=doc.labels(),
                refs=list(doc.dependencies()),
            ),
        )
    elif head:
        version = head.version
    else:
        raise stale()
    await work.db.execute(
        text("""
        INSERT INTO semantic_action(operation,version,base,actor,mandate,
            action,reason,request_digest,preview)
        VALUES(:op,:version,:base,:actor,:mandate,:action,:reason,:digest,
            CAST(:preview AS jsonb))
    """),
        dict(
            op=op,
            version=version,
            base=change.base,
            actor=work.user.subject,
            mandate=access.mandate,
            action=change.action,
            reason=change.reason,
            digest=digest,
            preview=impact.model_dump_json(exclude={"usage"}),
        ),
    )
    if head and change.action in EVENTS:
        sequence = impact.sequence + 1
        manifest = dict(
            provider="knowbase",
            event=str(op),
            context=source.context,
            sequence=sequence,
            action=change.action,
            term=str(head.term),
            revision=head.revision,
            version=str(version),
            digest=head.digest,
            source=source.digest,
            policy="meaning-1",
            classification=doc.classification.revision,
            dependencies=[(str(d.version), d.digest) for d in impact.dependencies],
            affected=[str(d.version) for d in impact.affected],
        )
        await work.db.execute(
            text("""
            INSERT INTO semantic_publication(event,context,sequence,manifest,digest)
            VALUES(:op,:ctx,:seq,CAST(:manifest AS jsonb),:digest)
        """),
            dict(
                op=op,
                ctx=source.context,
                seq=sequence,
                manifest=json.dumps(manifest),
                digest=fingerprint(manifest),
            ),
        )
    result = await work.read(op)
    if access.mandate and not await work.db.scalar(
        text("""
        SELECT valid_until>clock_timestamp() AND withdrawn_at IS NULL
        FROM semantic_mandate WHERE id=:id
    """),
        dict(id=access.mandate),
    ):
        raise ForbiddenError()
    await work.db.commit()
    return result


async def clearance(
    work: Workspace, user: Principal, change: m.Change
) -> Separation | None:
    if change.action not in DECISIONS:
        return None
    check = await inquiry(work, user, change)
    await work.db.rollback()
    return await check_staff(check)


async def preview(db: AsyncSession, user: Principal, change: m.Change) -> m.Impact:
    work = await Workspace.open(db, user)
    proof = await clearance(work, user, change)
    if proof:
        work = await Workspace.open(db, user)
        require_separation(await inquiry(work, user, change), proof)
    return (await inspect(work, change, proof)).impact


async def decide(db: AsyncSession, user: Principal, command: m.Confirm) -> m.Receipt:
    digest = fingerprint(command.model_dump(mode="json"))
    work = await Workspace.open(db, user, write=True)
    if saved := await receipt(work, command, digest):
        return saved
    proof = await clearance(work, user, command.change)
    if proof:
        work = await Workspace.open(db, user, write=True)
        if saved := await receipt(work, command, digest):
            return saved
        require_separation(await inquiry(work, user, command.change), proof)
    checked = await inspect(work, command.change, proof)
    return await save(work, command, checked, digest)
