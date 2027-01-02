"""Preview only immutable, approved publication metadata. Never use private holdings."""

from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import object_rules as g
from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER


class Edition(g.Record):
    edition: UUID
    arrival: UUID
    sha256: str
    channel: str
    subject: str | None
    described: str | None
    disclosed: date | None
    origin: Origin

    def value(self, field: str) -> str | None:
        if field == "issuer":
            return self.origin.issuer
        if field == "subject":
            return self.described if self.described == self.subject else None
        return self.origin.dimensions.get(field.removeprefix("dimension."))

    def window(self, zone: ZoneInfo) -> tuple[datetime, datetime] | None:
        point = self.origin.observation and self.origin.observation.disclosed
        if point:
            if self.disclosed and point.date() != self.disclosed:
                return None
            instant = point.astimezone(UTC)
            return instant, instant + timedelta(microseconds=1)
        if self.disclosed:
            start = datetime.combine(self.disclosed, time.min, zone)
            # A civil day can differ from 24 hours on either side of a transition.
            end = start + timedelta(days=1)
            if start.astimezone(UTC) < end.astimezone(UTC):
                return start.astimezone(UTC), end.astimezone(UTC)
        return None


PUBLIC_EDITIONS = """
    SELECT a.id AS arrival,v.id AS edition,v.sha256,
        s.channel,i.subject_code AS subject,
        a.evidence->'description'->>'subject' AS described,
        v.disclosed_on AS disclosed,a.evidence->'origin' AS origin
    FROM graph_source s
    JOIN knowledge_arrival a ON s.channel=a.evidence->'provenance'->>'channel'
        AND s.kind=a.evidence->'origin'->>'kind'
    JOIN user_data_version v ON v.id=a.version_id AND v.sha256=a.sha256
    JOIN user_data_item i ON v.item_id=i.id
    WHERE s.domain=:domain AND a.owner=:owner AND i.owner_subject=:owner
        AND i.content_origin='disclosure' AND a.realm='disclosure'
        AND a.decision IN ('new','correction') AND i.disabled_at IS NULL
        AND i.purged_at IS NULL AND i.deleted_at IS NULL
        AND a.evidence->'origin'->>'evidence' IS NOT NULL
        AND NOT EXISTS(SELECT FROM retiring_edition t WHERE t.edition=v.id)
        AND NOT EXISTS(SELECT FROM edition_limit l WHERE l.edition=v.id AND
            (l.facet='disable' OR (l.facet='purpose' AND l.value='graph')))
"""


def match(rule: g.Rule, item: Edition) -> list[tuple[g.Identifier, str]]:
    return [
        (field, value)
        for field in rule.identifiers
        if field.channel == item.channel
        and field.kind == item.origin.kind
        and (value := item.value(field.field))
    ]


async def impact(
    db: AsyncSession, desk: g.Desk, rule: g.Rule, change: g.Change
) -> g.Impact:
    current = desk.active and desk.active.rule
    before = set(current.identifiers) if current else set()
    after = set() if change.action == "retire" else set(rule.identifiers)
    zone = ZoneInfo(rule.zone)
    versions = identified = undated = conflicting = affected = 0
    signature = fingerprint(
        [
            desk.domain,
            change.model_dump(mode="json"),
            rule.model_dump(mode="json"),
            [s.model_dump() for s in desk.sources],
        ]
    )
    results = await db.stream(
        text(PUBLIC_EDITIONS + " ORDER BY v.id,a.id FOR SHARE OF i,v,a"),
        dict(domain=desk.domain, owner=PUBLIC_OWNER),
    )
    async for row in results.mappings():
        item = Edition.model_validate(row)
        time_range = item.window(zone)
        versions += 1
        signature = fingerprint([signature, item.model_dump(mode="json")])
        if time_range is None:
            undated += 1
        candidates = match(rule, item)
        identifiers = {(k.namespace, v) for k, v in candidates if k.reliable}
        if (
            time_range
            and time_range[0] >= rule.since
            and (not rule.until or time_range[1] <= rule.until)
        ):
            if len(identifiers) > len({system for system, _ in identifiers}):
                conflicting += 1
            elif identifiers:
                identified += 1
        if any(
            key.channel == item.channel and key.kind == item.origin.kind
            for key in before ^ after
        ) or (current != rule and (candidates or current and match(current, item))):
            affected += 1
    return g.Impact(
        versions=versions,
        identified=identified,
        undated=undated,
        conflicting=conflicting,
        affected=affected,
        digest=signature,
    )
