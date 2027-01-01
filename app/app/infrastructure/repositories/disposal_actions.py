"""Append-only receipts for owner, assigned operator and retention tasks."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as m
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories.disposal_inventory import Inventory, pin

INTAKE = "knowbase.intake"
RESTRICT = "knowbase.restrict"
RESTORE = "knowbase.restore_data"
REVIEW = "knowbase.special_review"
ERASE = "knowbase.erase"
DUTIES = {
    "restriction_review": RESTRICT,
    "restore_review": RESTORE,
    "special_review": REVIEW,
    "erasure": ERASE,
    "retention_review": ERASE,
}


async def enqueue(
    db: AsyncSession,
    source: str,
    version: UUID,
    reason: str,
    *,
    due_at: datetime | None = None,
    origin: UUID | None = None,
    revision: int | None = None,
    record: UUID | None = None,
    actor: UUID | None = None,
    operation: UUID | None = None,
) -> UUID:
    key = uuid4()
    await db.execute(
        text("""
        WITH opened AS (
          INSERT INTO data_case(id,source_id,source_state,duty,due_at)
          VALUES(:key,:key,:source,:duty,:due_at) RETURNING id,duty
        ), linked AS (
          INSERT INTO disposal_review
            (id,origin,source_revision,record,version_id,reason)
          SELECT id,:origin,:revision,:record,:version,:reason FROM opened
        )
        INSERT INTO data_case_event(case_id,revision,kind,duty,actor,reason,operation)
        SELECT id,1,'received',duty,:actor,:reason,:operation FROM opened
    """),
        dict(
            key=key,
            source=source,
            due_at=due_at,
            duty=DUTIES[source],
            origin=origin,
            revision=revision,
            record=record,
            version=version,
            actor=actor,
            reason=reason,
            operation=operation or key,
        ),
    )
    return key


_FIELDS = """operation,record,kind AS action,state,revision,at"""


@dataclass(frozen=True)
class Actions:
    db: AsyncSession
    actor: str
    duty: str = "owner"

    async def receipt(self, operation: UUID) -> m.Receipt:
        result = (
            (
                await self.db.execute(
                    text(f"""
           SELECT {_FIELDS} FROM disposal_action
            WHERE operation=:op AND actor=:actor AND duty=:duty
        """),
                    dict(op=operation, actor=self.actor, duty=self.duty),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not result:
            raise NotFoundError()
        return m.Receipt.model_validate(result)

    async def previous(
        self, key: UUID, operation: UUID, action: str, cmd: BaseModel
    ) -> tuple[str, m.Receipt | None]:
        signature = fingerprint([str(key), action, cmd.model_dump(mode="json")])
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(4916,hashtext(:op))"),
            dict(op=str(operation)),
        )
        used = (
            await self.db.execute(
                text("""
            SELECT actor,duty,signature FROM disposal_action WHERE operation=:op
        """),
                dict(op=operation),
            )
        ).one_or_none()
        if not used:
            return signature, None
        if (
            used.actor != self.actor
            or used.duty != self.duty
            or used.signature != signature
        ):
            raise AppException("disposal_operation", 409)
        return signature, await self.receipt(operation)

    async def create(
        self,
        operation: UUID,
        kind: str,
        state: m.State,
        scope: Inventory,
        at: datetime,
        *,
        editions: list[UUID] | None = None,
    ) -> None:
        days = scope.view.policy_days
        await self.db.execute(
            text("""
          INSERT INTO disposal_case
           (id,subject,item_id,kind,state,revision,started,due,policy_days,
            holdings,folders)
          VALUES (:id,:subject,:item,:kind,:state,1,:at,:due,:days,
                  :holdings,:folders)
        """),
            dict(
                id=operation,
                subject=scope.item.owner_subject,
                item=scope.item.id,
                kind=kind,
                state=state,
                at=at,
                due=at + timedelta(days=days) if days else None,
                days=days,
                holdings=scope.holding_ids,
                folders=[f.id for f in scope.view.folders],
            ),
        )
        await pin(self.db, operation, scope, editions)

    async def record(
        self,
        key: UUID,
        operation: UUID,
        revision: int,
        action: str,
        state: m.State,
        at: datetime,
        signature: str,
        evidence: dict[str, object],
    ) -> m.Receipt:
        if revision:
            updated = await self.db.scalar(
                text("""
               UPDATE disposal_case SET revision=revision+1,state=:state
                WHERE id=:id AND revision=:revision RETURNING revision
            """),
                dict(id=key, state=state, revision=revision),
            )
            if not updated:
                raise AppException("disposal_changed", 409)
        receipt = m.Receipt(
            operation=operation,
            record=key,
            revision=revision + 1,
            action=action,
            state=state,
            at=at,
        )
        await self.db.execute(
            text("""
            INSERT INTO disposal_action
              (operation,record,revision,actor,duty,kind,state,at,signature,evidence)
            VALUES (:operation,:record,:revision,:actor,:duty,:action,:state,:at,
                    :signature,CAST(:evidence AS jsonb))
        """),
            dict(
                **receipt.model_dump(),
                actor=self.actor,
                duty=self.duty,
                signature=signature,
                evidence=json.dumps(evidence),
            ),
        )
        return receipt
