"""A delivered table has positions. The steward verifies which records they evidence."""

import asyncio
import hashlib
from datetime import date
from uuid import uuid4

import pytest
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_identity_db import send
from test_origin_review_db import assigned
from test_public_originals_db import World
from test_public_originals_db import open_world as open_world
from test_table_format import workbook

from app.application.dto.member_review import Confirm, Proposal
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.library_reader import ReadWindow
from app.domain.original_evidence import Origin
from app.domain.reading_reference import ReadingOffer
from app.domain.table_format import MAIN
from app.domain.user_data import UserDataError
from app.domain.user_library import Description
from app.infrastructure.repositories.member_review import MemberReview
from app.infrastructure.repositories.reading_references import issue, resolve

HEADER = "报价方,场所,品种,等级,时点,场次,口径,金额,单位,编号\n"
FIRST = "甲行,南区,苹果,一级,2026-11-18T10:00:00+08:00,上午,每公斤,5.00,元,a\n"
SECOND = FIRST.replace("一级", "二级").replace(",a\n", ",b\n")
THIRD = FIRST.replace("上午", "加场").replace(",a\n", ",c\n")
FOURTH = FIRST.replace("甲行", "乙行")
TABLE = (HEADER + FIRST + SECOND + THIRD + FOURTH).encode()


def bulletin(issuer: str = "报社甲", day: int = 18) -> Origin:
    return Origin(
        handoff=uuid4(),
        kind="bulletin",
        issuer=issuer,
        publication=f"issue-{day}",
        revision="r1",
        evidence="发布档案第一版",
        dimensions={
            "market": "南区",
            "series": "果品价格",
            "session": "全日",
            "business_date": date(2026, 11, day).isoformat(),
        },
    )


async def publish(
    world: World, origin: Origin, data: bytes = TABLE, channel: str = "source"
) -> str:
    description = Description(
        doc_type="other_table",
        disclosed_on=date(2026, 11, 20 if origin.correction else 19),
    )
    _, version, _ = await send(world, origin, channel, data=data, desc=description)
    assert version.id
    return version.id


async def test_one_publication_has_one_review_of_its_members(db, open_world):
    original = bulletin()
    version = await publish(open_world, original)
    forwarded = await publish(
        open_world, original.model_copy(update={"handoff": uuid4()}), channel="relay"
    )
    assert version == forwarded
    assert await sql(db, "SELECT count(*) FROM user_data_item") == 1
    assert await sql(db, "SELECT count(*) FROM knowledge_arrival") == 2
    assert (
        await sql(
            db, "SELECT count(*) FROM data_case WHERE source_state='member_review'"
        )
        == 1
    )


FIELDS = (
    "originator",
    "market",
    "object",
    "grade",
    "instant",
    "session",
    "basis",
    "value",
    "unit",
    "number",
)


def proposal(*, revision=2, kind="quotation", fields=FIELDS):
    return Proposal(
        revision=revision,
        operation=uuid4(),
        sheet=0,
        kind=kind,
        columns={k: i for i, k in enumerate(fields) if k},
        reason="按原机构发布的表头和发布号核对",
    )


async def comparison(db, world, actor, case, form):
    async with db() as s:
        preview, _ = await MemberReview(s, actor, world.lib.uploads).assess(case, form)
    return preview, Confirm(
        **form.model_dump(), preview=preview.preview, confirm=not preview.issues
    )


async def decide(db, world, actor, case, request):
    async with db() as s:
        return await MemberReview(s, actor, world.lib.uploads).decide(case, request)


async def claim_next(db, actor):
    return await sql(
        db,
        """UPDATE data_case SET assignee=:actor,assigned_epoch=:epoch,
        revision=revision+1 WHERE source_state='member_review' AND assignee IS NULL
        AND closed_at IS NULL RETURNING id""",
        actor=actor.actor_id,
        epoch=actor.session_epoch,
    )


