"""Only the live assignee may supplement a public original in the existing desk."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from original_sample import report_origin
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_identity_db import send
from test_public_originals_db import open_world as open_world
from test_user_data import CSV

from app.application.dto.origin_review import Confirm, Proposal
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.original_evidence import Origin
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.domain.user_data import UserDataError
from app.domain.user_library import Description
from app.infrastructure.repositories import auth_user
from app.infrastructure.repositories.origin_review import OriginReview


async def assigned(db, monkeypatch, state="origin_review"):
    monkeypatch.setattr(
        auth_user, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    issuer = "https://identity.example.test"
    role = "knowbase.intake"
    account = await auth_user.SqlUserDirectory().upsert(
        issuer=issuer,
        subject="examiner",
        organization="sunmoon-staff",
        surface="admin",
        username="examiner",
        email=None,
        display_name="examiner",
        roles=[role],
        scopes=[],
    )
    actor = Principal(
        issuer=issuer,
        subject="examiner",
        actor_type="user",
        surface="admin",
        audience="knowbase-admin",
        actor_id=account["id"],
        app="knowbase",
        session_epoch=account["session_epoch"],
        roles=(role,),
        authenticated_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        policy_version=VERSION,
    )
    case = await sql(
        db,
        """UPDATE data_case SET assignee=:actor,assigned_epoch=:epoch,
              revision=revision+1 WHERE source_state=:state RETURNING id""",
        state=state,
        actor=actor.actor_id,
        epoch=actor.session_epoch,
    )
    assert case
    return case, actor


async def pending(world):
    proof = Origin(
        kind="bulletin",
        issuer="market",
        publication="fruit-11",
        revision="A",
        evidence="notice-11",
        handoff=uuid4(),
        dimensions={"market": "市场", "series": "果品", "business_date": "2026-11-18"},
    )
    with pytest.raises(UserDataError, match="check delivery evidence"):
        await send(world, proof, desc=Description(doc_type="other_text"))
    return proof


def supplement():
    return Proposal(
        operation=uuid4(),
        revision=2,
        action="supplement",
        additions={"session": "上午"},
        evidence="市场甲公告第 2 行",
        reason="原公告标明场次",
    )


async def test_review_assignment_preview_commit_and_recheck(
    db, open_world, monkeypatch
):
    await pending(open_world)
    case, user = await assigned(db, monkeypatch)
    uploads = open_world.lib.uploads
    req = supplement()
    async with db() as session:
        service = OriginReview(session, user, uploads)
        for other in (
            user.model_copy(update={"actor_id": uuid4()}),
            user.model_copy(update={"session_epoch": 999}),
            user.model_copy(update={"roles": ("knowbase.supervisor",)}),
        ):
            with pytest.raises((NotFoundError, ForbiddenError)):
                await OriginReview(session, other, uploads).current(case, 2)
        with pytest.raises(AppException):
            await service.current(case, 1)
        with pytest.raises(AppException):
            await service.assess(
                case, req.model_copy(update={"additions": {"issuer": "other"}})
            )
        preview, _ = await service.assess(case, req)
        assert preview.review.missing == ["session"] and preview.outcome == "new"
        data = Confirm(**req.model_dump(), preview=preview.preview)
        with pytest.raises(AppException, match="Request rejected"):
            await service.decide(case, data.model_copy(update={"reason": "changed"}))
    assert await sql(db, "select count(*) from user_data_item") == 0

    async def submit():
        async with db() as s:
            return await OriginReview(s, user, uploads).decide(case, data)

    a, b = await asyncio.gather(submit(), submit())
    assert a == b and a.version == 1 and a.material
    assert await sql(db, "select count(*) from user_data_item") == 1
    assert (
        await sql(db, "select count(distinct object_key) from knowledge_arrival") == 1
    )
    async with db() as s:
        service = OriginReview(s, user, uploads)
        assert await service.receipt(req.operation) == a
        with pytest.raises(AppException):
            await service.decide(case, data.model_copy(update={"reason": "different"}))
        with pytest.raises(NotFoundError):
            await service.current(case, 2)
        with pytest.raises(NotFoundError):
            await OriginReview(
                s, user.model_copy(update={"actor_id": uuid4()}), uploads
            ).receipt(req.operation)


async def test_conflict_can_only_be_returned_and_earlier_citation_is_unchanged(
    db, open_world, monkeypatch
):
    original = await send(open_world, report_origin())
    await open_world.lib.add_public_references(
        "knowfeed", original[0].id, 1, [("alice", "ref")]
    )
    with pytest.raises(UserDataError):
        await send(open_world, report_origin(handoff=uuid4()), data=CSV + b"99,00\\n")
    case, user = await assigned(db, monkeypatch)
    req = supplement().model_copy(update={"additions": {}})
    async with db() as s:
        service = OriginReview(s, user, open_world.lib.uploads)
        with pytest.raises(AppException):
            await service.assess(case, req)
        req = req.model_copy(update={"action": "return"})
        assessment, _ = await service.assess(case, req)
        old = assessment.review.prior
        assert old and old.material == UUID(original[0].id) and old.references == 1
        data = Confirm(**req.model_dump(), preview=assessment.preview)
        receipt = await service.decide(case, data)
        assert receipt.outcome == "return" and not receipt.version
    assert await sql(db, "select count(*) from user_data_version") == 1
    assert await sql(db, "select count(*) from knowledge_arrival") == 2


async def test_new_delivery_between_preview_and_commit_requires_new_comparison(
    db, open_world, monkeypatch
):
    proof = await pending(open_world)
    case, user = await assigned(db, monkeypatch)
    req = supplement()
    async with db() as s:
        assessment, _ = await OriginReview(s, user, open_world.lib.uploads).assess(
            case, req
        )
    direct = proof.model_copy(
        update={"handoff": uuid4(), "dimensions": proof.dimensions | req.additions}
    )
    await send(open_world, direct, desc=Description(doc_type="other_text"))
    async with db() as s:
        service = OriginReview(s, user, open_world.lib.uploads)
        with pytest.raises(AppException) as error:
            await service.decide(
                case, Confirm(**req.model_dump(), preview=assessment.preview)
            )
        assert error.value.code == "review_changed"
        updated, _ = await service.assess(case, req)
        assert updated.outcome == "forward" and updated.review.prior
    assert await sql(db, "select count(*) from knowledge_review") == 0


async def test_explicit_predecessor_resolves_revision_without_moving_the_old_binding(
    db, open_world, monkeypatch
):
    item, old, _ = await send(open_world, report_origin())
    await open_world.lib.add_public_references(
        "knowfeed", item.id, 1, [("alice", "original")]
    )
    new = report_origin(revision=2).model_copy(update={"corrects": None})
    with pytest.raises(UserDataError):
        await send(open_world, new, data=CSV + b"20,300\n")
    case, user = await assigned(db, monkeypatch)
    req = supplement().model_copy(update={"additions": {"corrects": "1"}})
    async with db() as s:
        service = OriginReview(s, user, open_world.lib.uploads)
        check, _ = await service.assess(case, req)
        assert (
            check.outcome == "correction"
            and check.review.prior
            and check.review.prior.references == 1
        )
        receipt = await service.decide(
            case, Confirm(**req.model_dump(), preview=check.preview)
        )
        assert receipt.material == UUID(item.id) and receipt.version == 2
    assert [v.id for v in await open_world.lib.versions("alice", item.id)] == [old.id]
    assert (await open_world.lib.sources("alice", item.id, 1, None, 0)).corrected
    assert (
        await sql(
            db, "SELECT count(*) FROM reading_correction WHERE kind='publication'"
        )
        == 1
    )


async def test_staged_object_change_blocks_acceptance(db, open_world, monkeypatch):
    await pending(open_world)
    case, user = await assigned(db, monkeypatch)
    req = supplement()
    async with db() as s:
        service = OriginReview(s, user, open_world.lib.uploads)
        check, _ = await service.assess(case, req)
    key = await sql(db, "select object_key from knowledge_arrival")
    await open_world.lib.objects.put(key, b"other", "text/plain")
    async with db() as s:
        with pytest.raises(AppException) as err:
            await OriginReview(s, user, open_world.lib.uploads).decide(
                case, Confirm(**req.model_dump(), preview=check.preview)
            )
        assert err.value.code == "original_changed"
    assert await sql(db, "select count(*) from user_data_version") == 0
    assert await sql(db, "select count(*) from knowledge_review") == 0


@pytest.mark.parametrize(
    "kind,allowed", [("observation", True), ("not_published", False)]
)
async def test_review_uses_the_released_positions_not_a_list_of_sample_fields(
    db, open_world, monkeypatch, kind, allowed
):
    terms = {
        "object": "S-6",
        "metric": "humidity",
        "observed_at": "2026-12-11T13:00:00+08:00",
    }
    pending_proof = Origin(
        kind=kind,
        issuer="agency",
        publication="entry-45",
        revision="1",
        handoff=uuid4(),
        evidence="page-1",
        dimensions=terms,
    )
    with pytest.raises(UserDataError):
        await send(open_world, pending_proof, desc=Description(doc_type="other_table"))
    case, actor = await assigned(db, monkeypatch)
    request = supplement().model_copy(update={"additions": {"basis": "instant"}})
    async with db() as session:
        service = OriginReview(session, actor, open_world.lib.uploads)
        _, info = await service.current(case, 2)
        assert info.can_supplement is allowed
        assert info.policy == "2" and info.kind == kind
        if allowed:
            assert info.missing == ["basis"]
            preview, _ = await service.assess(case, request)
            assert preview.review.normalized["observed_at"] == "2026-12-11T05:00:00Z"
            assert preview.review.incoming.fields["observed_at"] == terms["observed_at"]
            receipt = await service.decide(
                case, Confirm(**request.model_dump(), preview=preview.preview)
            )
            assert receipt.outcome == "new"
        else:
            with pytest.raises(AppException):
                await service.assess(case, request)
    assert await sql(db, "select count(*) from user_data_item") == int(allowed)
    assert await sql(db, "select count(*) from user_data_read") == 0
