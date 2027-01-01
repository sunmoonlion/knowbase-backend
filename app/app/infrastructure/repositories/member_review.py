"""Review one original table through the existing intake queue."""

import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.member_review import (
    Comparison,
    Confirm,
    Preview,
    Proposal,
    Receipt,
    Review,
)
from app.application.errors.exceptions import AppException, NotFoundError
from app.application.upload_preparation import UploadPreparation
from app.domain.fact_members import (
    POLICY,
    SOURCE,
    Candidate,
    MemberRules,
    Witness,
    candidates,
    compare,
)
from app.domain.library_reader import table_cells
from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.table_format import Row
from app.domain.user_data import refused
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.knowledge_arrivals import ISSUED, published_rules
from app.infrastructure.repositories.origin_review import describe_public


async def member_policies(db: AsyncSession) -> MemberRules:
    src = await published_rules(db, SOURCE, POLICY, "record_type")
    return MemberRules.model_validate(
        dict(source=SOURCE, revision=POLICY, digest=src.digest, rules=src.snapshot)
    )


@dataclass(frozen=True)
class Table:
    view: Review
    arrival: Arrival
    version: Version
    rows: list[Row]


@dataclass(frozen=True)
class Plan:
    table: Table
    changes: list[Candidate]
    comparison: Comparison


