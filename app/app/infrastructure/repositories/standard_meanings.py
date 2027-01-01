"""Statement uses only released, public account definitions for this purpose."""

from uuid import UUID

from sqlalchemy import String, Uuid, column, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from app.domain import meaning_work as m
from app.domain.meaning_checks import usable
from app.domain.semantic_catalog import fingerprint
from app.domain.semantic_index import EDITION, INDEX_PIN, RELEASE, SOURCE_PIN
from app.domain.standard_rule import Rule
from app.domain.standard_trial import Draft, Edit
from app.domain.statement_mapping import ACCOUNTS, RULE
from app.domain.statement_meaning import Citation, Trace, definition
from app.domain.user_data import conflict
from app.infrastructure.repositories.meaning_releases import released

CONTEXT = fingerprint(
    ["public", ACCOUNTS.source, ACCOUNTS.revision, "fact_standardization"]
)


async def active(db: AsyncSession) -> dict[UUID, m.Snapshot]:
    rows = await released(db, CONTEXT)
    if not rows:
        return {}
    codes = set(
        await db.scalars(
            text("""
        SELECT u.code FROM semantic_use u JOIN semantic_source s USING(source,revision)
        JOIN semantic_index i USING(release_id,edition)
        JOIN semantic_release r USING(release_id)
        WHERE u.application='knowbase' AND u.purpose='fact_standardization'
          AND u.stage='contract' AND s.source=:source AND s.revision=:revision
          AND s.digest=:snapshot
          AND u.release_id=:release AND u.edition=:edition
          AND r.digest=:rd AND i.digest=:idx
    """),
            dict(
                source=ACCOUNTS.source,
                revision=ACCOUNTS.revision,
                snapshot=ACCOUNTS.digest,
                release=RELEASE,
                edition=EDITION,
                rd=SOURCE_PIN,
                idx=INDEX_PIN,
            ),
        )
    )
    return usable([r for r in rows if r.code in codes])


def valid(live: dict[UUID, m.Snapshot], rule: Rule, pin: Citation | None) -> bool:
    if not pin or not (ref := live.get(pin.version)):
        return False
    current = definition(ref, live, rule.document)
    return bool(current and current.pin == pin and current.covers(rule))


async def verify(db: AsyncSession, change: Edit | Draft) -> None:
    if not valid(await active(db), change.rule, change.meaning):
        raise conflict(
            "standard_meaning", "Review the definition, period, role and dimensions"
        )


async def traces(db: AsyncSession, rules: set[str]) -> dict[str, Trace]:
    # Rule numbers already bind each standard observation to an immutable
    # approval. Never attach today's definition to a historical source row.
    manual = rules - {RULE}
    if not manual:
        return {}
    unknown = Trace(available=False, pin=None, name=None, revision=None)
    found = {key: unknown for key in manual}
    rows = await db.execute(
        text("""
        SELECT result.receipt->>'revision' AS rule, w.receipt, v.revision,
               v.document->>'name' AS name, p.reversed_by
          FROM standard_publication p JOIN standard_work w ON w.operation=p.change
          JOIN standard_work result ON result.operation=p.operation
          JOIN semantic_revision v ON
            v.version=CAST(w.receipt->'meaning'->>'version' AS uuid)
         WHERE result.receipt->>'revision'=ANY(CAST(:keys AS text[]))
           AND v.context=:ctx
    """),
        dict(keys=list(manual), ctx=CONTEXT),
    )
    entries = rows.all()
    if entries:
        live = await active(db)
        for rule, receipt, version, name, revoked in entries:
            change = Draft.model_validate(receipt)
            found[rule] = Trace(
                available=not revoked and valid(live, change.rule, change.meaning),
                pin=change.meaning,
                name=name,
                revision=version,
            )
    return found


def links(versions: list[UUID]) -> Subquery:
    return (
        text("""
        SELECT ref.version AS used,w.operation AS draft,w.row_id AS origin,
               r.receipt->>'revision' AS rule,p.operation AS release
          FROM unnest(CAST(:versions AS uuid[])) ref(version)
          JOIN semantic_revision v ON v.context=:context AND
            (v.version=ref.version OR v.dependencies @> ARRAY[ref.version])
          JOIN standard_work w ON w.kind='draft'
            AND w.receipt->'meaning'->>'version'=v.version::text
          LEFT JOIN standard_publication p ON p.change=w.operation
          LEFT JOIN standard_work r ON r.operation=p.operation
    """)
        .bindparams(versions=versions, context=CONTEXT)
        .columns(
            column("used", Uuid),
            column("draft", Uuid),
            column("origin", Uuid),
            column("rule", String),
            column("release", Uuid),
        )
        .subquery()
    )
