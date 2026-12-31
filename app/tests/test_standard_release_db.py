"""Rule approval covers a specific successful trial and exact affected copies."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_standard_fields_db import BASE, correct
from test_standard_work_db import (
    RECEIPT,
    SAVE,
    TRY,
    allow,
    counts,
    prepare,
    submit,
    trial,
)
from test_user_facts_db import world as world

from app.application.dto.standard_check import PATH, StandardCheck
from app.application.errors.exceptions import ServiceUnavailableError
from app.infrastructure.external import standard_staff

IMPACT = BASE + "/impact/"
REVIEW = BASE + "/reviews"
RELEASE = BASE + "/releases"


async def proposed(editor, db, world, monkeypatch, *, all_subjects=False):
    client, actor = editor
    change = await prepare(editor, db, world, monkeypatch)
    if all_subjects:
        rule = change["rule"]
        assert isinstance(rule, dict)
        rule["subject"] = None
    await allow(db, actor)
    draft = await submit(client, SAVE, change)
    result = await submit(client, TRY, trial(draft))
    assert result["passed"]
    return draft, result


async def impact(client, draft):
    result = await client.get(IMPACT + draft["draft"])
    assert result.status_code == 200, result.text
    return result.json()


def check(scope, **changes):
    return dict(
        operation=str(uuid4()),
        draft=scope["draft"],
        version=scope["version"],
        base=scope["base"],
        digest=scope["digest"],
        trial=scope["trial"],
        scope=scope["scope"],
        reason="已核原始合并利润表、期间与试算",
        **changes,
    )


async def test_review_requires_an_independent_reviewer(editor, db, world, monkeypatch):
    client, actor = editor
    draft, result = await proposed(editor, db, world, monkeypatch)
    before = await counts(db)
    scope = await impact(client, draft)
    assert scope["trial"] == result["operation"]
    assert not scope["can_review"] and not scope["can_publish"]
    [entry] = scope["items"]
    assert entry["version"] == entry["edition"] == 1 and entry["reading"] == "table"
    assert entry["table_digest"] == draft["table_digest"]
    await sql(
        db,
        "UPDATE standard_authority SET can_review=true WHERE subject=:s",
        s=actor.subject,
    )
    res = await client.post(REVIEW, json=check(scope, accept=True))
    assert res.status_code == 403, res.text
    assert await counts(db) == before
    assert not await sql(db, "SELECT count(*) FROM standard_work WHERE kind='review'")


async def operator(db, user, subject="verifier", *, review=True, publish=False):
    user.issuer = "https://id.test"
    user.subject = subject
    await sql(
        db,
        """
        INSERT INTO standard_authority(subject,can_review,can_publish)
        VALUES(:s,:r,:p)
    """,
        s=subject,
        r=review,
        p=publish,
    )


@pytest.fixture
def registry(monkeypatch):
    replies = []

    class Service:
        calls = replies
        eligible = True
        mismatch = False
        delay = 0
        available = True

        async def request_json(self, method, path, *, operation_id, json_body):
            assert method == "POST" and path == PATH
            check = StandardCheck.model_validate(json_body)
            assert operation_id == str(check.trial)
            replies.append(check)
            if not self.available:
                raise ServiceUnavailableError()
            return dict(
                eligible=self.eligible,
                request="0" * 64 if self.mismatch else check.digest(),
                revisions=list(range(1, len(check.participants) + 1))
                if self.eligible
                else [],
                checked_at=datetime.now(UTC) - timedelta(seconds=self.delay),
            )

    service = Service()
    monkeypatch.setattr(standard_staff, "service_client", lambda *args: service)
    return service


async def test_competing_reviews_bind_all_public_versions_and_recheck_the_scope(
    editor, db, world, monkeypatch, registry
):
    client, user = editor
    draft, result = await proposed(editor, db, world, monkeypatch, all_subjects=True)
    await operator(db, user)
    one = await impact(client, draft)
    assert one["can_review"] and one["total"] == 1
    await world.publish("600060.SH", 920, 900, 700)
    await correct(world, "600060.SH")
    hidden, _, _ = await world.publish("600099.SH", 321, 10, 100)
    await sql(
        db, "UPDATE user_data_item SET disabled_at=now() WHERE id=:id", id=hidden.id
    )
    before = await counts(db)
    stale = await client.post(REVIEW, json=check(one, accept=True))
    assert stale.status_code == 409
    current = await impact(client, draft)
    assert current["scope"] != one["scope"] and current["total"] == 3
    assert sorted((t["subject"], t["version"]) for t in current["items"]) == [
        ("600060.SH", 1),
        ("600060.SH", 2),
        ("600519.SH", 1),
    ]
    for entry in current["items"]:
        assert entry["periods"] == ["2025-12-31"]
    req = check(current, accept=True)
    assert (await client.post(REVIEW, json=req | {"reason": ""})).status_code == 422
    assert (
        await client.post(REVIEW, json=req | {"trial": str(uuid4())})
    ).status_code == 409
    assert (await client.post(REVIEW, json=req | {"actor": "any"})).status_code == 422
    a, b = await asyncio.gather(*(submit(client, REVIEW, req) for _ in range(2)))
    assert a == b and a["kind"] == "review" and a["accept"] and a["total"] == 3
    assert registry.calls[-1].participants == ("editor",)
    assert (await client.get(RECEIPT + a["operation"])).json() == a
    assert (await impact(client, draft))["review"] == a
    assert (await client.post(REVIEW, json=req | {"accept": False})).status_code == 409
    assert (
        await client.post(REVIEW, json=check(current, accept=False))
    ).status_code == 409
    await operator(db, user, "second")
    assert (await client.get(RECEIPT + a["operation"])).status_code == 404
    assert await counts(db) == before
    assert (
        await sql(
            db, "SELECT count(*) FROM standard_work WHERE verification IS NOT NULL"
        )
        == 1
    )
    scripts = [
        next((ROOT / "alembic/versions").glob(f"*_{n}_*.py")) for n in ("0058", "0057")
    ]
    with pytest.raises(DBAPIError, match="cannot discard standard review"):
        async with db.begin() as session:
            await (await session.connection()).run_sync(_run, scripts, "downgrade")
    user.subject = "verifier"
    await sql(db, "DELETE FROM standard_authority")
    assert (await client.get(RECEIPT + a["operation"])).status_code == 403
    assert (await client.post(REVIEW, json=req)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM standard_work") == 3


async def test_review_does_not_guess_identity_or_fall_back_to_an_old_trial(
    editor, db, world, monkeypatch, registry
):
    client, user = editor
    draft, result = await proposed(editor, db, world, monkeypatch)
    await operator(db, user)
    current = await impact(client, draft)
    req = check(current, accept=False)
    before = await counts(db)
    for field, problem, status in [
        ("eligible", False, 403),
        ("delay", 18, 503),
        ("mismatch", True, 503),
        ("available", False, 503),
    ]:
        valid = getattr(registry, field)
        setattr(registry, field, problem)
        assert not (await impact(client, draft))["can_review"]
        assert (await client.post(REVIEW, json=req)).status_code == status
        setattr(registry, field, valid)
    assert await sql(db, "SELECT count(*) FROM standard_work") == 2
    user.subject = "editor"
    failed = await submit(client, TRY, trial(draft) | {"history": "5"})
    assert not failed["passed"]
    user.subject = "verifier"
    assert (await client.get(IMPACT + draft["draft"])).status_code == 409
    assert (await client.post(REVIEW, json=req)).status_code == 409
    user.subject = "editor"
    await submit(client, TRY, trial(draft))
    user.subject = "verifier"
    assert (await client.post(REVIEW, json=req)).status_code == 409
    current = await impact(client, draft)
    variants = [check(current, accept=x) for x in (False, True)]
    answers = await asyncio.gather(*(client.post(REVIEW, json=r) for r in variants))
    assert sorted(a.status_code for a in answers) == [200, 409]
    [receipt] = [a.json() for a in answers if a.status_code == 200]
    assert (await impact(client, draft))["review"] == receipt
    assert await counts(db) == before
    await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    assert (await client.get(RECEIPT + receipt["operation"])).status_code == 404
    assert (await client.get(IMPACT + draft["draft"])).status_code == 404
    assert await counts(db) == before


@pytest.mark.parametrize("path", ["impact", "review"])
async def test_source_disappears_while_the_staff_check_is_in_flight(
    editor, db, world, monkeypatch, registry, path
):
    client, user = editor
    draft, _ = await proposed(editor, db, world, monkeypatch)
    await operator(db, user)
    scope = await impact(client, draft)
    original = registry.request_json
    before = await counts(db)

    async def disabled(*args, **kwargs):
        await asyncio.wait_for(
            sql(db, "UPDATE user_data_item SET disabled_at=now()"), 3
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", disabled)
    response = await (
        client.get(IMPACT + draft["draft"])
        if path == "impact"
        else client.post(REVIEW, json=check(scope, accept=True))
    )
    assert response.status_code == 404, response.text
    assert "600519" not in response.text
    assert await counts(db) == before
    assert await sql(db, "SELECT count(*) FROM standard_work") == 2