async def test_each_quote_keeps_its_identity_and_evidence_on_reorder(
    db, open_world, monkeypatch
):
    origin = bulletin()
    v1 = await publish(open_world, origin)
    case, actor = await assigned(db, monkeypatch, "member_review")
    preview, req = await comparison(db, open_world, actor, case, proposal())
    assert not preview.issues and preview.total == 4
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 0

    async def submit():
        return await decide(db, open_world, actor, case, req)

    a, b = await asyncio.gather(submit(), submit())
    assert a == b and a.confirmed and a.new == 4
    async with db() as s:
        service = MemberReview(s, actor, open_world.lib.uploads)
        assert await service.receipt(req.operation) == a
        with pytest.raises(AppException):
            await service.decide(case, req.model_copy(update={"reason": "changed"}))
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 4
    change = origin.model_copy(
        update=dict(handoff=uuid4(), revision="r2", correction=True, corrects="r1")
    )
    v2 = await publish(
        open_world,
        change,
        (HEADER + SECOND + FOURTH + THIRD + FIRST.replace("5.00", "4.99")).encode(),
    )
    case = await claim_next(db, actor)
    preview, req = await comparison(db, open_world, actor, case, proposal())
    assert not preview.issues and preview.corrected == 1 and preview.same == 3
    await decide(db, open_world, actor, case, req)
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 4
    assert (
        await sql(
            db,
            """SELECT count(*) FROM knowledge_member m
            JOIN knowledge_member old ON m.previous=old.id AND m.fact_id=old.fact_id
            WHERE m.version_id=:v2 AND old.version_id=:v1""",
            v1=v1,
            v2=v2,
        )
        == 4
    )
    assert (
        await sql(
            db,
            """SELECT old.evidence->>'value' FROM knowledge_member m
            JOIN knowledge_member old ON m.previous=old.id
            WHERE m.position=5 AND old.position=2 AND m.evidence->>'value'='4.99'""",
        )
        == "5.00"
    )
    await publish(open_world, bulletin(day=19), TABLE.replace(b"11-18", b"11-19"))
    case = await claim_next(db, actor)
    _, req = await comparison(db, open_world, actor, case, proposal())
    assert (await decide(db, open_world, actor, case, req)).new == 4
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 8


async def test_incomplete_evidence_is_pending_until_correct_binding(
    db, open_world, monkeypatch
):
    await publish(open_world, bulletin())
    case, actor = await assigned(db, monkeypatch, "member_review")
    fields = tuple(k if k not in ("grade", "session") else "" for k in FIELDS)
    preview, req = await comparison(
        db, open_world, actor, case, proposal(fields=fields)
    )
    assert (
        preview.issues["missing:grade"] == 4 and preview.issues["missing:session"] == 4
    )
    with pytest.raises(AppException):
        await decide(
            db, open_world, actor, case, req.model_copy(update={"confirm": True})
        )
    saved = await decide(db, open_world, actor, case, req)
    assert not saved.confirmed and saved.revision == 3
    assert (
        await sql(db, "SELECT closed_at FROM data_case WHERE id=:id", id=case) is None
    )
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 0
    async with db() as s:
        reviewed = await MemberReview(s, actor, open_world.lib.uploads).inspect(
            case, 3, 0
        )
        assert reviewed.view.last == saved
    _, ready = await comparison(db, open_world, actor, case, proposal(revision=3))
    await sql(db, "UPDATE auth_user SET active=false WHERE id=:id", id=actor.actor_id)
    epoch = await sql(
        db,
        "UPDATE auth_user SET active=true WHERE id=:id RETURNING session_epoch",
        id=actor.actor_id,
    )
    assert epoch is not None and actor.session_epoch and epoch > actor.session_epoch
    with pytest.raises(NotFoundError):
        await decide(db, open_world, actor, case, ready)
    async with db() as s:
        with pytest.raises(NotFoundError):
            await MemberReview(s, actor, open_world.lib.uploads).receipt(req.operation)
    assert await sql(db, "SELECT count(*) FROM knowledge_member") == 0


OBS_FIELDS = ("instant", "value", "unit", "object", "metric", "basis", "originator")
OBS_HEADER = "when,T,scale,site,series,interval,observer\n"


def air(day: int, value: str, method: str = "instant") -> str:
    return (
        f"2026-11-{day}T08:00:00+08:00,{value},℃,site-1,"
        f"temperature,{method},station-7\n"
    )


def sequence() -> Origin:
    return Origin(
        kind="series",
        issuer="climate institute",
        handoff=uuid4(),
        publication="A-19",
        revision="r1",
        evidence="station logs",
        dimensions=dict(
            object="site-1", metric="temperature", basis="instant", frequency="P1D"
        ),
    )


