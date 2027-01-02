"""One customer's evidence decisions. No background write or public projection."""

import json
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain import personal_objects as p
from app.domain.object_identities import Term
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict, refused
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories import personal_relations as relations
from app.infrastructure.repositories import personal_sources as sources
from app.infrastructure.repositories.library_search import lock_materials, page_window
from app.infrastructure.repositories.object_evidence import identify
from app.infrastructure.repositories.organization_source import lock_person

_LIMIT = 20


class Event(p.Receipt):
    edition: UUID
    reason: str | None
    proof: str
    manual: bool
    authority: UUID | None
    identity: UUID | None
    domain: str | None
    role: p.Role | None
    term: Term | None
    subject: UUID | None
    origin: UUID | None
    predicate: str | None
    rule: UUID | None
    connection: p.Connection | None = None


async def current(
    db: AsyncSession, owner: str, editions: list[UUID]
) -> dict[UUID, Event]:
    rows = await db.execute(
        text("""
        SELECT DISTINCT ON(candidate) operation,candidate,revision,action,
               recorded,edition,
               proof,reason,manual,authority,identity,domain,role,term,
               subject,origin,predicate,rule
          FROM graph_personal_event
         WHERE owner=:owner AND edition=ANY(CAST(:ids AS uuid[]))
         ORDER BY candidate,revision DESC
    """),
        dict(owner=owner, ids=editions),
    )
    return {
        row.candidate: Event.model_validate(row, from_attributes=True) for row in rows
    }


def _entry(
    sheet: p.Sheet,
    key: UUID,
    clue: p.Clue,
    automatic: bool,
    event: Event | None,
    catalog: dict[UUID, sources.Name],
    *,
    stale: bool = False,
) -> p.Entry:
    proof = fingerprint([sheet.digest, clue.model_dump(mode="json")])
    state: p.State = "automatic" if automatic else "pending"
    target = clue.suggestion if automatic else None
    role: p.Role | None = "about" if automatic else None
    term = clue.term if automatic else None
    if event:
        target = role = term = None
        if event.action == "unlink":
            state = "removed"
        elif stale or event.proof != proof:
            state = "changed"
        elif event.action == "connect":
            if event.connection and event.authority:
                target, term = catalog[event.authority].obj, event.term
                state = "linked"
            else:
                state = "changed"
        elif event.authority:
            item = catalog.get(event.authority)
            if item and (item.obj.domain, item.obj.identity) == (
                event.domain,
                event.identity,
            ):
                state = "linked"
                target, role, term = item.obj, event.role, event.term
            else:
                state = "changed"
        else:
            state = "excluded" if event.action == "exclude" else "pending"
    return p.Entry(
        connection=event.connection if event and state == "linked" else None,
        reason=event.reason
        if event and not stale and event.proof == proof and state != "changed"
        else None,
        sheet=sheet,
        candidate=key,
        clue=clue,
        digest=proof,
        revision=event.revision if event else 0,
        state=state,
        target=target,
        role=role,
        term=term,
        last=p.Receipt.model_validate(event, from_attributes=True) if event else None,
    )


def _title(sheet: p.Sheet) -> p.Clue:
    return p.Clue(
        field="title",
        value=sheet.title,
        period_start=None,
        period_end=None,
        rule=None,
        suggestion=None,
        term=None,
    )


def _entries(
    file: sources.File,
    owner: str,
    hint: sources.Hint,
    events: dict[UUID, Event],
    catalog: dict[UUID, sources.Name],
) -> list[p.Entry]:
    window = hint.window
    hit, _ = (
        identify([n.source for n in hint.matches if n.source], window)
        if hint.reliable
        else (None, False)
    )
    term = None
    if window:
        term = Term(
            since=window[0],
            until=window[1],
            ending="known",
            precision="instant"
            if window[1] - window[0] == timedelta(microseconds=1)
            else "day",
        )
    choices: dict[UUID | None, p.Object | None] = {}
    for n in hint.matches:
        if hit and n.obj.identity != hit:
            continue
        if (
            n.obj.identity not in choices
            or n.source
            and n.source.reliable
            and window
            and n.source.covers(window)
        ):
            choices[n.obj.identity] = n.obj
    result = []
    for identity, suggestion in (choices or {None: None}).items():
        clue = p.Clue(
            citation=hint.citation,
            field=hint.field,
            value=hint.value,
            period_start=file.start,
            period_end=file.end,
            rule=hint.rule,
            suggestion=suggestion,
            term=term,
        )
        key = uuid5(
            NAMESPACE_URL,
            fingerprint(
                [
                    owner,
                    str(file.sheet.edition),
                    hint.field,
                    hint.value,
                    str(hint.rule),
                    str(identity),
                    *(
                        [hint.citation.pair.left, hint.citation.pair.right]
                        if hint.citation and hint.citation.pair
                        else []
                    ),
                    *(
                        [str(hint.citation.work), hint.citation.position]
                        if hint.citation
                        else []
                    ),
                ]
            ),
        )
        result.append(
            _entry(
                file.sheet, key, clue, hit is not None, events.pop(key, None), catalog
            )
        )
    return result


