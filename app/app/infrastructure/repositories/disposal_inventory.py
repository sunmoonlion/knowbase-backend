"""Check the local dependencies of an edition. Other apps attest their own copies."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as m
from app.application.errors.exceptions import NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.library_folders import lock_folders
from app.infrastructure.repositories.organization_source import lock_person
from app.infrastructure.repositories.restrictions import owner_retains, usable

# Only category names go into an owner's response. The token binds the identities
# and revisions, so replacing one reference with another is never a no-op.
_DEPENDENCIES = text("""
 WITH v AS (SELECT id,version_no FROM user_data_version WHERE item_id=:item),
 grants AS (
   SELECT v.id,g.id AS grant_id,g.beneficiary,g.expires_at,
          i.basis,i.basis_ref,least(g.revoked_at,i.revoked_at) revoked_at
    FROM v JOIN user_data_run_grant_item i
      ON i.item_id=:item AND i.version_no=v.version_no
    JOIN user_data_run_grant g ON g.id=i.grant_id
 )
 SELECT v.id,CASE WHEN h.basis='purchase' THEN 'purchase'
                  WHEN h.basis='reference' THEN 'reference'
                  WHEN h.subject=:owner THEN 'own' ELSE 'holding' END AS effect,
        concat_ws('/',h.id,h.subject,h.license,h.basis,h.ref,h.version_no) AS token
   FROM v JOIN user_data_holding h ON h.item_id=:item
     AND holding_covers(h.version_no,h.revoked_versions,v.version_no)
   WHERE h.ended_at IS NULL
 UNION ALL
 SELECT v.id, CASE WHEN c.action='approve' THEN 'contribution'
                    ELSE 'contribution_review' END,
        concat_ws('/',c.application,c.revision,c.operation,c.digest)
   FROM v JOIN current_contribution c ON c.edition=v.id
   WHERE c.action IN ('submit','approve')
 UNION ALL
 SELECT v.id,'sharing',concat_ws('/',s.share_id,s.revision,s.expires_at)
   FROM v JOIN current_share s ON s.edition=v.id
  WHERE NOT s.ended AND s.expires_at>:now
 UNION ALL
 SELECT v.id,CASE WHEN u.use LIKE 'app:%' THEN 'display'
                  WHEN u.use='market' THEN 'market'
                  WHEN u.use LIKE 'expert:%@%' THEN 'frozen'
                  WHEN u.use LIKE 'expert:%' THEN 'expert'
                  WHEN u.use='processing:'||CAST(v.id AS text) AND u.subject=:owner
                    AND u.version_no=v.version_no
                    AND u.scope->'by_reading'=to_jsonb(true)
                    AND EXISTS(SELECT FROM reading_attempt a
                               WHERE a.version_id=v.id AND a.basis=u.id)
                    THEN 'processing_permission'
                  WHEN u.use LIKE 'processing:%' THEN 'processing'
                  WHEN u.use LIKE 'subscription:%' THEN 'subscription'
                  ELSE 'use' END,
        concat_ws('/',u.id,u.subject,u.use,u.scope,u.version_no)
   FROM v JOIN user_data_use u ON u.item_id=:item
     AND (u.version_no IS NULL OR u.version_no=v.version_no)
   WHERE u.withdrawn_at IS NULL
 UNION ALL
 SELECT id,'grant',concat_ws('/',grant_id,basis,basis_ref,beneficiary,expires_at)
   FROM grants
   WHERE expires_at>:now AND revoked_at IS NULL
 UNION ALL
 SELECT id,'frozen',grant_id::text FROM grants WHERE basis='frozen_binding'
 UNION ALL
 SELECT v.id,'method',o.id::text FROM v JOIN user_data_holding h
    ON h.item_id=:item AND holding_covers(h.version_no,h.revoked_versions,v.version_no)
    JOIN personal_method_origin o ON o.holding_id=h.id
 UNION ALL
 SELECT v.id,'trial',o.item_id::text FROM v JOIN user_data_output o
   ON o.item_id=:item AND o.evidence
 UNION ALL
 SELECT v.id,'trial',r.id::text FROM v JOIN user_data_read r
  ON r.item_id=:item AND r.version_no=v.version_no
  JOIN user_data_run_grant g ON g.id=r.grant_id AND g.process IN ('test','incubation')
 UNION ALL
 SELECT v.id,'processing',concat_ws('/',a.operation,a.grant_id)
   FROM v JOIN reading_attempt a ON a.version_id=v.id
   WHERE a.withdrawn_at IS NULL AND a.rendition_id IS NULL
 UNION ALL
 SELECT v.id,'organization',concat_ws('/',w.id,w.state,w.task_id)
   FROM v JOIN organization_work w ON w.version_id=v.id AND w.revoked_at IS NULL
   WHERE w.state IN ('waiting','queued','paused','sent','pending','unconfirmed')
 UNION ALL
 SELECT v.id,'knowledge',k.id::text FROM v JOIN knowledge_member k ON k.version_id=v.id
 UNION ALL
 SELECT v.id,CASE WHEN j.status IN ('running','reconciliation_required',
                           'legacy_binding_missing')
                  THEN 'unconfirmed' ELSE 'index' END,
            concat_ws('/',j.id,j.status,j.indexed_document)
   FROM v JOIN user_data_rendition r ON r.version_id=v.id
    JOIN knowledge_ingestion_job j ON j.source_document_version_id=r.id
   WHERE j.source_app='knowbase'
 UNION ALL
 SELECT v.id,'evidence',concat_ws('/',e.id,e.parent_revision,e.decision)
   FROM v JOIN private_evidence e ON e.version_id=v.id
   WHERE e.ended_at IS NULL AND (e.decision IS NULL OR e.expires_at>:now)
 UNION ALL
 SELECT v.id,'supply',concat_ws('/',a.id,a.decision)
   FROM v JOIN knowledge_arrival a ON a.version_id=v.id
 UNION ALL
 SELECT v.id,CASE WHEN d.kind='restriction' THEN 'restriction' ELSE 'reference' END,
        concat_ws('/',d.id,d.kind,d.revision)
   FROM v JOIN disposal_target t ON t.edition=v.id
     JOIN disposal_case d ON d.id=t.record
   WHERE d.kind<>'recycle' AND d.id IS DISTINCT FROM CAST(:current AS uuid)
     AND d.state NOT IN ('restored','returned','cleared','retained')
 UNION ALL
 SELECT v.id,'personal',e.operation::text
   FROM v JOIN graph_personal_event e ON e.edition=v.id AND e.owner=:owner
 UNION ALL
 SELECT v.id,'cycle',concat_ws('/',d.id,d.revision,d.state)
   FROM v JOIN disposal_target t ON t.edition=v.id JOIN disposal_case d ON d.id=t.record
   WHERE d.kind='recycle'
 ORDER BY 1,2,3
