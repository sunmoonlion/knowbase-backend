"""Metadata only. Never obtain an execution grant to answer an audit question."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text

from app.application.dto import access_review as model
from app.application.errors.exceptions import NotFoundError
from app.domain.authorizations import CONTENT_READS
from app.infrastructure.repositories.access_review import scopes
from app.infrastructure.repositories.authorizations import SCOPED
from app.infrastructure.repositories.intake_case import Assigned

# Build one chronologically ordered stream. A grant item is a task dependency,
# never proof of delivery. Do not infer a legacy read's version from its digest.
_HISTORY = text(
    SCOPED
    + """
,rights AS (
  SELECT CASE WHEN s.kind='processing' THEN coalesce(a.operation,s.authorization_id)
              ELSE s.authorization_id END AS id,
    CASE WHEN s.kind='processing' THEN coalesce(a.created_at,s.created_at)
         ELSE s.created_at END AS at,s.app,
    CASE WHEN s.kind IN ('run','method') THEN 'binding' ELSE 'permission' END AS kind,
    s.version_no AS version,
    CASE WHEN a.withdrawn_at IS NOT NULL THEN 'ended'
         WHEN s.state='active' AND a.operation IS NULL AND
           (s.kind='processing' OR s.purpose='processing') THEN 'unverified'
         ELSE s.state END AS current,s.revision,s.expires_at AS until,
    CASE WHEN s.kind IN ('run','method') THEN s.purpose ELSE s.kind END AS purpose,
    coalesce(s.basis,s.kind) AS basis,
    CASE WHEN s.kind IN ('run','method')
      THEN coalesce(s.method->>'task_id',s.reference) END AS ref,
    s.method->'path'->-1->>'call_id' AS method_call,
    CASE WHEN s.kind='processing' OR s.purpose='processing' THEN a.kind
         WHEN s.kind='sharing' THEN s.purpose
         WHEN s.scope IN ('format','content','self','via_expert','sale')
      THEN s.scope END AS allowed,
    s.missing OR (a.operation IS NULL AND
      (s.kind='processing' OR coalesce(s.purpose='processing',false))) AS missing,
    CASE WHEN s.kind='sharing' THEN (
        SELECT CASE WHEN d.terms->>'onward'='true' THEN 'permitted' ELSE 'self' END
          FROM knowledge_share d
         WHERE d.share_id=s.authorization_id AND d.revision=s.revision)
        ELSE s.scope END AS terms,a.operation,a.rule,s.renditions,
    s.authorization_id AS grant_key
  FROM scoped s LEFT JOIN reading_attempt a ON
    EXISTS (SELECT FROM user_data_version v WHERE v.id=a.version_id
      AND v.item_id=s.material_id AND v.version_no=s.version_no)
    AND ((s.kind='processing' AND a.basis=s.authorization_id)
       OR (s.kind='run' AND s.purpose='processing' AND a.grant_id=s.authorization_id))
), evidence AS (
  SELECT g.*,NULL::text AS call_ref FROM rights g
  UNION ALL
  SELECT r.id,r.at,r.app,
    CASE WHEN r.operation=ANY(CAST(:content AS text[])) THEN 'read'
         WHEN r.operation='format' THEN 'format' ELSE 'check' END,
    r.version_no,coalesce(g.current,'unverified'),coalesce(h.revision,g.revision),
    coalesce(h.expires_at,g.until),
    r.operation,g.basis,coalesce(g.ref,r.reading->>'task'),g.method_call,
    CASE WHEN h.share_id IS NOT NULL THEN r.reading->>'reading'
         WHEN r.reading->>'kind' IN
        ('pages','facts','run_facts','table','lines','passages','organization')
         THEN r.reading->>'kind' WHEN r.operation='process' THEN g.allowed
         ELSE r.operation END,
    (r.version_no IS NULL OR g.id IS NULL OR g.missing),
    CASE WHEN h.share_id IS NULL THEN g.terms
         WHEN h.terms->>'onward'='true' THEN 'permitted' ELSE 'self' END,
    g.operation,g.rule,
    CASE WHEN h.share_id IS NOT NULL THEN jsonb_build_array(
        jsonb_build_object('kind',r.reading->>'reading','revision',
                      r.reading->'pin'->'revision'))
        ELSE coalesce(g.renditions,'[]'::jsonb) END,g.grant_key,
    CASE WHEN r.reader LIKE 'function:%' THEN substr(r.reader,10) ELSE r.id::text END
  FROM user_data_read r
  LEFT JOIN knowledge_share h ON h.share_id::text=r.reading->>'share'
     AND h.revision::text=r.reading->>'revision' AND h.recipient=r.reader
     AND h.pins->(r.reading->>'reading')=r.reading->'pin'
     AND EXISTS(SELECT FROM user_data_version v WHERE v.id=h.edition
         AND v.item_id=r.item_id AND v.version_no=r.version_no AND v.sha256=r.sha256)
  LEFT JOIN rights g ON g.version=r.version_no AND (
    (g.purpose='sharing' AND h.share_id=g.id) OR
    (g.id=r.grant_id AND g.kind='binding') OR
    (r.grant_id IS NULL AND g.purpose='holding' AND g.id::text=r.reading->>'holding')
  )
  WHERE r.item_id=:material AND (r.version_no=:version OR r.version_no IS NULL)
    AND (h.sender=:subject OR r.beneficiary=:subject OR
      (r.grant_id IS NULL AND r.reader=:subject
          AND (r.operation IN ('owner-download','format') OR r.reading IS NOT NULL)))
), filtered AS (
 SELECT * FROM evidence WHERE CAST(:by AS text) IS NULL OR
   (:by='material' AND CAST(:material AS text)=:match) OR
   (:by='authorization' AND grant_key::text=:match) OR
   (:by='task' AND ref=:match) OR
   (:by='call' AND (operation::text=:match OR call_ref=:match OR method_call=:match OR
     (kind IN ('check','read','format') AND id::text=:match)))
)
SELECT id,at,kind,version,app,purpose,basis,grant_key AS "authorization",
   revision,allowed,current,until,missing,operation,rule,renditions,
   CASE WHEN terms='self' THEN 'denied' WHEN terms='permitted' THEN 'permitted'
        ELSE 'unverified' END AS transfer,
   CASE WHEN length(ref)=36 AND ref ~ '^[0-9a-f-]+$' THEN ref
        WHEN ref IS NOT NULL
        THEN '…'||left(md5(CAST(:case AS text)||ref),10) END AS task,
   CASE WHEN coalesce(method_call,call_ref)
     ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
        THEN coalesce(method_call,call_ref)::uuid END AS call
 FROM filtered WHERE CAST(:after AS uuid) IS NULL OR
   (at,id)<(SELECT at,id FROM filtered WHERE id=:after)
 ORDER BY at DESC,id DESC LIMIT :size
"""
)


async def history(a: Assigned, case: UUID, query: model.Find) -> model.History:
    async with a.db.begin():
        await a.source(case, query.revision, "access_review")
        scope, subject = (await scopes(a, case, model.Position()))[0]
        now = datetime.now(UTC)
        result = await a.db.execute(
            _HISTORY,
            dict(
                view="audit",
                subject=subject,
                material=scope.material,
                version=scope.version,
                kind=None,
                specific=None,
                until=None,
                now=now,
                case=str(case),
                by=query.by,
                match=query.match,
                after=query.after,
                content=CONTENT_READS,
                size=query.limit + 1,
            ),
        )
        rows = result.mappings().all()
        if query.after and not rows:
            raise NotFoundError()
        items = [model.Entry.model_validate(row) for row in rows[: query.limit]]
        return model.History(
            scope=scope,
            checked_at=now,
            items=items,
            after=items[-1].id if len(rows) > query.limit else None,
        )