async def view(
    db: AsyncSession,
    owner: str,
    rules: dict[str, sources.Rule],
    pin: p.Pin | None,
    *,
    at: datetime | None = None,
    lock: bool = False,
) -> tuple[p.Sheet | None, list[p.Entry]]:
    files = await sources.files(db, owner, pin)
    events = await current(db, owner, list(files))
    quotes = await sources.suggestions(db, owner, set(files), lock=lock)
    wanted = {e.authority for e in events.values() if e.authority}
    wanted.update(e.origin for e in events.values() if e.origin)
    values = {f.subject for f in files.values() if f.subject}
    values.update(
        s.value
        for suggestions in quotes.values()
        for s in suggestions.values()
        if not s.citation.pair
    )
    for file in files.values():
        if file.original:
            for rule in rules.values():
                values.update(
                    value for _, value in sources.match(rule.rule, file.original)
                )
    catalog = (
        await sources.names(db, owner, rules, values, wanted, quotes=quotes, lock=lock)
        if wanted or values
        else {}
    )
    for key, event in events.items():
        if event.action == "connect":
            assert event.domain and event.rule and event.predicate
            assert event.origin and event.subject and event.authority and event.identity
            edge = await relations.visible(
                db,
                rules,
                catalog,
                event.domain,
                event.rule,
                event.predicate,
                event.origin,
                event.subject,
                event.authority,
                event.identity,
            )
            events[key] = event.model_copy(update={"connection": edge})
    names = sorted(catalog.values(), key=lambda n: n.obj.authority)
    entries: list[p.Entry] = []
    for file in files.values():
        for hint in sources.hints(file, rules, names, quotes[file.sheet.edition]):
            entries.extend(_entries(file, owner, hint, events, catalog))
    for event in events.values():
        # An unavailable hint can still be unlinked. Its receipt survives,
        # but the title of the sheet is not new evidence for that hint.
        if not event.manual and event.action == "unlink":
            continue
        sheet = files[event.edition].sheet
        entries.append(
            _entry(
                sheet,
                event.candidate,
                _title(sheet),
                False,
                event,
                catalog,
                stale=not event.manual,
            )
        )
    if at:

        def effective(term: Term) -> bool:
            return (
                term.ending != "unknown"
                and term.since <= at
                and (not term.until or at < term.until)
            )

        entries = [
            r
            for r in entries
            if r.term
            and effective(r.term)
            and all(
                not n or not n.term or effective(n.term)
                for n in (r.target, r.connection.origin if r.connection else None)
            )
        ]
    entries = await relations.conflicts(db, entries, at)
    if not pin:
        return None, entries
    current_sheet = next(
        f.sheet
        for f in files.values()
        if (f.sheet.material, f.sheet.version) == (pin.material, pin.version)
    )
    return current_sheet, [
        e for e in entries if e.sheet.edition == current_sheet.edition
    ]


