"""Inspect one assigned public delivery. Evidence and decisions survive reassignment."""

import hashlib
import json
from dataclasses import dataclass
from typing import cast
from uuid import UUID, uuid5

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.origin_review import (
    Assessment,
    Confirm,
    Outcome,
    Proposal,
    Resolution,
    Review,
    Source,
)
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.original_delivery import OriginalDelivery
from app.application.upload_preparation import UploadPreparation
from app.domain.knowledge_identity import positions
from app.domain.original_evidence import Origin
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER, Description
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.repositories.knowledge_arrivals import (
    REVISION,
    Plan,
    policies,
    prepare,
)
from app.infrastructure.repositories.user_library import receive_one

_DESCRIPTION = TypeAdapter(Description)
_IDENTIFIERS = {"issuer", "publication", "revision", "corrects"}
_CANDIDATES = {
    "missing_origin",
    "missing_evidence",
    "missing_predecessor",
    "predecessor_unknown",
    "unconfirmed_change",
    "relation_unverified",
}


def _values(row: Arrival) -> dict[str, str | None]:
    proof = Origin.model_validate(row.evidence["origin"])
    values = positions(proof, _DESCRIPTION.validate_python(row.evidence["description"]))
    if proof.related:
        values.update(
            {f"related_{k}": v for k, v in proof.related.model_dump().items()}
        )
    # Extra dimensions must never overwrite the publisher evidence in the review.
    for name, value in proof.dimensions.items():
        values[name if name not in values else f"dimension.{name}"] = value
    return values


async def _describe(db: AsyncSession, row: Arrival) -> Source:
    if row.owner != PUBLIC_OWNER:
        raise NotFoundError()
    meta = row.evidence
    origin = meta.get("origin")
    receipt = meta.get("provenance")
    location = receipt if isinstance(receipt, dict) else {}
    info = Source(
        delivery=row.handoff,
        channel=str(location.get("channel") or ""),
        document=str(location.get("channel_doc_id") or ""),
        name=str(meta.get("name") or ""),
        evidence=origin.get("evidence") if isinstance(origin, dict) else None,
        fields=_values(row) if isinstance(origin, dict) else {},
        digest=row.sha256,
        received=row.created_at,
    )
    if row.version_id:
        related = (
            await db.execute(
                text("""
            SELECT v.item_id AS material,v.version_no AS version,
              (SELECT count(*) FROM user_data_fact f
                  WHERE f.item_id=v.item_id AND f.version_no=v.version_no) AS facts,
              (SELECT count(*) FROM user_data_holding h WHERE h.item_id=v.item_id
                  AND h.version_no=v.version_no AND h.ended_at IS NULL) AS refs,
              (SELECT count(*) FROM user_data_read r WHERE r.item_id=v.item_id
                  AND r.version_no=v.version_no) AS reads
            FROM user_data_version v JOIN user_data_item i ON v.item_id=i.id
            WHERE v.id=:v AND i.owner_subject=:public
               AND i.disabled_at IS NULL AND i.purged_at IS NULL
        """),
                dict(v=row.version_id, public=PUBLIC_OWNER),
            )
        ).one_or_none()
        if not related:
            raise NotFoundError()
        info.material = related.material
        info.version = related.version
        info.references = related.refs
        info.reads = related.reads
        info.facts = related.facts
    return info


