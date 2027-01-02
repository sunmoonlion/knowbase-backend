"""公开原件存成资料（SDD 0047 第二节，第 2 步 2b）。

只存一份、引用、公开可读、立即完成。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from disposal_support import restrict
from original_sample import report_origin
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_edition_selection_db import publish
from test_freshness_db import POLICY
from test_user_data import CSV, Clock, MemoryObjects

from app.application.services.call_rate import RateLimiter
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_resolution_service import UserResolutionService
from app.application.services.user_run_service import UserRunService
from app.domain.original_evidence import Observation
from app.domain.public_access import PublicGate
from app.domain.user_data import UserDataError
from app.domain.user_library import PUBLIC_OWNER, Description
from app.domain.user_resolution import (
    CONTRACT_VERSION,
    DescriptionKey,
    NeedSpec,
    PeriodRule,
    TaskParams,
)
from app.domain.user_runs import GrantRequestItem, InputPin
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_resolution import (
    SqlUserResolutionRepository,
)
from app.infrastructure.repositories.user_runs import SqlUserRunRepository

ALICE = "alice"
BOB = "bob"
MAOTAI = "600519.SH"
REPORT_2025 = Description(
    subject=MAOTAI,
    doc_type="annual_report",
    period_start=date(2025, 1, 1),
    period_end=date(2025, 12, 31),
    disclosed_on=date(2026, 3, 28),
)
KEY_2025 = DescriptionKey(MAOTAI, "annual_report", date(2025, 1, 1), date(2025, 12, 31))
NEED = NeedSpec(
    key="annual",
    name="年报",
    doc_type="annual_report",
    period=PeriodRule("fixed", date(2025, 1, 1), date(2025, 12, 31)),
    formats=("csv",),
    subject=MAOTAI,
)


@pytest.fixture
async def market_rule(editor, registry, db):
    _, actor = editor
    original = vars(actor).copy()
    try:
        return await publish(editor, db)
    finally:
        vars(actor).clear()
        vars(actor).update(original)


def observed_report(issuer=MAOTAI, revision=1, day=REPORT_2025.disclosed_on):
    released = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    evidence = Observation(
        source="issuer",
        record="register",
        revision=1,
        purposes=("delegation",),
        proof="history",
        changes=tuple(POLICY["changes"]),
        disclosed=released,
        effective=released,
        initial=revision == 1,
        checked=Clock().now,
        since=released,
        through=Clock().now,
    )
    return report_origin(issuer, revision).model_copy(update={"observation": evidence})


class World:
    def __init__(self, db, *, gate: PublicGate) -> None:
        clock = Clock()
        objects = MemoryObjects()
        library = SqlUserLibraryRepository(lambda: db)
        runs = SqlUserRunRepository(lambda: db)
        self.lib = UserLibraryService(library, objects, prefix="p", clock=clock)
        self.runs = UserRunService(
            library, runs, objects, prefix="p", clock=clock, gate=gate
        )
        self.resolver = UserResolutionService(
            SqlUserResolutionRepository(lambda: db),
            library,
            runs,
            clock=clock,
            limiter=RateLimiter(1000),
            gate=gate,
        )

    async def deliver(
        self, content=CSV, references=None, doc="cninfo:1219876543", revision=1
    ):
        m, v, _ = await self.lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            doc,
            "贵州茅台2025年年度报告.csv",
            content,
            REPORT_2025,
            source_url="https://www.cninfo.com.cn/x",
            origin=observed_report(revision=revision),
        )
        return (
            m,
            v,
            await self.lib.add_public_references(
                "knowfeed", m.id, v.version_no, references or []
            ),
        )

    async def resolve(self, subject=ALICE):
        return await self.resolver.resolve(
            subject,
            "knowbench",
            "expert:fa-1@2",
            CONTRACT_VERSION,
            [NEED],
            TaskParams(task_date=date(2026, 10, 27)),
        )


@pytest.fixture
def open_world(db) -> World:
    return World(db, gate=PublicGate())


@pytest.fixture
def closed_world(db) -> World:
    return World(db, gate=PublicGate(enabled=False))


async def refused(work, status: int, code: str) -> None:
    with pytest.raises(UserDataError) as caught:
        await work
    assert (caught.value.status, caught.value.code) == (status, code)


def ask(version, basis, ref) -> list[GrantRequestItem]:
    return [
        GrantRequestItem(
            InputPin(version.material_id, version.version_no, version.sha256),
            basis,
            ref,
        )
    ]


async def test_original_release_and_approved_correction_keep_prior_references(
    open_world,
):
    w = open_world
    material, v1, refs = await w.deliver(references=[(ALICE, "basis-1")])
    assert (material.owner, material.content_origin, material.license) == (
        PUBLIC_OWNER,
        "disclosure",
        "via_expert",
    )
    assert material.description.status == "checked"
    assert [(h.subject, h.basis, h.ref) for h in refs] == [
        (ALICE, "reference", "basis-1")
    ]
    again, same, _ = await w.deliver(references=[(BOB, "basis-2")])
    assert (again.id, same.version_no) == (material.id, 1)
    corrected, v2, _ = await w.deliver(content=CSV + b"9,9\n", revision=2)
    assert (corrected.id, v2.version_no) == (material.id, 2)
    # 引用在他名下的「为我采集的」，到交来的那一版
    entry = await w.lib.get(ALICE, material.id)
    assert (entry.category, entry.version.version_no) == ("collected", 1)
    await refused(
        w.lib.deliver_public_with_receipt(
            "knowmart", "cninfo", "x", "a.csv", CSV, REPORT_2025, origin=report_origin()
        ),
        403,
        "service_scope_denied",
    )
    await refused(
        w.lib.add_public_references("knowfeed", material.id, 9, [(BOB, "r")]),
        404,
        "version_not_found",
    )


async def test_open_access_reads_public_originals_without_a_reference(
    open_world, db, editor, registry
):
    await publish(editor, db)
    w = open_world
    material, v1, _ = await w.deliver()
    grant = await w.runs.grant_by_user(
        BOB, "knowbench", "delegation", "t-1", ask(v1, "public", PUBLIC_OWNER)
    )
    got = await w.runs.read("knowbench", "r", grant.id, material.id, None, "content")
    assert got.content == CSV
    await refused(
        w.runs.grant_by_user(
            BOB, "knowbench", "delegation", "t-2", ask(v1, "reference", "reference")
        ),
        403,
        "no_reference",
    )
    result = await w.resolve(BOB)
    chosen = result.items[0].chosen[0]
    assert (result.items[0].status, chosen.basis) == ("resolved", "public")
    assert await w.resolver.lookup(BOB, "knowbench", KEY_2025) == ("shown", "public")
    session = await w.runs.register_session(BOB, "knowbench")
    small, _, _ = await w.runs.session_read(BOB, "knowbench", session.id, material.id)
    assert small.items[0].basis == "public"


async def test_closed_access_goes_through_references_and_confirmation(
    closed_world, db, editor, registry
):
    await publish(editor, db)
    w = closed_world
    material, v1, _ = await w.deliver(references=[(ALICE, "basis-1")])
    await refused(
        w.runs.grant_by_user(
            BOB, "knowbench", "delegation", "t-1", ask(v1, "public", PUBLIC_OWNER)
        ),
        403,
        "public_access_closed",
    )
    # 有引用的照样能读
    grant = await w.runs.grant_by_user(
        ALICE, "knowbench", "delegation", "t-2", ask(v1, "reference", "reference")
    )
    assert grant.items[0].basis == "reference"
    assert (await w.resolve(ALICE)).items[0].chosen[0].basis == "reference"
    session = await w.runs.register_session(BOB, "knowbench")
    await refused(
        w.runs.session_read(BOB, "knowbench", session.id, material.id),
        403,
        "public_access_closed",
    )

    # 没引用的：解析成待确认；确认时公开原件已齐，当场记引用、立即完成
    result = await w.resolve(BOB)
    assert result.items[0].status == "to_confirm"
    confirmation, branches = await w.resolver.confirm(
        BOB,
        "knowbench",
        "description",
        [{"key": KEY_2025.as_dict(), "need_key": "annual"}],
        {},
        resolution_id=result.id,
        revision=result.revision,
    )
    assert branches == [{"item_id": "c1", "branch": "ready"}]
    entry = await w.lib.get(BOB, material.id)
    assert entry.holding.ref == f"confirmation:{confirmation.id}:c1"
    after = await w.resolve(BOB)
    assert (after.items[0].status, after.items[0].chosen[0].basis) == (
        "resolved",
        "reference",
    )


async def test_qualification_is_part_of_the_one_gate(db, editor, registry):
    await publish(editor, db)
    """资格、权限、平台总开关同一道门（0047 第二、四、五节，决定 ⑪）：要资格时只认登记的
    用户；签授权、会话首读、解析候选、按描述查走的是同一个门。引用不过这道门。"""
    w = World(db, gate=PublicGate(qualification="listed", qualified=frozenset({BOB})))
    material, v1, _ = await w.deliver(references=[(ALICE, "basis-1")])
    carol = "carol"
    await refused(
        w.runs.grant_by_user(
            carol, "knowbench", "delegation", "t-1", ask(v1, "public", PUBLIC_OWNER)
        ),
        403,
        "qualification_required",
    )
    session = await w.runs.register_session(carol, "knowbench")
    await refused(
        w.runs.session_read(carol, "knowbench", session.id, material.id),
        403,
        "qualification_required",
    )
    assert (await w.resolve(carol)).items[0].status == "to_confirm"
    assert await w.resolver.lookup(carol, "knowbench", KEY_2025) == ("absent", None)
    # 登记了资格的照常
    grant = await w.runs.grant_by_user(
        BOB, "knowbench", "delegation", "t-2", ask(v1, "public", PUBLIC_OWNER)
    )
    assert grant.items[0].basis == "public"
    assert (await w.resolve(BOB)).items[0].chosen[0].basis == "public"
    # 名下有引用的不看资格
    held = await w.runs.grant_by_user(
        ALICE, "knowbench", "delegation", "t-3", ask(v1, "reference", "reference")
    )
    assert held.items[0].basis == "reference"


async def test_the_gate_only_lets_readable_public_originals_through(open_world, db):
    """权限：门上核这一份是公开原件、没禁用（0047 第 5.2 节「谁能看」）。"""
    w = open_world
    material, v1, _ = await w.deliver()
    await restrict(db, w.lib, material.id)
    gate = PublicGate()
    gate.check(BOB)
    with pytest.raises(UserDataError) as caught:
        gate.check(BOB, await w.lib.repo.get_material(material.id))
    assert (caught.value.status, caught.value.code) == (403, "not_public")


async def test_direct_confirmation_does_not_turn_access_into_freshness(
    closed_world, db
):
    w = closed_world
    await w.deliver()
    snapshot = """
      select jsonb_build_array((select count(*) from user_data_confirmation),
        (select count(*) from user_data_holding),
        (select count(*) from user_data_holding where subject=:person),
        (select count(*) from user_data_run_grant),
        (select count(*) from reading_attempt))
    """
    expected = await sql(db, snapshot, person=BOB)
    assert expected == [0, 1, 0, 0, 0]
    before = await w.resolve(BOB)
    assert before.items[0].status == "to_confirm"
    for args in ({}, {"resolution_id": before.id, "revision": before.revision}):
        await refused(
            w.resolver.confirm(
                BOB,
                "knowbench",
                "description",
                [{"key": KEY_2025.as_dict(), "need_key": "annual"}],
                {},
                **args,
            ),
            409,
            "resolution_changed",
        )
        assert await sql(db, snapshot, person=BOB) == expected
