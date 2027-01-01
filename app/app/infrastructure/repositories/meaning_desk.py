"""Authorized reads of staged rows, revision history and exact released dependencies."""

import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import String, Uuid, column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.domain import meaning_work as m
from app.domain.meaning_checks import usable
from app.domain.security import Principal
from app.domain.semantic_catalog import CatalogConflict, fingerprint, normalize_label
from app.infrastructure.models.semantic_catalog import SemanticConcept
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.meaning_access import Access, permissions
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository

_HEADERS = """
 SELECT a.operation,v.batch,v.code,v.context,v.version,v.term,v.revision,
        v.kind,v.document->>'name' AS name,v.digest,a.action,a.created_at
"""
_TABLES = """
 FROM semantic_action a JOIN semantic_revision v ON v.version=a.version
"""
_RECEIPT = (
    _HEADERS
    + """,v.document,a.reason,a.actor,a.base,a.preview AS impact,
     p.sequence,p.digest AS manifest """
    + _TABLES
    + """
 LEFT JOIN semantic_publication p ON p.event=a.operation
 WHERE v.context=ANY(CAST(:contexts AS varchar[]))
"""
)


def stale() -> ConcurrencyConflictError:
    return ConcurrencyConflictError(
        "Recheck current decisions and evidence", "meaning_changed"
    )


def summary(item: m.Summary) -> m.Summary:
    return m.Summary.model_validate(
        item.model_dump(include=set(m.Summary.model_fields))
    )