async def board(
    db: AsyncSession,
    owner: str,
    public: bool,
    pin: p.Pin | None,
    pending: bool,
    identity: UUID | None,
    at: datetime | None,
    cursor: str | None,
    work: UUID | None,
    position: int | None,
    candidate: UUID | None,
    revision: int | None,
) -> p.Page:
    sheet, rows = await view(db, owner, await sources.policies(db, public), pin, at=at)
    if candidate:
        rows = [
            r
            for r in rows
            if r.candidate == candidate
            and r.revision == revision
            and r.connection
            and r.state == "linked"
        ]
    if work:
        rows = [
            r
            for r in rows
            if r.clue.citation
            and (r.clue.citation.work, r.clue.citation.position) == (work, position)
        ]
        if not rows:
            raise NotFoundError()
    items = [
        r
        for r in rows
        if (not pending or r.state in ("pending", "changed", "conflict"))
        and (
            not identity
            or r.target
            and r.target.identity == identity
            or r.connection
            and r.connection.origin.identity == identity
        )
    ]
    if candidate and not items:
        raise NotFoundError()
    items.sort(key=lambda r: (-r.sheet.updated.timestamp(), r.candidate))
    offset, more = page_window(
        [
            owner,
            str(pin),
            pending,
            str(identity),
            str(at),
            str(work),
            position,
            [(str(r.candidate), r.revision, r.state, r.digest) for r in items],
        ],
        len(items),
        _LIMIT,
        cursor,
    )
    return p.Page(sheet=sheet, items=items[offset : offset + _LIMIT], next_cursor=more)


async def options(
    db: AsyncSession,
    owner: str,
    public: bool,
    q: str,
    cursor: str | None,
    rule: UUID | None,
    predicate: str | None,
    side: str | None,
) -> p.Options:
    rules = await sources.policies(db, public)
    active = {domain: r for domain, r in rules.items() if r.active}
    required = None
    if rule or predicate or side:
        domain = next((d for d, r in active.items() if r.operation == rule), None)
        if not domain or not predicate or not side:
            raise NotFoundError()
        config = active[domain].rule
        edge = relations.kinds(domain, active[domain].operation, config).get(predicate)
        if not edge:
            raise NotFoundError()
        required = (domain, config, edge.source if side == "source" else edge.target)
        active = {domain: active[domain]}
    found = await sources.names(db, owner, active, set(), set(), q=q)
    if required:
        domain, config, entity = required
        found = {
            k: n
            for k, n in found.items()
            if relations.entity(n.obj, domain, config) == entity
        }
    items = sorted(
        (v.obj for v in found.values()),
        key=lambda i: (i.identifier != q, i.label, i.identity, i.authority),
    )
    start, more = page_window(
        [owner, q, str(rule), predicate, side, [str(i.authority) for i in items]],
        len(items),
        _LIMIT,
        cursor,
    )
    return p.Options(items=items[start : start + _LIMIT], next_cursor=more)