async def test_members_follow_publication_not_delivery_and_preserve_gaps(
    db, open_world, monkeypatch
):
    origin = sequence()
    await publish(
        open_world,
        origin,
        (OBS_HEADER + air(16, "5") + air(17, "7") + air(18, "")).encode(),
    )
    case, actor = await assigned(db, monkeypatch, "member_review")

    async def accept(case):
        proposal1 = proposal(kind="measurement", fields=OBS_FIELDS)
        preview, req = await comparison(db, open_world, actor, case, proposal1)
        assert not preview.issues
        return await decide(db, open_world, actor, case, req)

    first = await accept(case)
    assert first.new == 3 and first.empty == 1
    second_data = (OBS_HEADER + air(19, "0") + air(18, "") + air(16, "5")).encode()
    change = origin.model_copy(
        update=dict(handoff=uuid4(), revision="r2", correction=True, corrects="r1")
    )
    await publish(open_world, change, second_data)
    second = await accept(await claim_next(db, actor))
    assert second.omitted == second.empty == second.new == 1 and second.same == 2
    assert await sql(db, "SELECT count(*) FROM knowledge_member") == 6
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 4
    assert (
        await sql(
            db, "SELECT count(*) FROM knowledge_member WHERE evidence->>'value' IS NULL"
        )
        == 2
    )
    assert (
        await sql(
            db, "SELECT count(*) FROM knowledge_member WHERE evidence->>'value'='0'"
        )
        == 1
    )
    for method in ("instant", "mean/PT1H"):
        proof = Origin(
            kind="observation",
            issuer="climate institute",
            handoff=uuid4(),
            publication="O-" + method,
            revision="v1",
            evidence="observation ticket",
            dimensions=dict(
                object="site-1",
                metric="temperature",
                basis=method,
                observed_at="2026-11-16T00:00:00Z",
            ),
        )
        await publish(open_world, proof, (OBS_HEADER + air(16, "5", method)).encode())
        receipt = await accept(await claim_next(db, actor))
        assert receipt.new == int(method != "instant")
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 5


async def test_independent_tables_cannot_race_to_replace_a_value(
    db, open_world, monkeypatch
):
    await publish(open_world, bulletin())
    a, actor = await assigned(db, monkeypatch, "member_review")
    await publish(
        open_world, bulletin("new publisher"), TABLE.replace(b"5.00", b"99.00")
    )
    b = await claim_next(db, actor)
    _, left = await comparison(db, open_world, actor, a, proposal())
    _, right = await comparison(db, open_world, actor, b, proposal())
    outcomes = await asyncio.gather(
        decide(db, open_world, actor, a, left),
        decide(db, open_world, actor, b, right),
        return_exceptions=True,
    )
    errors = [
        (case, error)
        for case, error in zip([a, b], outcomes, strict=True)
        if isinstance(error, AppException)
    ]
    assert len(errors) == 1 and errors[0][1].code == "review_changed"
    assert await sql(db, "SELECT count(*) FROM knowledge_member") == 4
    preview, _ = await comparison(db, open_world, actor, errors[0][0], proposal())
    assert preview.issues == {"conflict:value": 4}
    assert await sql(db, "SELECT count(*) FROM knowledge_member_review") == 1


async def test_number_scope_and_missing_tokens_across_pages(
    db, open_world, monkeypatch
):
    many = "".join(FIRST.replace(",a\n", f",q{i}\n") for i in range(24))
    data = (HEADER + many + FIRST.replace(",a\n", ",q1\n")).encode()
    await publish(open_world, bulletin(), data)
    case, actor = await assigned(db, monkeypatch, "member_review")
    preview, _ = await comparison(db, open_world, actor, case, proposal())
    assert len(preview.rows) == 20 and preview.issues == {"duplicate:number": 2}
    preview, _ = await comparison(
        db, open_world, actor, case, proposal(fields=FIELDS[:-1])
    )
    assert preview.issues == {"missing:number": 25}
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 0