@dataclass(frozen=True)
class Assigned:
    db: AsyncSession
    operator: Principal

    def actor_scope(self) -> dict[str, object]:
        user = self.operator
        if (
            user.app != "knowbase"
            or user.surface != "admin"
            or user.roles != ("knowbase.intake",)
            or not user.actor_id
            or not user.session_epoch
        ):
            raise ForbiddenError()
        return dict(
            actor=user.actor_id,
            epoch=user.session_epoch,
            issuer=user.issuer,
            subject=user.subject,
        )

    async def source(self, case: UUID, revision: int, state: str) -> UUID:
        row = (
            await self.db.execute(
                text("""
          SELECT c.source_id,c.revision FROM data_case c
          JOIN auth_user u ON u.id=c.assignee
          WHERE c.id=:case AND c.source_state=:state AND c.closed_at IS NULL
            AND c.assignee=:actor AND c.assigned_epoch=:epoch AND u.session_epoch=:epoch
            AND u.active AND u.organization='sunmoon-staff' AND u.surface='admin'
            AND u.issuer=:issuer AND u.subject=:subject
          FOR UPDATE OF c FOR SHARE OF u
        """),
                {**self.actor_scope(), "case": case, "state": state},
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if revision != row.revision:
            raise AppException("case_changed", 409)
        return row.source_id

    async def current(self, case: UUID, revision: int) -> tuple[Arrival, Review]:
        source = await self.source(case, revision, "origin_review")
        incoming = await self.db.get(Arrival, source)
        if (
            not incoming
            or incoming.decision != "review"
            or incoming.realm != "disclosure"
        ):
            raise NotFoundError()
        origin = Origin.model_validate(incoming.evidence["origin"])
        rule = (await policies(self.db, incoming.policy)).rules.get(origin.kind)
        current = (
            rule
            if incoming.policy == REVISION
            else (await policies(self.db)).rules.get(origin.kind)
        )
        record = await _describe(self.db, incoming)
        prior = await self.db.get(Arrival, incoming.prior) if incoming.prior else None
        needed = (
            tuple(dict.fromkeys((*rule.fields, "publication", "revision")))
            if rule
            else ()
        )
        if origin.correction or incoming.reason == "unconfirmed_change":
            needed += ("corrects",)
        missing = [k for k in needed if not record.fields.get(k)]
        # A pending decision can survive a release with identical identity terms.
        # Changes to those terms require a new comparison, not silent reassignment.
        comparable = bool(
            rule
            and current
            and rule.fields == current.fields
            and rule.calendar == current.calendar
            and rule.instants == current.instants
            and (not origin.related or rule.relations == current.relations)
        )
        can_supply = all(k in _IDENTIFIERS or k not in record.fields for k in missing)
        return incoming, Review(
            case=case,
            revision=revision,
            policy=REVISION,
            received_policy=incoming.policy,
            kind=origin.kind,
            rule=rule.label if rule else origin.kind,
            description=rule.description if rule else None,
            normalized={},
            reason=incoming.reason,
            can_supplement=comparable
            and can_supply
            and (
                incoming.reason in _CANDIDATES
                or incoming.reason in {"missing_" + k for k in missing}
            ),
            required=needed,
            missing=missing,
            incoming=record,
            prior=await _describe(self.db, prior) if prior else None,
        )

    async def receipt(
        self, operation: UUID, *, signature: str | None = None
    ) -> Resolution:
        row = (
            await self.db.execute(
                text("""
            SELECT r.request,r.snapshot FROM knowledge_review r
            JOIN data_case_event e ON e.operation=r.operation
            JOIN data_case c ON c.id=r.case_id
            JOIN auth_user u ON u.id=c.assignee
            WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
             AND c.assigned_epoch=:epoch AND u.active AND u.session_epoch=:epoch
             AND u.issuer=:issuer AND u.subject=:subject AND u.surface='admin'
             AND u.organization='sunmoon-staff'
        """),
                {**self.actor_scope(), "op": operation},
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if signature and row.request != signature:
            raise AppException("operation_conflict", 409)
        return Resolution.model_validate(row.snapshot["result"])


@dataclass(frozen=True)
class OriginReview(Assigned):
    uploads: UploadPreparation

    async def _proposal(
        self, row: Arrival, review: Review, req: Proposal
    ) -> tuple[OriginalDelivery, Plan, str]:
        if not review.can_supplement or set(req.additions) != set(review.missing):
            raise AppException("additional_evidence_required", 422)
        origin = Origin.model_validate(row.evidence["origin"])
        fields = origin.model_dump()
        # Retain the rejected delivery unchanged. The supplementary evidence
        # belongs to this decision and must pass normal admission rules again.
        fields.update(handoff=uuid5(row.id, str(req.operation)), evidence=req.evidence)
        for key, value in req.additions.items():
            if key in _IDENTIFIERS:
                fields[key] = value
            elif key in review.required and key not in review.incoming.fields:
                fields["dimensions"][key] = value
            else:
                raise AppException("invalid_supplement", 422)
        if fields.get("corrects"):
            fields["correction"] = True
        try:
            amended = Origin.model_validate(fields)
        except ValidationError:
            raise AppException("invalid_supplement", 422) from None
        content = await self.uploads.objects.get(row.object_key)
        if hashlib.sha256(content).hexdigest() != row.sha256:
            raise AppException("original_changed", 409)
        receipt = cast(dict[str, str | None], row.evidence["provenance"])
        delivery = OriginalDelivery(
            origin=amended,
            name=review.incoming.name,
            media=str(row.evidence["media"]),
            content=content,
            sha256=row.sha256,
            channel=review.incoming.channel,
            channel_doc_id=review.incoming.document,
            source_url=receipt.get("source_url"),
        )
        target = delivery.public(
            _DESCRIPTION.validate_python(row.evidence["description"])
        )
        [plan] = await prepare(self.db, delivery, [target])
        if (
            plan.replay
            or plan.arrival.decision == "review"
            or plan.arrival.policy != review.policy
        ):
            raise AppException("origin_still_unresolved", 409)
        review.normalized = TypeAdapter(dict[str, str]).validate_python(
            plan.arrival.evidence["terms"]
        )
        if prior := plan.arrival.prior or plan.arrival.related:
            previous = await self.db.get(Arrival, prior)
            if not previous:
                raise NotFoundError()
            review.prior = await _describe(self.db, previous)
        return delivery, plan, row.object_key

    async def assess(
        self, case: UUID, req: Proposal
    ) -> tuple[Assessment, tuple[OriginalDelivery, Plan, str] | None]:
        row, review = await self.current(case, req.revision)
        if req.action == "return" and req.additions:
            raise AppException("invalid_supplement", 422)
        intake = (
            await self._proposal(row, review, req)
            if req.action == "supplement"
            else None
        )
        outcome = cast(Outcome, intake[1].arrival.decision if intake else "return")
        preview = fingerprint(
            [
                review.model_dump(mode="json"),
                outcome,
                req.model_dump(mode="json", exclude={"preview"}),
            ]
        )
        return Assessment(review=review, outcome=outcome, preview=preview), intake

    async def decide(self, case: UUID, request: Confirm) -> Resolution:
        signature = fingerprint([str(case), request.model_dump(mode="json")])
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(4911,hashtext(:op))"),
            dict(op=str(request.operation)),
        )
        if await self.db.scalar(
            text("SELECT 1 FROM data_case_event WHERE operation=:op"),
            dict(op=request.operation),
        ):
            return await self.receipt(request.operation, signature=signature)
        assessed, intake = await self.assess(case, request)
        if assessed.preview != request.preview:
            raise AppException("review_changed", 409)
        accepted = material = version = None
        if intake:
            delivery, plan, staged = intake
            delivered = await receive_one(
                self.db, delivery, plan, self.uploads, [], staged_key=staged
            )
            accepted = plan.arrival.id
            material = UUID(delivered.material.id)
            version = delivered.version.version_no
        try:
            at = await self.db.scalar(
                text("""
                WITH done AS (
                  UPDATE data_case SET revision=revision+1,closed_at=clock_timestamp()
                  WHERE id=:id AND revision=:revision AND assignee=:actor
                    AND closed_at IS NULL
                  RETURNING id,duty,revision,closed_at
                )
                INSERT INTO data_case_event
                    (case_id,revision,operation,kind,duty,actor,reason,created_at)
                  SELECT id,revision,:op,'resolved',duty,:actor,:reason,closed_at
                  FROM done
                  RETURNING created_at
            """),
                dict(
                    id=case,
                    revision=request.revision,
                    actor=self.operator.actor_id,
                    op=request.operation,
                    reason=request.reason,
                ),
            )
            if not at:
                raise AppException("case_changed", 409)
            result = Resolution(
                case=case,
                operation=request.operation,
                revision=request.revision + 1,
                outcome=assessed.outcome,
                handoff=assessed.review.incoming.delivery,
                material=material,
                version=version,
                at=at,
            )
            await self.db.execute(
                text("""
                INSERT INTO knowledge_review
                    (operation,case_id,request,evidence,outcome,accepted,snapshot)
                VALUES (:op,:case,:request,:evidence,:outcome,:accepted,
                    CAST(:snapshot AS jsonb))
            """),
                dict(
                    op=request.operation,
                    case=case,
                    request=signature,
                    evidence=request.evidence,
                    outcome=assessed.outcome,
                    accepted=accepted,
                    snapshot=json.dumps(
                        {
                            "result": result.model_dump(mode="json"),
                            "assessment": assessed.model_dump(mode="json"),
                            "additions": request.additions,
                        }
                    ),
                ),
            )
            await self.db.commit()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise AppException("operation_conflict", 409) from None
            raise
        return result