async def receipt(db: AsyncSession, owner: str, operation: UUID) -> p.Receipt:
    row = (
        await db.execute(
            text("""
        SELECT operation,candidate,action,revision,recorded
          FROM graph_personal_event WHERE owner=:owner AND operation=:op
    """),
            dict(owner=owner, op=operation),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    return p.Receipt.model_validate(row, from_attributes=True)


def _verify(cmd: p.Command, sheet: p.Sheet, entry: p.Entry | None) -> None:
    if cmd.candidate:
        if not entry or (entry.revision, entry.digest) != (cmd.expected, cmd.digest):
            raise conflict(
                "evidence_changed", "Review the current evidence and personal revision"
            )
        if (
            entry.state == "changed"
            and cmd.action != "unlink"
            or cmd.action == "unlink"
            and entry.state not in ("linked", "automatic", "changed", "conflict")
            or cmd.action in ("defer", "exclude")
            and entry.state != "pending"
        ):
            raise conflict("personal_state", "Check the current decision")
        if not isinstance(cmd, p.Mark) and isinstance(cmd, p.Connect) != (
            entry.clue.field == "relation"
        ):
            raise refused("personal_kind", "Use the decision for this kind of evidence")
        if entry.clue.citation and not cmd.reason:
            raise refused("reason_required", "Explain the decision on this suggestion")
    elif cmd.expected or cmd.digest != sheet.digest:
        raise conflict("evidence_changed", "Review the current edition")


async def decide(
    db: AsyncSession, owner: str, public: bool, cmd: p.Command
) -> p.Receipt:
    request = fingerprint(["personal", owner, cmd.model_dump(mode="json")])
    await access.lock(db, "personal:" + owner, cmd.operation)
    if await access.seen(db, cmd.operation, request):
        return await receipt(db, owner, cmd.operation)
    scope = (
        cmd.domain
        if isinstance(cmd, p.Connect)
        else cmd.target.domain
        if isinstance(cmd, p.Link)
        else None
    )
    if scope:
        await access.lock(db, scope, cmd.operation)
    rules = await sources.policies(db, public)
    await lock_person(db, owner)
    if not await lock_materials(db, owner, [(cmd.material, cmd.version)]):
        raise NotFoundError()
    pin = p.Pin(material=cmd.material, version=cmd.version)
    sheet, entries = await view(db, owner, rules, pin, lock=True)
    assert sheet
    entry = next((r for r in entries if r.candidate == cmd.candidate), None)
    _verify(cmd, sheet, entry)
    identity = authority = domain = None
    edge = cmd if isinstance(cmd, p.Connect) else None
    if edge:
        await relations.check(db, owner, rules, edge)
        identity, authority, domain = (
            edge.target.identity,
            edge.target.authority,
            edge.domain,
        )
    elif isinstance(cmd, p.Link):
        target = cmd.target
        domain = target.domain
        if domain and (domain not in rules or not rules[domain].active):
            raise NotFoundError()
        found = await sources.names(
            db, owner, rules, set(), {target.authority}, lock=True
        )
        current_target = found.get(target.authority)
        if not current_target or (
            current_target.obj.identity,
            current_target.obj.domain,
        ) != (target.identity, domain):
            raise NotFoundError()
        identity, authority = target.identity, target.authority
        if current_target.obj.term and not current_target.obj.term.overlaps(cmd.term):
            raise conflict("personal_period", "Check the identity's effective period")
        if any(
            e.candidate != cmd.candidate
            and e.target
            and e.target.identity == identity
            and e.term == cmd.term
            and e.role == cmd.role
            for e in entries
        ):
            raise conflict("personal_duplicate", "Check the existing link")
    elif isinstance(cmd, p.Create):
        # Both kinds of endpoint share the reverse lookup by stable ID.
        if await db.scalar(
            text("SELECT 1 FROM graph_identity WHERE id=:key"),
            {"key": cmd.operation},
        ):
            raise conflict("object_operation_changed", "Check the original operation")
        identity = authority = cmd.operation
    if isinstance(cmd, p.Attach):
        zone = ZoneInfo(rules[domain].rule.zone if domain else "UTC")
        if not cmd.term.aligned(zone):
            raise conflict("personal_period", "Review the precision and time zone")
    proof = (
        entry.digest
        if entry
        else fingerprint([sheet.digest, _title(sheet).model_dump(mode="json")])
    )
    quote = entry.clue.citation if entry else None
    await db.execute(
        text("""
        INSERT INTO graph_personal_event
            (operation,owner,edition,candidate,revision,action,
                request,proof,manual,identity,authority,domain,label,entity,
                role,term,work,position,suggestion,reason,
                subject,origin,rule,predicate)
        VALUES (:op,:owner,:edition,:candidate,:revision,:action,:req,:proof,
                COALESCE((SELECT manual FROM graph_personal_event
                       WHERE owner=:owner AND candidate=:candidate AND revision=1),
                       :manual),:identity,
                :authority,:domain,:label,:entity,:role,CAST(:term AS jsonb),
                :work,:position,:suggestion,:reason,:subject,:origin,:rule,:predicate)
    """),
        dict(
            op=cmd.operation,
            owner=owner,
            edition=sheet.edition,
            candidate=cmd.candidate or cmd.operation,
            revision=cmd.expected + 1,
            action=cmd.action,
            req=request,
            subject=edge.source.identity if edge else None,
            origin=edge.source.authority if edge else None,
            rule=edge.rule if edge else None,
            predicate=edge.predicate if edge else None,
            work=quote.work if quote else None,
            position=quote.position if quote else None,
            suggestion=sources.stamp(entry.clue.value, quote)
            if entry and quote
            else None,
            reason=cmd.reason,
            proof=proof,
            manual=cmd.candidate is None,
            identity=identity,
            authority=authority,
            domain=domain,
            label=cmd.label if isinstance(cmd, p.Create) else None,
            entity=cmd.entity if isinstance(cmd, p.Create) else None,
            role=cmd.role if isinstance(cmd, p.Attach) else None,
            term=json.dumps(cmd.term.model_dump(mode="json"))
            if isinstance(cmd, (p.Attach, p.Connect))
            else None,
        ),
    )
    result = await receipt(db, owner, cmd.operation)
    await db.commit()
    return result