async def test_read_and_cite_only_the_held_position_even_after_correction(
    db, open_world, monkeypatch
):
    origin = bulletin()
    v1 = await publish(open_world, origin)
    case, actor = await assigned(db, monkeypatch, "member_review")
    item = str(
        await sql(db, "SELECT item_id FROM user_data_version WHERE id=:id", id=v1)
    )
    lib = open_world.lib
    [held] = await lib.add_public_references(
        "knowfeed", item, 1, [("reader", "need-v1")]
    )

    async def unexpected(*args):
        raise AssertionError("original table only")

    window = ReadWindow(sha256=hashlib.sha256(TABLE).hexdigest(), sort=3, limit=2)

    async def original():
        return await lib.read_window("reader", item, 1, window, unexpected, held.id)

    assert (await original()).members == "pending"
    _, request = await comparison(db, open_world, actor, case, proposal())
    await decide(db, open_world, actor, case, request)
    result = await original()
    assert result.members and result.members != "pending" and result.members.total == 4
    assert len(result.rows) == 2
    row = result.rows[0]
    assert row.member and not row.member.corrected and row.number == 2
    assert row.values[result.members.value_column] == "5.00"
    assert row.values[result.members.unit_column] == "元"
    pins = await sql(
        db,
        "SELECT reading->'members' FROM user_data_read WHERE id=:id",
        id=result.read_id,
    )
    assert pins == {str(r.number): str(r.member.id) for r in result.rows if r.member}
    req = ReadingOffer(
        read_id=result.read_id,
        number=row.number,
        start=None,
        end=None,
        operation=uuid4(),
        purpose="work",
    )
    async with db() as s:
        receipt = await issue(s, "reader", req)
    change = origin.model_copy(
        update=dict(handoff=uuid4(), revision="r2", correction=True, corrects="r1")
    )
    new_data = (
        HEADER + SECOND + THIRD + FOURTH + FIRST.replace("5.00", "4.99")
    ).encode()
    await publish(open_world, change, new_data)
    b = await claim_next(db, actor)
    _, ready = await comparison(db, open_world, actor, b, proposal())
    await decide(db, open_world, actor, b, ready)
    assert (await original()).rows == result.rows
    async with db() as s:
        reference = await resolve(s, "reader", receipt.reference)
        assert reference.version_no == 1 and reference.number == 2
        with pytest.raises(NotFoundError):
            await resolve(s, "someone", receipt.reference)
    new_query = ReadWindow(sha256=hashlib.sha256(new_data).hexdigest(), seek=5)
    with pytest.raises(UserDataError):
        await lib.read_window("reader", item, 2, new_query, unexpected, held.id)
    [updated] = await lib.add_public_references(
        "knowfeed", item, 2, [("reader", "need-v2")]
    )
    latest = await lib.read_window("reader", item, 2, new_query, unexpected, updated.id)
    revised = next(r.member for r in latest.rows if r.number == 5)
    assert (
        revised
        and revised.corrected
        and revised.fact == row.member.fact
        and revised.id != row.member.id
    )
    await sql(
        db,
        "UPDATE user_data_holding SET ended_at=clock_timestamp() WHERE id=:id",
        id=held.id,
    )
    async with db() as s:
        with pytest.raises(NotFoundError):
            await resolve(s, "reader", receipt.reference)


async def test_workbook_formula_and_cached_value_cannot_supply_a_price(
    db, open_world, monkeypatch
):
    def cells(s: str):
        return "".join(
            '<c t="inlineStr"><is><t>' + v + "</t></is></c>"
            for v in s.strip().split(",")
        )

    xml = (
        f'<worksheet xmlns="{MAIN[1:-1]}"><sheetData><row>{cells(HEADER)}</row>'
        f'<row r="11">{cells(FIRST)}</row></sheetData></worksheet>'
    )
    raw = workbook(sheet=xml.replace(cells("5.00"), "<c><f>2+3</f><v>5</v></c>"))
    await open_world.lib.deliver_public_with_receipt(
        "knowfeed",
        "exchange",
        "xls",
        "market.xlsx",
        raw,
        Description(doc_type="other_table"),
        origin=bulletin(),
    )
    case, actor = await assigned(db, monkeypatch, "member_review")
    preview, _ = await comparison(db, open_world, actor, case, proposal())
    assert preview.issues == {"invalid:value": 1}
    assert preview.rows[0].position == 11 and preview.rows[0].value is None
    assert await sql(db, "SELECT count(*) FROM knowledge_fact") == 0


async def test_prior_required_and_units_do_not_change_by_accident(
    db, open_world, monkeypatch
):
    origin = bulletin()
    await publish(open_world, origin)
    case, actor = await assigned(db, monkeypatch, "member_review")
    correction = origin.model_copy(
        update=dict(handoff=uuid4(), revision="r2", correction=True, corrects="r1")
    )
    await publish(open_world, correction, TABLE.replace("元".encode(), "分".encode()))
    other = await claim_next(db, actor)
    preview, _ = await comparison(db, open_world, actor, other, proposal())
    assert preview.issues == {"prior_pending": 1}
    _, ready = await comparison(db, open_world, actor, case, proposal())
    await decide(db, open_world, actor, case, ready)
    preview, _ = await comparison(db, open_world, actor, other, proposal())
    assert preview.issues == {"conflict:unit": 4}
    assert await sql(db, "SELECT count(*) FROM knowledge_member") == 4
    bad = proposal()
    bad.columns["grade"] = bad.columns["market"]
    with pytest.raises(UserDataError):
        await comparison(db, open_world, actor, other, bad)