@dataclass(frozen=True)
class MemberReview(Assigned):
    uploads: UploadPreparation

    async def inspect(self, case: UUID, revision: int, sheet: int) -> Table:
        source = await self.source(case, revision, "member_review")
        data = (
            (
                await self.db.execute(
                    select(Arrival, Version)
                    .join(Version, Version.id == Arrival.version_id)
                    .join(Item, Item.id == Version.item_id)
                    .where(
                        Arrival.id == source,
                        Arrival.realm == "disclosure",
                        Arrival.owner == PUBLIC_OWNER,
                        Arrival.decision.in_(ISSUED),
                        Item.content_origin == "disclosure",
                        Item.owner_subject == PUBLIC_OWNER,
                        Item.deleted_at.is_(None),
                        Item.disabled_at.is_(None),
                        Item.purged_at.is_(None),
                        Version.sha256 == Arrival.sha256,
                        Version.object_key == Arrival.object_key,
                    )
                    .with_for_update(read=True, of=Item)
                )
            )
            .tuples()
            .one_or_none()
        )
        if not data:
            raise NotFoundError()
        arrival, version = data
        original = Origin.model_validate(arrival.evidence["origin"])
        policy = await member_policies(self.db)
        last = (
            await self.db.execute(
                text("""
            SELECT r.mapping,r.receipt FROM knowledge_member_review r
            JOIN data_case_event e ON e.operation=r.operation
            WHERE r.case_id=:case ORDER BY e.revision DESC LIMIT 1
        """),
                dict(case=case),
            )
        ).one_or_none()
        content = await self.uploads.objects.get(version.object_key)
        if hashlib.sha256(content).hexdigest() != version.sha256:
            raise AppException("original_changed", 409)
        sheets, headers, rows = await asyncio.to_thread(
            table_cells, version.media_type.split(";", 1)[0], content, sheet
        )
        view = Review(
            case=case,
            revision=revision,
            source=await describe_public(self.db, arrival),
            publication=original.kind,
            terms=TypeAdapter(dict[str, str]).validate_python(
                arrival.evidence["terms"]
            ),
            policy=POLICY,
            digest=policy.digest,
            rules={
                k: r for k, r in policy.rules.items() if original.kind in r.publications
            },
            sheets=sheets,
            sheet=sheet,
            headers=headers,
            last=Receipt.model_validate(last.receipt) if last else None,
            mapping=Proposal.model_validate(last.mapping) if last else None,
        )
        return Table(view, arrival, version, rows)

    async def _history(self, table: Table, entries: list[Candidate]) -> list[Witness]:
        # A correction names its predecessor, never an arbitrary latest row.
        result = await self.db.execute(
            text("""
            WITH prior AS (SELECT version_id FROM knowledge_arrival WHERE id=:prior)
            SELECT f.id AS fact,m.id AS member,f.identity,f.descriptor,f.native,
               m.evidence->>'value' AS value,m.evidence->>'unit' AS unit,m.position,
               EXISTS(SELECT FROM prior WHERE version_id=m.version_id) AS predecessor
            FROM knowledge_fact f JOIN knowledge_member m ON m.fact_id=f.id
            WHERE f.realm=:realm AND (m.version_id=(SELECT version_id FROM prior)
               OR ((f.descriptor=ANY(CAST(:descriptors AS text[]))
                  OR f.native=ANY(CAST(:numbers AS text[])))
                  AND NOT EXISTS (SELECT FROM knowledge_member n
                                   WHERE n.previous=m.id)))
        """),
            dict(
                prior=table.arrival.prior,
                realm=table.arrival.realm,
                descriptors=[c.descriptor for c in entries],
                numbers=[c.native for c in entries if c.native],
            ),
        )
        return [Witness(**row) for row in result.mappings()]

    async def assess(
        self, case: UUID, request: Proposal, offset: int = 0
    ) -> tuple[Preview, Plan]:
        table = await self.inspect(case, request.revision, request.sheet)
        view = table.view
        rule = view.rules.get(request.kind)
        if rule is None:
            raise refused("member_type", "choose a released record type")
        entries = await asyncio.to_thread(
            candidates,
            request.kind,
            rule,
            view.publication,
            view.terms,
            request.columns,
            len(view.headers),
            table.rows,
        )
        history = await self._history(table, entries)
        omitted = compare(entries, history)
        issues = Counter(issue for c in entries for issue in c.record.issues)
        if not entries:
            issues["empty_table"] = 1
        if table.arrival.prior and not any(w.predecessor for w in history):
            issues["prior_pending"] = 1
        counts = Counter(c.record.outcome for c in entries)
        summary = Comparison(
            total=len(entries),
            new=counts["new"],
            same=counts["same"],
            corrected=counts["corrected"],
            empty=sum(c.record.value is None for c in entries),
            omitted=omitted,
            issues=dict(issues),
        )
        digest = fingerprint(
            [
                str(case),
                str(table.version.id),
                view.source.digest,
                view.digest,
                request.model_dump(mode="json", exclude={"preview", "confirm"}),
                summary.model_dump(),
                [c.record.model_dump(mode="json") for c in entries],
            ]
        )
        return Preview(
            case=case,
            revision=request.revision,
            operation=request.operation,
            **summary.model_dump(),
            preview=digest,
            offset=offset,
            rows=[c.record for c in entries[offset : offset + 20]],
        ), Plan(table, entries, summary)

    async def receipt(self, operation: UUID, signature: str | None = None) -> Receipt:
        await self.require_receipt(operation)
        row = (
            await self.db.execute(
                text("""
            SELECT request,receipt FROM knowledge_member_review WHERE operation=:op
        """),
                dict(op=operation),
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if signature and signature != row.request:
            raise AppException("operation_conflict", 409)
        return Receipt.model_validate(row.receipt)

    async def decide(self, case: UUID, request: Confirm) -> Receipt:
        signature = fingerprint([str(case), request.model_dump(mode="json")])
        if await self.recorded(request.operation):
            return await self.receipt(request.operation, signature)
        # Only commits in this type and public realm compete for the same keys.
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(4912,hashtext(:kind))"),
            dict(kind=request.kind),
        )
        preview, plan = await self.assess(case, request)
        if preview.preview != request.preview or request.confirm == bool(
            preview.issues
        ):
            raise AppException("review_changed", 409)
        table = plan.table
        try:
            at = await self.finish(
                case,
                request.revision,
                request.operation,
                request.reason,
                event="resolved" if request.confirm else "deferred",
            )
            result = Receipt(
                **plan.comparison.model_dump(),
                case=case,
                revision=request.revision + 1,
                operation=request.operation,
                at=at,
                confirmed=request.confirm,
                kind=request.kind,
                material=table.version.item_id,
                version=table.version.version_no,
                policy=POLICY,
                sheet=request.sheet,
            )
            await self.db.execute(
                text("""
                INSERT INTO knowledge_member_review
                  (operation,case_id,arrival,version_id,request,confirmed,policy,digest,mapping,receipt)
                VALUES (:op,:case,:arrival,:version,:signature,:confirmed,
                        :policy,:digest,
                        CAST(:mapping AS jsonb),CAST(:receipt AS jsonb))
            """),
                dict(
                    op=request.operation,
                    case=case,
                    arrival=table.arrival.id,
                    version=table.version.id,
                    signature=signature,
                    confirmed=request.confirm,
                    policy=POLICY,
                    digest=table.view.digest,
                    mapping=request.model_dump_json(exclude={"preview", "confirm"}),
                    receipt=result.model_dump_json(),
                ),
            )
            if request.confirm:
                await self._save(plan, request)
            await self.db.commit()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise AppException("operation_conflict", 409) from None
            raise
        return result

    async def _save(self, plan: Plan, request: Confirm) -> None:
        rows = [
            dict(
                identity=c.identity,
                descriptor=c.descriptor,
                native=c.native,
                **c.record.model_dump(
                    mode="json",
                    include={
                        "position",
                        "terms",
                        "value",
                        "unit",
                        "number",
                        "previous",
                        "fact",
                    },
                ),
            )
            for c in plan.changes
        ]
        await self.db.execute(
            text("""
            WITH records AS (
              SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
                 identity text,descriptor text,native text,position int,terms jsonb,
                 value text,unit text,number text,previous uuid,fact uuid)
            ), inserted AS (
              INSERT INTO knowledge_fact
                  (realm,source,policy,kind,identity,descriptor,native,terms)
              SELECT :realm,:source,:policy,:kind,identity,descriptor,native,terms
              FROM records WHERE fact IS NULL RETURNING id,identity
            )
            INSERT INTO knowledge_member
               (operation,version_id,fact_id,sheet,position,evidence,observed_at,previous)
            SELECT :op,:version,coalesce(r.fact,i.id),:sheet,r.position,
                jsonb_build_object('value',r.value,'unit',r.unit,'number',r.number),
                CAST(r.terms->>'instant' AS timestamptz),r.previous
            FROM records r LEFT JOIN inserted i ON i.identity=r.identity
        """),
            dict(
                rows=json.dumps(rows),
                realm=plan.table.arrival.realm,
                source=SOURCE,
                policy=POLICY,
                kind=request.kind,
                op=request.operation,
                version=plan.table.version.id,
                sheet=request.sheet,
            ),
        )