""")


@dataclass(frozen=True)
class Inventory:
    item: Item
    versions: list[Version]
    holding_ids: list[UUID]
    view: m.Preview


async def inventory(
    db: AsyncSession,
    key: UUID,
    now: datetime,
    *,
    subject: str | None = None,
    policy_days: int | None = None,
    lock: bool = False,
    include_retiring: bool = False,
    current: UUID | None = None,
) -> Inventory:
    if subject and lock:
        await lock_person(db, subject)
        await lock_folders(db, subject)
    query = select(Item).where(Item.id == key, Item.purged_at.is_(None))
    if subject is not None:
        query = query.where(Item.owner_subject == subject, Item.disabled_at.is_(None))
    if lock:
        query = query.with_for_update()
    item = await db.scalar(query)
    if item is None:
        raise NotFoundError()
    versions = list(
        await db.scalars(
            select(Version)
            .where(
                Version.item_id == item.id,
                true()
                if include_retiring
                else usable(Version.id) & owner_retains(Version.id),
            )
            .order_by(Version.version_no)
        )
    )
    if not versions or (
        versions[-1].version_no != item.current_version
        and not (
            include_retiring
            and any(v.version_no == item.current_version for v in versions)
        )
    ):
        raise NotFoundError()
    owner = item.owner_subject
    rows = await db.execute(
        _DEPENDENCIES, dict(item=key, owner=owner, now=now, current=current)
    )
    effects: dict[UUID, set[m.Effect]] = {v.id: set() for v in versions}
    tokens = []
    holds = set()
    for row in rows:
        if row.id not in effects:
            continue
        if row.effect == "own":
            holds.add(UUID(row.token.split("/")[0]))
        elif row.effect not in {"cycle", "personal"}:
            effects[row.id].add(row.effect)
        tokens.append([str(row.id), row.effect, row.token])
    folders = await db.execute(
        text("""
      SELECT f.id,f.name FROM library_folder f
        JOIN library_folder_member l ON l.folder=f.id AND l.subject=f.subject
        WHERE l.subject=:subject AND l.item_id=:item ORDER BY f.id
    """),
        dict(subject=owner, item=key),
    )
    places = [m.Folder.model_validate(f) for f in folders.mappings()]
    signature = fingerprint(
        [
            str(key),
            owner,
            item.name,
            item.license,
            item.description_revision,
            str(item.deleted_at),
            str(item.disabled_at),
            policy_days,
            [[str(v.id), v.version_no, v.sha256, v.object_key] for v in versions],
            tokens,
            [f.model_dump(mode="json") for f in places],
        ]
    )
    return Inventory(
        item,
        versions,
        sorted(holds),
        m.Preview(
            material=key,
            preview=signature,
            name=item.name,
            policy_days=policy_days,
            folders=places,
            versions=[
                m.Version(
                    version=v.version_no,
                    size=v.size_bytes,
                    created=v.created_at,
                    effects=sorted(effects[v.id]),
                )
                for v in versions
            ],
        ),
    )


async def pin(
    db: AsyncSession, record: UUID, scope: Inventory, editions: list[UUID] | None
) -> None:
    await db.execute(
        text("""
      INSERT INTO disposal_target(record,edition,version_no,object_key,digest)
      SELECT :record,id,version_no,object_key,sha256 FROM user_data_version
       WHERE item_id=:item AND id=ANY(:editions)
    """),
        dict(
            record=record,
            item=scope.item.id,
            editions=editions
            if editions is not None
            else [v.id for v in scope.versions],
        ),
    )