@dataclass(frozen=True)
class Workspace:
    db: AsyncSession
    actor: str
    scopes: dict[str, Access]

    @classmethod
    async def open(
        cls, db: AsyncSession, user: Principal, *, write: bool = False
    ) -> "Workspace":
        if write:
            # Serialize preview checks, operation numbers, edits and release sequence.
            await db.execute(text("SELECT pg_advisory_xact_lock(4909,3)"))
        allowed = await permissions(db, user, write=write, governance=True)
        return cls(db, user.subject, {a.origin.context: a for a in allowed.values()})

    async def sources(self, focus: m.Anchor | None) -> list[m.Source]:
        visible = [
            dict(
                space=scope.space,
                source=o.source,
                revision=o.revision,
                purpose=o.purpose,
                context=o.context,
            )
            for scope in self.scopes.values()
            for o in [scope.origin]
        ]
        rows = await self.db.execute(
            select(
                SemanticConcept,
                column("batch", Uuid),
                column("intake_digest", String),
                column("context", String),
            ).from_statement(
                text("""
          SELECT c.*,i.batch,i.digest AS intake_digest,g.context
          FROM semantic_intake i JOIN jsonb_to_recordset(CAST(:visible AS jsonb))
             AS g(space text,source text,revision text,purpose text, context text)
             USING(space,source,revision,purpose)
          JOIN semantic_concept c USING(source,revision,code)
          WHERE (CAST(:batch AS uuid) IS NULL OR (i.batch=:batch AND i.code=:code))
          ORDER BY g.context,i.code
        """)
            ),
            dict(
                visible=json.dumps(visible),
                batch=focus.batch if focus else None,
                code=focus.code if focus else None,
            ),
        )
        result: list[m.Source] = []
        for row, b, digest, ctx in rows:
            try:
                concept = SemanticCatalogRepository.read_concept(row)
            except (CatalogConflict, ValueError, KeyError) as exc:
                raise ServiceUnavailableError(code="catalog_unavailable") from exc
            if fingerprint(concept.model_dump(mode="json")) != digest:
                raise ServiceUnavailableError(code="catalog_unavailable")
            result.append(
                m.Source(
                    batch=b, code=row.code, concept=concept, digest=digest, context=ctx
                )
            )
        if focus and not result:
            raise NotFoundError()
        return result

    async def read(self, operation: UUID, *, current: bool = False) -> m.Receipt:
        clause = " AND a.operation=:op"
        if current:
            clause = """ AND v.term=(
             SELECT r.term FROM semantic_action b
              JOIN semantic_revision r USING(version)
             WHERE b.operation=:op) ORDER BY v.revision DESC,a.step DESC LIMIT 1"""
        result = await self.db.execute(
            text(_RECEIPT + clause), dict(op=operation, contexts=list(self.scopes))
        )
        row = result.mappings().one_or_none()
        if not row:
            raise NotFoundError()
        return m.Receipt.model_validate(row)

    async def history(self, record: m.Receipt) -> list[m.Summary]:
        rows = await self.db.execute(
            text(
                _HEADERS
                + _TABLES
                + """
          WHERE v.context=:ctx AND v.term=:term ORDER BY a.step DESC
        """
            ),
            dict(ctx=record.context, term=record.term),
        )
        return [m.Summary.model_validate(r) for r in rows.mappings()]

    async def actions(self, record: m.Receipt) -> list[m.Action]:
        rights = self.scopes[record.context].rights
        author = await self.db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM semantic_action a
             JOIN semantic_revision v USING(version)
              WHERE v.term=:term AND a.action IN ('save','submit') AND a.actor=:actor)
        """),
            dict(term=record.term, actor=self.actor),
        )
        result: list[m.Action] = []
        action = record.action
        if rights.draft:
            if action in ("save", "return", "cancel", "publish", "retire", "block"):
                result.append("save")
            if action == "save":
                result.append("submit")
            if action in ("save", "return", "submit", "approve"):
                result.append("cancel")
        if rights.review and not author and action == "submit":
            result.extend(("approve", "return"))
        if rights.publish:
            if not author and action == "approve":
                result.extend(("publish", "return"))
            if action == "publish":
                result.extend(("retire", "block"))
            if action == "retire":
                result.append("block")
        return result

    async def records(self, filters: m.Filter) -> list[m.Summary]:
        # Filter after choosing the head: an old draft cannot look current.
        contexts = list(self.scopes)
        if filters.context:
            if filters.context not in self.scopes:
                raise ForbiddenError()
            contexts = [filters.context]
        query = (
            """WITH heads AS (SELECT DISTINCT ON (v.term) a.operation
          FROM semantic_revision v JOIN semantic_action a USING(version)
          WHERE v.context=ANY(CAST(:contexts AS varchar[]))
          ORDER BY v.term,v.revision DESC,a.step DESC)
        """
            + _HEADERS
            + _TABLES
            + """
          JOIN heads h ON h.operation=a.operation
          WHERE (CAST(:kind AS text) IS NULL OR v.kind=:kind)
            AND (CAST(:status AS text) IS NULL OR a.action=:status)
            AND (CAST(:uses AS uuid) IS NULL OR
                 v.dependencies @> ARRAY[CAST(:uses AS uuid)])
            AND (CAST(:dispute AS text) IS NULL OR
                 jsonb_exists(a.preview->'issues','conflict')=(:dispute='conflict'))
            AND (CAST(:industry AS text) IS NULL OR
              v.document->'classification'->>'industry'=:industry OR
              jsonb_exists(v.document->'classification'->'service_industries',:industry))
            AND (CAST(:name AS text) IS NULL OR :name=ANY(v.names) OR v.code=:code)
          ORDER BY a.step DESC OFFSET :offset LIMIT 31"""
        )
        results = await self.db.execute(
            text(query),
            dict(
                contexts=contexts,
                kind=filters.kind,
                status=filters.status,
                uses=filters.uses,
                dispute=filters.dispute,
                industry=filters.industry,
                code=filters.name,
                name=normalize_label(filters.name) if filters.name else None,
                offset=filters.offset,
            ),
        )
        return [m.Summary.model_validate(row) for row in results.mappings()]

    async def released(self, context: str) -> list[m.Snapshot]:
        if context not in self.scopes:
            raise ForbiddenError()
        # A retired version must not resurrect its predecessor.
        rows = await self.db.execute(
            text(
                """
           WITH newest AS (
             SELECT DISTINCT ON (v.term) a.operation
             FROM semantic_publication p JOIN semantic_action a ON a.operation=p.event
             JOIN semantic_revision v USING(version)
             WHERE p.context=:ctx ORDER BY v.term,v.revision DESC,p.sequence DESC)
        """
                + _HEADERS
                + ",v.document"
                + _TABLES
                + """
          JOIN newest n ON n.operation=a.operation
          WHERE a.action='publish' ORDER BY v.kind,v.term
        """
            ),
            dict(ctx=context),
        )
        return [m.Snapshot.model_validate(r) for r in rows.mappings()]

    async def states(
        self, current: m.Receipt, enabled: dict[UUID, m.Snapshot]
    ) -> list[m.State]:
        """The latest disposition per issued version, including during an amendment."""
        rows = await self.db.execute(
            text("""
           SELECT DISTINCT ON (v.revision) v.revision,v.version,a.operation,
                  p.sequence,p.manifest,p.digest,v.document
             FROM semantic_publication p JOIN semantic_action a ON a.operation=p.event
             JOIN semantic_revision v USING(version)
            WHERE p.context=:ctx AND v.term=:term
            ORDER BY v.revision DESC,p.sequence DESC
        """),
            dict(ctx=current.context, term=current.term),
        )
        result: list[m.State] = []
        for revision, version, op, seq, manifest, digest, doc in rows:
            if fingerprint(manifest) != digest:
                raise ServiceUnavailableError(code="catalog_unavailable")
            state = m.State.model_validate(
                dict(
                    revision=revision,
                    version=version,
                    operation=op,
                    sequence=seq,
                    document=doc,
                    digest=digest,
                    status=(
                        manifest["action"]
                        if manifest["action"] != "publish"
                        else "superseded"
                        if result
                        else "available"
                        if version in enabled
                        else "dependency"
                    ),
                )
            )
            result.append(state)
        return result

    async def desk(self, filters: m.Filter) -> m.Desk:
        current = None
        focus = None
        try:
            if filters.operation:
                current = await self.read(filters.operation, current=True)
                focus = m.Anchor(batch=current.batch, code=current.code)
            elif filters.batch and filters.code:
                focus = m.Anchor(batch=filters.batch, code=filters.code)
            sources = await self.sources(focus)
        except NotFoundError as exc:
            raise ForbiddenError() from exc
        records = await self.records(filters)
        directory = await catalog(self.db)
        live = await self.released(sources[0].context) if focus else []
        enabled = usable(live)
        return m.Desk(
            grants={k: a.rights for k, a in self.scopes.items()},
            origins=[a.origin for a in self.scopes.values()],
            sources=sources,
            records=records[:30],
            more=len(records) > 30,
            options=list(enabled.values()),
            current=current,
            states=await self.states(current, enabled) if current else [],
            history=await self.history(current) if current else [],
            actions=await self.actions(current) if current else [],
            classification=directory.revision,
            industries=[
                m.Node(code=n.code, label=n.label)
                for n in directory.definition.industries
                if n.active
            ],
            specialties=[
                m.Node(code=n.code, label=n.label, industry=n.industry)
                for n in directory.definition.specialties
                if n.active
            ],
        )
