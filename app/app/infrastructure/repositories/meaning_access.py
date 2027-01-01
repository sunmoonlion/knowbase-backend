"""Permissions for a dictionary batch. A staff role never grants a private space."""

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, ServiceUnavailableError
from app.domain.meaning_import import Origin
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.semantic_index import EDITION, INDEX_PIN, RELEASE, SOURCE_PIN
from app.infrastructure.repositories.classification_admin import Editor
from app.infrastructure.repositories.standard_work import authority


@dataclass(frozen=True)
class Access:
    space: str
    mandate: UUID | None
    origin: Origin

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.space, self.origin.source, self.origin.revision, self.origin.purpose


async def permissions(
    db: AsyncSession, actor: Principal, *, write: bool = False
) -> dict[str, Access]:
    if actor.roles == ("knowbase.standards",):
        if not (await authority(db, actor)).can_draft:
            raise ForbiddenError()
        sources = ["knowbase.account"]
    elif actor.roles == ("knowbase.knowledge",):
        grant = (await Editor.open(db, actor, write=write)).rights.get("*")
        if not grant or not grant.can_edit:
            raise ForbiddenError()
        sources = ["knowbase.document", "knowlab.slot"]
    else:
        raise ForbiddenError()
    rows = (
        await db.execute(
            text("""
        SELECT DISTINCT u.source,u.revision,u.purpose,s.digest
        FROM semantic_use u JOIN semantic_source s USING(source,revision)
        JOIN semantic_index i USING(release_id,edition)
        JOIN semantic_release r USING(release_id)
        WHERE u.release_id=:release AND u.edition=:edition
          AND r.digest=:rd AND i.digest=:idx
          AND u.source=ANY(CAST(:sources AS varchar[]))
        ORDER BY u.source,u.purpose
    """),
            dict(
                release=RELEASE,
                edition=EDITION,
                rd=SOURCE_PIN,
                idx=INDEX_PIN,
                sources=sources,
            ),
        )
    ).all()
    if not rows:
        raise ServiceUnavailableError(code="catalog_unavailable")
    grants = (
        await db.execute(
            text("""
       SELECT id,space,source,revision,purpose,title,valid_from,valid_until
         FROM semantic_mandate
        WHERE subject=:subject AND withdrawn_at IS NULL
          AND valid_from <=clock_timestamp() AND valid_until>clock_timestamp()
        ORDER BY space,id FOR SHARE
    """),
            dict(subject=actor.subject),
        )
    ).all()
    # Overlapping mandates need their own review. Do not pick one by date.
    counts = Counter((g.space, g.source, g.revision, g.purpose) for g in grants)
    result: dict[str, Access] = {}
    for source, revision, purpose, digest in rows:
        private = [
            g
            for g in grants
            if (g.source, g.revision, g.purpose) == (source, revision, purpose)
            and counts[g.space, source, revision, purpose] == 1
        ]
        for g in [None, *private]:
            space = g.space if g else "public"
            data = dict(
                source=source,
                revision=revision,
                purpose=purpose,
                scope=space.split(":")[0],
                title=g.title if g else None,
                valid_until=g.valid_until if g else None,
                context=fingerprint([space, source, revision, purpose]),
                material=digest,
                release_id=RELEASE,
                edition=EDITION,
            )
            proof = (
                [
                    str(g.id),
                    g.valid_from.isoformat(),
                    g.valid_until.isoformat(),
                    g.title,
                ]
                if g
                else []
            )
            key = fingerprint(
                [
                    actor.subject,
                    space,
                    source,
                    revision,
                    purpose,
                    digest,
                    RELEASE,
                    EDITION,
                    proof,
                ]
            )
            result[key] = Access(
                space, g.id if g else None, Origin(permission=key, **data)
            )
    return result
