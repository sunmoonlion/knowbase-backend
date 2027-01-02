"""运行（数据第四版，SDD 0043 块 1c）：运行授权、读、加工、产出区、禁用与清除。

真数据库。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from display_support import set_display, withdraw_input
from disposal_support import complete_clearance, into_bin, restrict
from intake_support import place_file, stage_file
from reading_support import choose, claim, historical_revision
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_user_data import CSV, Clock, MemoryObjects
from workspace_history import historical_output

from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.platform_consent import PlatformAction
from app.domain.processing_order import FACTS_VERSION
from app.domain.user_data import UserDataError
from app.domain.user_library import Description
from app.domain.user_readings import Page, TextReading, pages_digest, text_digest
from app.domain.user_runs import GrantRequestItem, InputPin, RunGrant, output_basis
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_runs import SqlUserRunRepository
from app.infrastructure.storage.postgres import make_session_factory

ALICE = "alice"
BOB = "bob"
CAROL = "carol"


class World:
    def __init__(self, db) -> None:
        self.db = db
        self.objects = MemoryObjects()
        self.clock = Clock()
        self.lib = UserLibraryService(
            SqlUserLibraryRepository(lambda: db),
            self.objects,
            prefix="user-data",
            clock=self.clock,
        )
        self.runs = UserRunService(
            SqlUserLibraryRepository(lambda: db),
            SqlUserRunRepository(lambda: db),
            self.objects,
            prefix="user-data",
            clock=self.clock,
        )

    async def upload(self, subject, name="a.csv", content=CSV, **kw):
        material, version = await place_file(
            self.db, self.lib, subject, name, content, **kw
        )
        return material, version


@pytest.fixture
def world(db) -> World:
    return World(db)


async def refused(work, status: int, code: str) -> None:
    with pytest.raises(UserDataError) as caught:
        await work
    assert (caught.value.status, caught.value.code) == (status, code)


def item(version, basis, ref, **rendition) -> GrantRequestItem:
    return GrantRequestItem(
        pin=InputPin(
            version.material_id, version.version_no, version.sha256, **rendition
        ),
        basis=basis,
        basis_ref=ref,
    )


async def test_delegation_needs_display_and_append_is_a_new_grant(world):
    material, v1 = await world.upload(ALICE)
    ask = [item(v1, "display", "app:knowbench")]
    await refused(
        world.runs.grant_by_user(ALICE, "knowbench", "delegation", "task-1", ask),
        403,
        "not_shown",
    )
    await set_display(world.lib, ALICE, material.id, "knowbench")
    grant = await world.runs.grant_by_user(
        ALICE, "knowbench", "delegation", "task-1", ask
    )
    assert (grant.revision, grant.scope, grant.items[0].content_owner) == (
        1,
        "content",
        ALICE,
    )
    assert grant.expires_at - grant.issued_at == timedelta(days=7)
    got = await world.runs.read(
        "knowbench", "runner", grant.id, material.id, None, "content"
    )
    assert got.content == CSV

    # 运行中追加：同一件事新签一条，已签的不扩大
    other, w1 = await world.upload(ALICE, "b.csv", CSV + b"9,9\n")
    await set_display(world.lib, ALICE, other.id, "knowbench")
    more = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "task-1",
        [item(w1, "display", "app:knowbench")],
    )
    assert more.revision == 2
    await refused(
        world.runs.read("knowbench", "runner", grant.id, other.id, None, "content"),
        404,
        "item_not_found",
    )
    # 别人的同名事不能借来追加
    theirs, x1 = await world.upload(BOB)
    await set_display(world.lib, BOB, theirs.id, "knowbench")
    await refused(
        world.runs.grant_by_user(
            BOB,
            "knowbench",
            "delegation",
            "task-1",
            [item(x1, "display", "app:knowbench")],
        ),
        409,
        "ref_taken",
    )
    # 不给 knowlab，也不能用错展示依据
    await refused(
        world.runs.read("knowlab", "x", grant.id, material.id, None, "content"),
        404,
        "grant_not_found",
    )
    await refused(
        world.runs.grant_by_user(
            ALICE,
            "knowbench",
            "delegation",
            "task-2",
            [item(v1, "display", "app:knowlab")],
        ),
        422,
        "basis_ref_invalid",
    )
    # 钉的摘要对不上就不签
    stale = GrantRequestItem(
        InputPin(material.id, 1, "0" * 64), "display", "app:knowbench"
    )
    await refused(
        world.runs.grant_by_user(ALICE, "knowbench", "delegation", "task-3", [stale]),
        409,
        "sha256_mismatch",
    )
    reads = (await world.runs.reads(ALICE, material.id, as_owner=True))["items"]
    assert [(r["operation"], r["mine"], r["reader_role"]) for r in reads] == [
        ("content", True, "app")
    ]


async def test_session_signs_one_small_grant_per_first_read(world):
    """0048 第五节：本人登记一次会话，模型首读一份时 knowbase 凭会话范围签小授权。"""
    shown = []
    for n in range(3):
        material, _ = await world.upload(ALICE, f"{n}.csv", CSV + bytes([48 + n]))
        await set_display(world.lib, ALICE, material.id, "knowbench")
        shown.append(material.id)
    hidden, _ = await world.upload(ALICE, "hidden.csv", CSV + b"h")
    await refused(world.runs.register_session(ALICE, "knowlab"), 422, "app_invalid")
    session = await world.runs.register_session(ALICE, "knowbench")
    assert session.expires_at - session.created_at == timedelta(hours=24)

    first, total, hint = await world.runs.session_read(
        ALICE, "knowbench", session.id, shown[0]
    )
    assert (len(first.items), total, hint) == (1, 1, False)
    again, total, _ = await world.runs.session_read(
        ALICE, "knowbench", session.id, shown[0]
    )
    assert again.id == first.id and total == 1  # 读过的不再签
    await world.runs.session_read(ALICE, "knowbench", session.id, shown[1])
    await refused(
        world.runs.session_read(ALICE, "knowbench", session.id, hidden.id),
        403,
        "not_shown",
    )
    await refused(
        world.runs.session_read(BOB, "knowbench", session.id, shown[2]),
        404,
        "session_not_found",
    )
    got = await world.runs.read("knowbench", "m", first.id, shown[0], None, "content")
    assert got.content == CSV + b"0"

    assert await world.runs.end_session(ALICE, "knowbench", session.id) == 2
    await refused(
        world.runs.read("knowbench", "m", first.id, shown[0], None, "content"),
        403,
        "grant_inactive",
    )
    await refused(
        world.runs.session_read(ALICE, "knowbench", session.id, shown[2]),
        403,
        "session_ended",
    )


async def test_session_hints_once_when_reads_pass_fifty(world):
    session = await world.runs.register_session(ALICE, "knowbench")
    hints = []
    for n in range(51):
        material, _ = await world.upload(ALICE, f"m{n}.csv", CSV + str(n).encode())
        await set_display(world.lib, ALICE, material.id, "knowbench")
        _, total, hint = await world.runs.session_read(
            ALICE, "knowbench", session.id, material.id
        )
        hints.append((total, hint))
    assert [t for t, h in hints if h] == [50]


async def test_frozen_binding_reads_the_authors_version_for_the_beneficiary(world):
    material, v1 = await world.upload(
        ALICE, "binding.csv", license_="via_expert", attest=True
    )
    private, p1 = await world.upload(ALICE, "private.csv", CSV + b"3,3\n")
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    await world.lib.show(ALICE, private.id, "expert:fa-1")
    frozen = [u for u, _ in await world.lib.freeze_binding(ALICE, "fa-1", "2")]
    assert sorted(
        (u.material_id, u.version_no, u.scope["license"]) for u in frozen
    ) == (sorted([(material.id, 1, "via_expert"), (private.id, 1, "self")]))
    # 只许本人用的：作者自己请专家能读，别人请不行
    await refused(
        world.runs.grant_by_user(
            BOB,
            "knowbench",
            "delegation",
            "task-8",
            [item(p1, "frozen_binding", "expert:fa-1@2")],
        ),
        403,
        "license_self_only",
    )
    own = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "task-7",
        [item(p1, "frozen_binding", "expert:fa-1@2")],
    )
    assert own.items[0].content_owner == ALICE
    # 作者交付后传新版、取消绑定、改低许可：只影响下一版与新的销售
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"7,7\n", base=(material.id, 1)
    )
    await world.lib.hide(ALICE, material.id, "expert:fa-1")
    await world.lib.set_license(ALICE, material.id, "self", attest=False)

    grant = await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "task-9",
        [item(v1, "frozen_binding", "expert:fa-1@2")],
    )
    assert (grant.beneficiary, grant.items[0].content_owner) == (BOB, ALICE)
    got = await world.runs.read("knowbench", "r", grant.id, material.id, 1, "content")
    assert got.content == CSV
    reads = (await world.runs.reads(ALICE, material.id, as_owner=True))["items"]
    assert (
        not reads[0]["mine"]
        and reads[0]["reference"] is None
        and reads[0]["grant_id"] is None
    )
    assert not {"reader", "beneficiary"}.intersection(reads[0])
    await withdraw_input(world.runs, BOB, grant)
    mine = (await world.runs.reads(BOB, material.id, as_owner=False))["items"]
    assert len(mine) == 1 and mine[0]["receipt_id"] == reads[0]["receipt_id"]
    assert mine[0]["reference"] == "task-9" and mine[0]["revision"] == grant.revision
    assert mine[0]["version_no"] == 1
    await refused(
        world.runs.reads(BOB, material.id, as_owner=True), 404, "item_not_found"
    )
    v2 = await world.lib.versions(ALICE, material.id)
    await refused(
        world.runs.grant_by_user(
            BOB,
            "knowbench",
            "delegation",
            "task-10",
            [item(v2[1], "frozen_binding", "expert:fa-1@2")],
        ),
        403,
        "not_bound",
    )


async def test_frozen_binding_of_bought_data_is_checked_against_its_binder(world):
    """作者把买来的资料绑给专家：冻结记在作者名下，签授权按作者核，不按原卖家
    （账 opus-qwen 第 23 条：以前拿原所有者去查，永远查不到，报 not_bound）。"""
    resale, r1 = await world.upload(ALICE, "resale.csv", license_="sale", attest=True)
    own_use, o1 = await world.upload(
        ALICE, "own-use.csv", CSV + b"5,5\n", license_="sale", attest=True
    )
    await world.lib.purchase(ALICE, resale.id, BOB, "tx-resale", resale_allowed=True)
    await world.lib.purchase(ALICE, own_use.id, BOB, "tx-own")
    await world.lib.upsert_expert("fb-1", BOB, "买来数据的专家", None)
    await world.lib.show(BOB, resale.id, "expert:fb-1")
    await world.lib.show(BOB, own_use.id, "expert:fb-1")
    frozen = [u for u, _ in await world.lib.freeze_binding(BOB, "fb-1", "1")]
    assert sorted((u.subject, u.material_id, u.scope["license"]) for u in frozen) == (
        sorted([(BOB, resale.id, "sale"), (BOB, own_use.id, "self")])
    )
    # 可转卖买来的：别人请这位专家，读得到；内容仍归原卖家
    grant = await world.runs.grant_by_user(
        CAROL,
        "knowbench",
        "delegation",
        "task-b1",
        [item(r1, "frozen_binding", "expert:fb-1@1")],
    )
    assert (grant.beneficiary, grant.items[0].content_owner) == (CAROL, ALICE)
    got = await world.runs.read("knowbench", "r", grant.id, resale.id, 1, "content")
    assert got.content == CSV
    # 只许本人用的买来资料：作者（买家）自己请得到，别人和原卖家都请不到
    mine = await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "task-b2",
        [item(o1, "frozen_binding", "expert:fb-1@1")],
    )
    assert mine.items[0].content_owner == ALICE
    for other, task in ((CAROL, "task-b3"), (ALICE, "task-b4")):
        await refused(
            world.runs.grant_by_user(
                other,
                "knowbench",
                "delegation",
                task,
                [item(o1, "frozen_binding", "expert:fb-1@1")],
            ),
            403,
            "license_self_only",
        )
    # 没冻结给这位专家这一版的，照旧 not_bound
    await refused(
        world.runs.grant_by_user(
            CAROL,
            "knowbench",
            "delegation",
            "task-b5",
            [item(r1, "frozen_binding", "expert:fb-1@2")],
        ),
        403,
        "not_bound",
    )
    # 作废没交成的冻结（void_frozen）也按作者核：别人已经凭它签过授权的不许作废；
    # 只有作者自己请过的可以作废（agy 第 23 条回执的补强建议）
    await refused(
        world.runs.void_frozen("knowlab", BOB, "fb-1", "1"), 409, "frozen_in_use"
    )
    await world.lib.upsert_expert("fb-2", BOB, "只给自己的专家", None)
    await world.lib.show(BOB, own_use.id, "expert:fb-2")
    await world.lib.freeze_binding(BOB, "fb-2", "1")
    await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "task-b6",
        [item(o1, "frozen_binding", "expert:fb-2@1")],
    )
    assert await world.runs.void_frozen("knowlab", BOB, "fb-2", "1") == 1


async def test_knowlab_test_grants_are_fixed_sets(world):
    material, v1 = await world.upload(ALICE)
    await set_display(world.lib, ALICE, material.id, "knowlab")
    ask = [item(v1, "display", "app:knowlab")]
    await refused(
        world.runs.grant_by_service("knowmart", "test", ALICE, "t-1", ask),
        403,
        "service_scope_denied",
    )
    grant = await world.runs.grant_by_service("knowlab", "test", ALICE, "t-1", ask)
    # 测试由运行方 knowbench 跑、模型经它读；签发方是 knowlab（0048 第六节）
    assert grant.issued_by == "knowlab" and grant.executor_app == "knowbench"
    await refused(
        world.runs.grant_by_service("knowlab", "test", ALICE, "t-1", ask),
        409,
        "append_not_allowed",
    )
    # 孵化只看格式
    incubation = await world.runs.grant_by_user(
        ALICE, "knowlab", "incubation", "i-1", ask
    )
    await refused(
        world.runs.read("knowlab", "x", incubation.id, material.id, None, "content"),
        403,
        "format_only",
    )
    view = await world.runs.read(
        "knowlab", "x", incubation.id, material.id, None, "format"
    )
    assert view.format.header == CSV.split(b"\n")[0].decode()


async def test_platform_grants_follow_the_consent_and_die_with_it(world):
    material, v1 = await world.upload(ALICE)
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"1,1\n", base=(material.id, 1)
    )
    await world.lib.consent_platform(
        ALICE, "knowlab", "review", "d-1", [(material.id, 1)]
    )
    use = "platform:knowlab:review:d-1"
    operator = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "d-1/operator",
        [item(v1, "platform", use)],
        reader_role="operator",
    )
    assert operator.expires_at - operator.issued_at == timedelta(days=30)
    assert operator.platform_use == use
    versions = await world.lib.versions(ALICE, material.id)
    await refused(
        world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            "d-1/machine",
            [item(versions[1], "platform", use)],
            reader_role="machine",
        ),
        403,
        "outside_consent",
    )
    await refused(
        world.runs.grant_by_service(
            "knowlab", "platform", ALICE, "d-1/x", [item(v1, "platform", use)]
        ),
        422,
        "reader_role_invalid",
    )
    # 重跑的机器授权还能带测试集里钉住的公开原件、引用（各凭各的，不凭平台同意）；
    # 运营只认平台同意覆盖的那几份
    other, o1 = await world.upload(BOB, "b.csv", CSV + b"9,9\n")
    await world.lib.consent_platform(
        ALICE, "knowlab", "rerun", "d-1", [(material.id, 1)]
    )
    rerun = "platform:knowlab:rerun:d-1"
    await refused(
        world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            "d-1/op2",
            [item(v1, "platform", rerun), item(o1, "reference", "reference")],
            reader_role="operator",
        ),
        422,
        "basis_not_allowed",
    )
    await refused(
        world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            "d-1/rerun",
            [item(v1, "platform", rerun), item(o1, "reference", "reference")],
            reader_role="machine",
        ),
        403,
        "no_reference",
    )
    machine = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "d-1/rerun",
        [item(v1, "platform", rerun)],
        reader_role="machine",
    )
    assert machine.platform_use == rerun
    assert machine.expires_at - machine.issued_at == timedelta(days=14)
    got = await world.runs.read(
        "knowlab", "op-7", operator.id, material.id, 1, "content"
    )
    assert got.content == CSV
    scope = (ALICE, "knowlab", "review", "d-1")
    current = await world.runs.preview_platform(*scope)
    assert current.released == 1 and current.in_flight == 0
    assert [str(g.grant_id) for g in current.stop] == [operator.id]
    assert [str(g.grant_id) for g in current.independent] == [machine.id]
    action = PlatformAction(
        operation_id=uuid.uuid4(),
        revision=current.revision,
        preview_id=current.preview_id,
    )
    result = await world.runs.withdraw_platform(*scope, action)
    assert result.preview == current and result.synced_at is None
    assert await world.runs.withdraw_platform(*scope, action) == result
    assert (
        await world.runs.read(
            "knowbench", "worker", machine.id, material.id, 1, "content"
        )
    ).content == CSV
    await refused(
        world.runs.read("knowlab", "op-7", operator.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )
    reads = (await world.runs.reads(ALICE, material.id, as_owner=True))["items"]
    assert {r["reader_role"] for r in reads} == {"operator", "machine"}


async def test_platform_scope_serializes_preview_failure_release_and_replay(
    world, monkeypatch
):
    from sqlalchemy import event

    from app.infrastructure.models.user_data import UserDataPlatformDecision

    material, v = await world.upload(ALICE)
    scope = (ALICE, "knowlab", "review", "race")
    uses = await world.lib.consent_platform(*scope, [(material.id, 1)])
    assert await world.lib.consent_platform(*scope, [(material.id, 1)]) == uses
    assert await world.runs.preview_platform(
        *scope
    ) == await world.runs.preview_platform(*scope)

    def action(preview):
        return PlatformAction(
            operation_id=uuid.uuid4(),
            revision=preview.revision,
            preview_id=preview.preview_id,
        )

    before = action(await world.runs.preview_platform(*scope))
    operator = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "race/op",
        [item(v, "platform", uses[0].use)],
        reader_role="operator",
    )
    await refused(world.runs.withdraw_platform(*scope, before), 409, "preview_changed")
    latest = await world.runs.preview_platform(*scope)
    old = action(latest)

    def fail_insert(*args):
        raise RuntimeError("decision not recorded")

    event.listen(UserDataPlatformDecision, "before_insert", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="decision not recorded"):
            await world.runs.withdraw_platform(*scope, old)
    finally:
        event.remove(UserDataPlatformDecision, "before_insert", fail_insert)
    assert await world.runs.preview_platform(*scope) == latest
    assert await world.runs.platform_receipts(ALICE) == []
    # Withdraw between the object store accepting the request and returning bytes.
    fetch = world.objects.get

    async def during(key):
        data = await fetch(key)
        preview = await world.runs.preview_platform(*scope)
        assert preview.in_flight == 1 and preview.released == 0
        await refused(world.runs.withdraw_platform(*scope, old), 409, "preview_changed")
        decision = action(preview)
        first, retry = await asyncio.gather(
            *(world.runs.withdraw_platform(*scope, decision) for _ in range(2))
        )
        assert first == retry and first.preview == preview
        return data

    monkeypatch.setattr(world.objects, "get", during)
    await refused(
        world.runs.read("knowlab", "op", operator.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )
    assert await sql(world.db, "select released from user_data_run_access") is False
    assert not await sql(world.db, "select count(*) from user_data_read")
    assert len(await world.runs.platform_receipts(ALICE)) == 1
    assert not await world.runs.platform_process("knowlab", ALICE, "review", "race")


async def test_platform_orphan_stops_and_issuance_rechecks_consent(world, monkeypatch):
    material, v = await world.upload(ALICE)
    scope = (ALICE, "knowlab", "review", "revoked")
    [source] = await world.lib.consent_platform(*scope, [(material.id, 1)])

    def issue(ref):
        return world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            ref,
            [item(v, "platform", source.use)],
            reader_role="operator",
        )

    existing = await issue("orphan")
    add = world.runs.runs.add_grant

    async def disappear(*args, **kwargs):
        await sql(
            world.db,
            "update user_data_use set withdrawn_at=now() where id=:id",
            id=uuid.UUID(source.id),
        )
        return await add(*args, **kwargs)

    monkeypatch.setattr(world.runs.runs, "add_grant", disappear)
    await refused(issue("stale"), 403, "outside_consent")
    await refused(
        world.lib.consent_platform(*scope, [(material.id, 1)]), 409, "process_closed"
    )
    await refused(
        world.runs.read("knowlab", "op", existing.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )
    await refused(
        world.runs.preview_platform(*scope), 404, "platform_consent_not_found"
    )
    assert not await sql(world.db, "select count(*) from user_data_read")


async def test_processing_reads_one_version_and_writes_renditions(world):
    material, v1 = await world.upload(ALICE, "scan.csv", process=True)
    await refused(
        world.runs.pending_processing("knowbench"), 403, "service_scope_denied"
    )
    [order] = await world.runs.pending_processing("knowfeed")
    assert (order.owner, order.material_id, order.version_no, order.kind) == (
        ALICE,
        material.id,
        1,
        "text",
    )
    grant = await claim(world.runs, material.id)
    assert (grant.process, grant.reader_role, grant.issued_by) == (
        "processing",
        "system",
        "knowbase",
    )
    got = await world.runs.read(
        "knowfeed", "worker", grant.id, material.id, 1, "content"
    )
    assert got.content == CSV
    stored = dict(world.objects.data)
    text = await world.runs.write_rendition(
        "knowfeed", grant.id, "text", "text-1", b"plain text"
    )
    assert (text.rendition_no, text.status) == (1, "ready")
    assert text.sha256 == text_digest(TextReading("plain text"))
    await refused(
        world.runs.write_rendition(
            "knowfeed", grant.id, "table", "0.1", None, {"reason": "no tables"}
        ),
        403,
        "outside_consent",
    )
    await refused(
        world.runs.write_rendition("knowfeed", grant.id, "index", "0.1", b"x"),
        422,
        "kind_invalid",
    )
    # 表格的内容走事实批；标题只有正文有
    await refused(
        world.runs.write_rendition("knowfeed", grant.id, "table", "0.1", b"x"),
        422,
        "kind_invalid",
    )
    await refused(
        world.runs.write_rendition(
            "knowfeed", grant.id, "pages", "0.1", b"[]", title="年报"
        ),
        422,
        "title_not_allowed",
    )
    assert await world.runs.pending_processing("knowfeed") == []
    kinds = [
        (r.kind, r.status) for r in await world.runs.renditions(ALICE, material.id, 1)
    ]
    assert kinds == [("text", "ready")]
    # 读法内容在库里，不往对象存储写（0043 第五节）
    assert world.objects.data == stored
    reads = (await world.runs.reads(ALICE, material.id, as_owner=True))["items"]
    assert reads[0]["operation"] == "process"

    # 钉住读法：读的就是那一个读法版本
    await set_display(world.lib, ALICE, material.id, "knowbench")
    pinned = item(
        v1,
        "display",
        "app:knowbench",
        rendition_kind="text",
        rendition_no=1,
        rendition_sha256=text.sha256,
    )
    grant = await world.runs.grant_by_user(
        ALICE, "knowbench", "delegation", "t-r", [pinned]
    )
    got = await world.runs.read("knowbench", "r", grant.id, material.id, 1, "rendition")
    assert got.content == b"plain text"
    # 别人的资料没有加工依据
    theirs, _ = await world.upload(BOB)
    await refused(
        world.runs.issue_processing(
            "knowfeed",
            order.model_copy(update={"owner": BOB, "material_id": theirs.id}),
        ),
        403,
        "no_processing_consent",
    )


async def test_text_and_pages_live_in_postgres(world, monkeypatch):
    """正文一行、按页文字每页一行，都在库里（0043 第五节，数据拓扑第 16.2 节）。"""
    material, v1 = await world.upload(
        ALICE, "report.pdf", b"%PDF-1.7\nexample", process=True
    )
    grant = await claim(world.runs, material.id, "pages")
    for body, code in (
        (b"{}", "pages_invalid"),
        (b"[]", "pages_invalid"),
        (b'[{"page": 0, "text": "x"}]', "pages_invalid"),
        (b'[{"page": 1, "text": "x", "more": 1}]', "pages_invalid"),
        (b'[{"page": 1, "text": "a"}, {"page": 1, "text": "b"}]', "pages_duplicate"),
    ):
        await refused(
            world.runs.write_rendition("knowfeed", grant.id, "pages", "p", body),
            422,
            code,
        )
    await refused(
        world.runs.write_rendition("knowfeed", grant.id, "text", "t", b"\xff\xfe"),
        422,
        "text_invalid",
    )
    # 页的先后不影响摘要；NUL 存不进 PostgreSQL，去掉并照实记下
    given = [
        {"page": 3, "text": "第三页：渠道库存"},
        {"page": 1, "text": "封面\x00"},
        {"page": 2, "text": ""},
    ]
    pages = await world.runs.write_rendition(
        "knowfeed", grant.id, "pages", "pages-pdfplumber-1", json.dumps(given).encode()
    )
    expected = (Page(1, "封面"), Page(2, ""), Page(3, "第三页：渠道库存"))
    assert pages.sha256 == pages_digest(expected)
    assert pages.detail == {"pages": 3, "nul_removed": 1}
    text = await world.runs.write_rendition(
        "knowfeed",
        (await claim(world.runs, material.id)).id,
        "text",
        "pdf-text-1",
        "正文\n第三页：渠道库存".encode(),
        title="2025 年年度报告",
        published_on=date(2026, 3, 28),
    )
    assert text.sha256 == text_digest(
        TextReading("正文\n第三页：渠道库存", "2025 年年度报告", date(2026, 3, 28))
    )
    again = await historical_revision(world.db, v1, "pages", "new")
    assert again.rendition_no == 2

    await set_display(world.lib, ALICE, material.id, "knowbench")
    run = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "t-p",
        [
            item(
                v1,
                "display",
                "app:knowbench",
                rendition_kind="pages",
                rendition_no=1,
                rendition_sha256=pages.sha256,
            )
        ],
    )
    # 钉了第 1 版读法的读第 1 版，可只取几页
    got = await world.runs.read_reading(
        "knowbench", "r", run.id, material.id, 1, "pages", page_from=2, page_to=3
    )
    assert (got.rendition.rendition_no, got.total_pages) == (1, 3)
    assert got.pages == expected[1:]
    raw = await world.runs.read("knowbench", "r", run.id, material.id, 1, "rendition")
    assert raw.media_type == "application/json"
    assert json.loads(raw.content or b"") == [
        {"page": p.number, "text": p.text} for p in expected
    ]
    # 没钉正文的读当前获准的那一版，标题、发布日期一起回
    got = await world.runs.read_reading(
        "knowbench", "r", run.id, material.id, 1, "text"
    )
    assert got.text == TextReading(
        "正文\n第三页：渠道库存", "2025 年年度报告", date(2026, 3, 28)
    )

    from uuid import uuid4

    from index_support import publish_indexes

    await publish_indexes(world.db, monkeypatch)
    result = await world.runs.search_evidence(
        "knowbench", ALICE, uuid4(), [(run, run.items[0])], "渠道 没有的词", 5
    )
    assert result.materials_searched == 1
    assert [(h.source.reading, h.source.page) for h in result.passages] == [
        ("pages/1", 3)
    ]

    # 已处理本地读法，外部检索核销前仍属于本笔处置。
    assert await complete_clearance(world, material) == "clearing"
    assert (
        await sql(
            world.db,
            "SELECT count(*) FROM disposal_step WHERE part='index' AND state='unknown'",
        )
        == 1
    )
    remaining = await sql(
        world.db,
        "SELECT (SELECT count(*) FROM user_data_page p JOIN user_data_rendition r"
        " ON r.id = p.rendition_id WHERE r.version_id = :v)"
        " + (SELECT count(*) FROM user_data_text t JOIN user_data_rendition r"
        " ON r.id = t.rendition_id WHERE r.version_id = :v)",
        v=uuid.UUID(v1.id),
    )
    assert remaining == 0


async def test_outputs_are_idempotent_immutable_and_convert_into_data(world):
    for caller, flag in (("knowbench", False), ("knowbench", True), ("knowlab", False)):
        await refused(
            world.runs.record_evidence(
                caller,
                ALICE,
                "task-1",
                "run-1",
                "report.md",
                b"# result\n",
                evidence=flag,
            ),
            403,
            "service_scope_denied",
        )
    assert not world.objects.data
    material, version = await world.runs.record_evidence(
        "knowlab", ALICE, "task-1", "run-1", "report.md", b"# result\n", evidence=True
    )
    await refused(
        world.runs.filings.convert(ALICE, material.id, operation=uuid.uuid4()),
        403,
        "evidence_only",
    )
    assert (material.content_origin, material.in_output_zone) == ("output", True)
    again, _ = await world.runs.record_evidence(
        "knowlab", ALICE, "task-1", "run-1", "report.md", b"# result\n", evidence=True
    )
    assert again.id == material.id
    await refused(
        world.runs.record_evidence(
            "knowlab",
            ALICE,
            "task-1",
            "run-1",
            "report.md",
            b"# other\n",
            evidence=True,
        ),
        409,
        "output_exists",
    )
    await refused(
        world.runs.record_evidence("knowmart", ALICE, "t", "r", "x.md", b"x"),
        403,
        "service_scope_denied",
    )
    shelf = [e for e in await world.lib.repo.shelf(ALICE) if e.category == "output"]
    assert [e.material.id for e in shelf] == [material.id]
    await refused(
        place_file(
            world.db, world.lib, ALICE, None, b"# changed\n", base=(material.id, 1)
        ),
        422,
        "output_immutable",
    )
    await set_display(world.lib, ALICE, material.id, "knowbench")
    await refused(
        world.runs.grant_by_user(
            ALICE,
            "knowbench",
            "delegation",
            "t",
            [item(version, "display", "app:knowbench")],
        ),
        422,
        "output_not_input",
    )

    # 转为数据：新的一份，进「我上传的」；上游有只许本人用的，不能升档
    data, data_v1 = await world.upload(ALICE, "input.csv")
    await set_display(world.lib, ALICE, data.id, "knowbench")
    grant = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "t-2",
        [item(data_v1, "display", "app:knowbench")],
    )
    derived, _ = await historical_output(
        world.runs,
        ALICE,
        "t-2",
        "run-1",
        "table.csv",
        CSV,
        provenance={"expert_id": "fa-1", "input_set_id": grant.input_set_id},
    )
    await refused(
        world.runs.filings.convert(
            ALICE, derived.id, operation=uuid.uuid4(), license_="sale", attest=True
        ),
        422,
        "license_above_upstream",
    )
    stored = dict(world.objects.data)
    with (
        patch.object(world.objects, "put") as put,
        patch.object(world.runs.filings.runs, "file_personal") as save,
    ):
        await refused(
            world.runs.filings.convert(
                ALICE, derived.id, operation=uuid.uuid4(), name="bad/name.csv"
            ),
            422,
            "name_invalid",
        )
    put.assert_not_awaited()
    save.assert_not_awaited()
    assert world.objects.data == stored
    converted, _ = await world.runs.filings.convert(
        ALICE, derived.id, operation=uuid.uuid4()
    )
    assert converted.license == "self" and not converted.in_output_zone
    assert converted.provenance["converted_from"] == derived.id
    entry = await world.lib.get(ALICE, converted.id)
    assert entry.category == "uploaded"
    assert await world.lib.uses(ALICE, converted.id) == []  # 产出转来的不默认展示


async def test_reuse_requires_a_live_output_and_the_original_beneficiary(world):
    args = ("knowbench", ALICE, "task-1", "run-1", "report.md")
    material, version = await historical_output(world.runs, *args[1:], b"# approved")
    assert (await world.runs.lookup_output(*args, require_available=True))[
        "sha256"
    ] == version.sha256
    await refused(
        world.runs.lookup_output(
            "knowbench", "other", *args[2:], require_available=True
        ),
        404,
        "output_not_found",
    )
    await restrict(world.db, world.lib, material.id)
    await refused(
        world.runs.lookup_output(*args, require_available=True), 404, "output_not_found"
    )
    assert (await world.runs.lookup_output(*args))["material_id"] == material.id


async def test_output_license_cap_follows_what_was_read_under_its_basis(world):
    """历史成稿收入时核对许可上限。grant_ref 下签过的授权里真读过的才算；ref 下一份
    没读就不设上限；不带 grant_ref 只许本人用；委托起止之间经 knowbench 会话读过的也算。
    （opus-qwen 第 1、2、21 条）"""
    sale, s1 = await world.upload(ALICE, "sale.csv", license_="sale", attest=True)
    own, o1 = await world.upload(ALICE, "own.csv", CSV + b"8,8\n")
    for m in (sale, own):
        await set_display(world.lib, ALICE, m.id, "knowbench")
    both = [item(s1, "display", "app:knowbench"), item(o1, "display", "app:knowbench")]

    async def output(run, **provenance):
        material, _ = await historical_output(
            world.runs,
            ALICE,
            "task-c",
            run,
            f"{run}.md",
            run.encode(),
            provenance=provenance,
        )
        return material

    async def cap_is(material, top):
        better = {"self": "via_expert", "via_expert": "sale", "sale": None}[top]
        if better:
            await refused(
                world.runs.filings.convert(
                    ALICE,
                    material.id,
                    operation=uuid.uuid4(),
                    license_=better,
                    attest=True,
                ),
                422,
                "license_above_upstream",
            )
        converted, _ = await world.runs.filings.convert(
            ALICE,
            material.id,
            operation=uuid.uuid4(),
            license_=top,
            attest=top != "self",
        )
        assert converted.license == top

    # 签了两份、只读了可售的那份：上限按读过的算
    grant = await world.runs.grant_by_user(
        ALICE, "knowbench", "delegation", "task-c", both
    )
    await world.runs.read("knowbench", "r", grant.id, sale.id, None, "content")
    await cap_is(await output("run-1", grant_ref="task-c"), "sale")
    # 只许本人用的那份也读了：上限降到只许本人用（已交还的授权照样算）
    await world.runs.read("knowbench", "r", grant.id, own.id, None, "content")
    await world.runs.release_ref("knowbench", "task-c")
    await cap_is(await output("run-2", grant_ref="task-c"), "self")
    # ref 下签了但一份没读：不设上限
    await world.runs.grant_by_user(ALICE, "knowbench", "delegation", "task-d", both)
    await cap_is(await output("run-3", grant_ref="task-d"), "sale")
    # 不带 grant_ref、也没有输入组合：只许本人用
    await cap_is(await output("run-4"), "self")
    # 委托起止之间经 knowbench 会话读了只许本人用的：也算进上限
    session = await world.runs.register_session(ALICE, "knowbench")
    started = world.clock.now
    world.clock.now = started + timedelta(minutes=5)
    talk, _, _ = await world.runs.session_read(ALICE, "knowbench", session.id, own.id)
    await world.runs.read("knowbench", "m", talk.id, own.id, None, "content")
    finished = world.clock.now + timedelta(minutes=5)
    window = {
        "task_started_at": started.isoformat(),
        "task_finished_at": finished.isoformat(),
    }
    await cap_is(await output("run-5", grant_ref="task-d", **window), "self")
    # 会话读在委托开始之前：不算
    later = {
        "task_started_at": (finished + timedelta(minutes=1)).isoformat(),
        "task_finished_at": (finished + timedelta(minutes=9)).isoformat(),
    }
    await cap_is(await output("run-6", grant_ref="task-d", **later), "sale")


async def test_output_basis_is_what_was_stored_and_knowlab_refs_are_found(world):
    """回显的出处依据按存下来的出处算，重放也回原来那份；knowlab 写的产出凭 grant_ref
    也查得到授权（授权的执行方是 knowbench，不按写产出的应用查）。"""
    first, _ = await world.runs.record_evidence(
        "knowlab",
        ALICE,
        "task-e",
        "run-1",
        "a.md",
        b"a",
        evidence=True,
        provenance={
            "grant_ref": "task-e",
            "task_started_at": "2026-10-23T12:00:00+00:00",
            "task_finished_at": "2026-10-23T13:00:00+00:00",
        },
    )
    again, _ = await world.runs.record_evidence(
        "knowlab",
        ALICE,
        "task-e",
        "run-1",
        "a.md",
        b"a",
        evidence=True,
        provenance={"grant_ref": "other"},
    )
    assert again.id == first.id
    assert output_basis(again.provenance or {}) == {
        "grant_ref": "task-e",
        "task_window": {
            "started_at": "2026-10-23T12:00:00+00:00",
            "finished_at": "2026-10-23T13:00:00+00:00",
        },
    }
    assert output_basis({}) == {}
    own, o1 = await world.upload(ALICE, "own.csv", CSV + b"6,6\n")
    await set_display(world.lib, ALICE, own.id, "knowlab")
    grant = await world.runs.grant_by_service(
        "knowlab", "test", ALICE, "lab-1", [item(o1, "display", "app:knowlab")]
    )
    await world.runs.read(grant.executor_app, "r", grant.id, own.id, None, "content")
    evidence, _ = await world.runs.record_evidence(
        "knowlab",
        ALICE,
        "lab-1",
        "run-1",
        "e.md",
        b"e",
        evidence=True,
        provenance={"grant_ref": "lab-1"},
    )
    assert (await world.runs.filings.limits(ALICE, evidence.provenance))[0] == "self"
    await refused(
        world.runs.filings.convert(
            ALICE,
            evidence.id,
            operation=uuid.uuid4(),
            license_="via_expert",
            attest=True,
        ),
        403,
        "evidence_only",
    )


async def test_owner_delete_keeps_buyers_but_disable_stops_everyone(world):
    material, v1 = await world.upload(ALICE, license_="sale", attest=True)
    await world.lib.purchase(ALICE, material.id, BOB, "tx-1")
    await set_display(world.lib, BOB, material.id, "knowbench")
    ask = [item(v1, "display", "app:knowbench")]
    grant = await world.runs.grant_by_user(BOB, "knowbench", "delegation", "b-1", ask)
    await into_bin(world.db, world.lib, ALICE, material.id)
    got = await world.runs.read(
        "knowbench", "r", grant.id, material.id, None, "content"
    )
    assert got.content == CSV
    result = await restrict(world.db, world.lib, material.id)
    assert result.action == "disable" and result.state == "restricted"
    await refused(
        world.runs.read("knowbench", "r", grant.id, material.id, None, "content"),
        403,
        "grant_inactive",
    )


async def test_clearance_releases_only_owner_relation_for_sold_edition(world):
    sold, source = await world.upload(ALICE, "sold.csv", license_="sale", attest=True)
    await world.lib.purchase(ALICE, sold.id, BOB, "tx-1")
    mine, private = await world.upload(ALICE, "mine.csv", CSV + b"2,2\n")
    assert await complete_clearance(world, sold) == "retained"
    assert await complete_clearance(world, mine) == "cleared"
    assert private.object_key not in world.objects.data
    assert source.object_key in world.objects.data
    assert (await world.lib.get(BOB, sold.id)).category == "purchased"
    assert (
        await sql(
            world.db,
            "SELECT name FROM user_data_item WHERE id=:id AND purged_at IS NOT NULL",
            id=uuid.UUID(mine.id),
        )
        == "(cleared)"
    )
    assert await sql(world.db, "SELECT count(*) FROM disposal_case") == 2


async def test_migration_0011_downgrades_and_upgrades_again():
    """0011 起的迁移能退能进：退掉时新表收干净，旧表还在；再进一次照样建起来。"""
    url = os.environ.get("DELIVERY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DELIVERY_TEST_DATABASE_URL to a disposable *_tests database")
    parsed = make_url(url)
    assert parsed.database and parsed.database.endswith("_tests")
    schema = "runs_test_" + uuid.uuid4().hex
    engine = create_async_engine(
        parsed.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": schema + ",public"}},
    )
    paths = sorted((ROOT / "alembic/versions").glob("20*.py"))
    target = [p for p in paths if p.name.startswith("20261027_0011")]
    assert len(target) == 1
    later = [p for p in paths if p.name > target[0].name]

    def load(path):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def run(connection, step):
        with Operations.context(MigrationContext.configure(connection)):
            step()

    def upgrade_all():
        for path in paths:
            load(path).upgrade()

    try:
        async with engine.begin() as c:
            await c.execute(text(f'CREATE SCHEMA "{schema}"'))
            await c.execute(
                text('CREATE EXTENSION IF NOT EXISTS "uuid-ossp" WITH SCHEMA public')
            )
            await c.run_sync(run, upgrade_all)
            for path in reversed(target + later):
                await c.run_sync(run, load(path).downgrade)
            tables = await c.execute(
                text(
                    "SELECT table_name FROM information_schema.tables"
                    " WHERE table_schema = :s"
                ),
                {"s": schema},
            )
            names = {r[0] for r in tables}
            assert "user_data_run_grant" not in names
            assert "user_data_resolution" not in names
            assert "user_data_item" in names
            for path in target + later:
                await c.run_sync(run, load(path).upgrade)
        db = make_session_factory(engine)
        assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 0
        assert await sql(db, "SELECT count(*) FROM user_data_confirmation") == 0
    finally:
        async with engine.begin() as c:
            await c.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


# —— 交付审查 10-30：冻结只一次、冻结许可、重跑授权、按版本挑使用权 ——


async def test_freezing_again_returns_what_was_frozen_and_preview_writes_nothing(world):
    """第一次冻结后作者改许可、传新版再交：回的仍是第一次冻结的版本、许可与那一版的摘要
    （原来按现在的版本取摘要，与冻结的版本对不上，买家请专家报 sha256_mismatch）。"""
    material, v1 = await world.upload(ALICE, "binding.csv")  # 只许本人用
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    [(preview, sha)] = await world.lib.freeze_binding(ALICE, "fa-1", "1", preview=True)
    assert (preview.version_no, preview.scope["license"], sha) == (1, "self", v1.sha256)
    assert await world.lib.repo.named(ALICE, "expert:fa-1@1") == []  # 预查不写
    [(first, sha1)] = await world.lib.freeze_binding(ALICE, "fa-1", "1")
    await world.lib.set_license(ALICE, material.id, "via_expert", attest=True)
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"7,7\n", base=(material.id, 1)
    )
    [(again, sha2)] = await world.lib.freeze_binding(ALICE, "fa-1", "1")
    assert (again.version_no, again.scope["license"], sha2) == (1, "self", v1.sha256)
    assert again.id == first.id and sha1 == sha2
    # 摘要与冻结的版本对得上：作者自己照清单请得到
    await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "task-1",
        [
            GrantRequestItem(
                pin=InputPin(material.id, again.version_no, sha2),
                basis="frozen_binding",
                basis_ref="expert:fa-1@1",
            )
        ],
    )
    # 冻结时只许本人用：现在的许可改高了，冻结的那一档照旧不够给别人用
    [
        (owner, mid, vno, state, license_, shareable, frozen)
    ] = await world.lib.binding_states(
        "knowmart", [(ALICE, material.id, 1, "expert:fa-1@1")]
    )
    assert (state, license_, frozen, shareable) == ("live", "via_expert", "self", False)
    [(*_, shareable_now, no_frozen)] = await world.lib.binding_states(
        "knowlab", [(ALICE, material.id, 1, None)]
    )
    assert (shareable_now, no_frozen) == (True, None)
    # 这一版没冻结这一份：当没绑
    [(*_, state2, _, _, _)] = await world.lib.binding_states(
        "knowmart", [(ALICE, material.id, 1, "expert:fa-1@9")]
    )
    assert state2 == "gone"


async def test_a_rerun_case_with_no_consented_item_still_gets_a_machine_grant(world):
    """平台重跑的一条用例全是冻结绑定（或公开原件、引用），没有凭平台同意的项：照
    knowlab 交的 platform_use 记过程，签得下；撤过程时一并撤。"""
    material, v1 = await world.upload(
        ALICE, "binding.csv", license_="via_expert", attest=True
    )
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    await world.lib.freeze_binding(ALICE, "fa-1", "1")
    rerun = "platform:knowlab:rerun:d-9"
    frozen = [item(v1, "frozen_binding", "expert:fa-1@1")]
    await refused(
        world.runs.grant_by_service(
            "knowlab", "platform", ALICE, "d-9/c1", frozen, reader_role="machine"
        ),
        422,
        "basis_ref_invalid",
    )
    # 没有凭平台同意的项：这次过程本人的同意也要在（没留过、撤了都不签）
    await refused(
        world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            "d-9/c1",
            frozen,
            reader_role="machine",
            platform=rerun,
        ),
        403,
        "outside_consent",
    )
    [marker] = await world.lib.consent_platform(ALICE, "knowlab", "rerun", "d-9", [])
    assert (marker.use, marker.material_id) == (rerun, None)
    machine = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "d-9/c1",
        frozen,
        reader_role="machine",
        platform=rerun,
    )
    assert (machine.platform_use, machine.items[0].basis) == (rerun, "frozen_binding")
    await refused(  # 运营照旧只认平台同意覆盖的
        world.runs.grant_by_service(
            "knowlab",
            "platform",
            ALICE,
            "d-9/op",
            frozen,
            reader_role="operator",
            platform=rerun,
        ),
        422,
        "basis_not_allowed",
    )
    await world.runs.end_platform("knowlab", ALICE, "rerun", "d-9", "finished")
    await refused(
        world.runs.read("knowbench", "r", machine.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )


async def test_platform_consent_picks_the_holding_that_covers_the_version(world):
    """买过同一份的两个版本：交审时按版本挑覆盖的那条使用权（原来取第一条，可能不覆盖
    要的那一版，502）。"""
    material, v1 = await world.upload(
        ALICE, "for-sale.csv", license_="sale", attest=True
    )
    await world.lib.show(ALICE, material.id, "market")
    await world.lib.purchase(ALICE, material.id, BOB, "T-1")
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"8,8\n", base=(material.id, 1)
    )
    await world.lib.purchase(ALICE, material.id, BOB, "T-2")
    holdings = await world.lib.repo.holdings_of(BOB, material.id)
    assert sorted(h.version_no for h in holdings) == [1, 2]
    for version in (1, 2):
        [made] = await world.lib.consent_platform(
            BOB, "knowlab", "review", f"d-{version}", [(material.id, version)]
        )
        assert made.version_no == version


async def test_the_frozen_license_only_goes_up_with_an_attestation(world):
    """自用转公开时作者把冻结的许可往高改（决定 10-30）：只许往高、要勾「我有权」、
    现在的许可够；留许可留痕。"""
    material, v1 = await world.upload(ALICE, "binding.csv")  # 只许本人用
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    await world.lib.freeze_binding(ALICE, "fa-1", "1")
    raise_ = world.lib.raise_frozen_license
    await refused(
        raise_("knowlab", ALICE, "fa-1", "1", material.id, "via_expert", attest=False),
        422,
        "attest_required",
    )
    await refused(  # 现在的许可还只许本人用
        raise_("knowlab", ALICE, "fa-1", "1", material.id, "via_expert", attest=True),
        422,
        "license_too_low",
    )
    await refused(
        raise_("knowmart", ALICE, "fa-1", "1", material.id, "via_expert", attest=True),
        403,
        "service_scope_denied",
    )
    await world.lib.set_license(ALICE, material.id, "via_expert", attest=True)
    raised, sha256 = await raise_(
        "knowlab", ALICE, "fa-1", "1", material.id, "via_expert", attest=True
    )
    assert (raised.version_no, raised.scope["license"]) == (1, "via_expert")
    assert sha256 == (await world.lib.versions(ALICE, material.id))[0].sha256
    await refused(
        raise_("knowlab", ALICE, "fa-1", "1", material.id, "self", attest=True),
        422,
        "license_not_higher",
    )
    [(*_, shareable, frozen)] = await world.lib.binding_states(
        "knowmart", [(ALICE, material.id, 1, "expert:fa-1@1")]
    )
    assert (shareable, frozen) == (True, "via_expert")
    history = await world.lib.history(ALICE, material.id)
    assert any(
        h["after"].get("frozen") == "expert:fa-1@1" and h["after"].get("attested")
        for h in history
    )
    # 别人照冻结的这一份请得到
    await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "t-1",
        [item(v1, "frozen_binding", "expert:fa-1@1")],
    )


async def test_an_undelivered_freeze_is_voided_but_not_one_others_used(world):
    """没交到 knowmart 的那次冻结作者撤回时作废，下次照那时的绑定重冻；有别人请过的
    不许作废（决定 10-30）。"""
    material, v1 = await world.upload(
        ALICE, "binding.csv", license_="via_expert", attest=True
    )
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    await world.lib.freeze_binding(ALICE, "fa-1", "1")
    await world.lib.freeze_binding(ALICE, "fa-1", "2")
    await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "t-1",
        [item(v1, "frozen_binding", "expert:fa-1@2")],
    )
    await refused(
        world.runs.void_frozen("knowlab", ALICE, "fa-1", "2"), 409, "frozen_in_use"
    )
    assert await world.runs.void_frozen("knowlab", ALICE, "fa-1", "1") == 1
    assert await world.lib.repo.named(ALICE, "expert:fa-1@1") == []
    # 作废后传了新版：再冻冻的是现在那一版
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"7,7\n", base=(material.id, 1)
    )
    [(again, _)] = await world.lib.freeze_binding(ALICE, "fa-1", "1")
    assert again.version_no == 2


async def test_frozen_delivery_protects_original_without_any_grant(world):
    material, v1 = await world.upload(
        ALICE, "binding.csv", license_="via_expert", attest=True
    )
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    await world.lib.freeze_binding(ALICE, "fa-1", "1")

    assert await complete_clearance(world, material) == "retained"
    assert v1.object_key in world.objects.data


async def test_clearance_ignores_an_unfrozen_binding(world):
    material, v1 = await world.upload(ALICE, "draft.csv")
    await world.lib.upsert_expert("fa-1", ALICE, "财务分析与预测", None)
    await world.lib.show(ALICE, material.id, "expert:fa-1")
    assert await complete_clearance(world, material) == "cleared"
    assert v1.object_key not in world.objects.data


async def test_completed_recent_rows_do_not_hide_older_work(world):
    waiting, _ = await world.upload(ALICE, process=True)
    for number in (1, 2):
        world.clock.now += timedelta(seconds=1)
        material, _ = await world.upload(ALICE, f"done-{number}.csv", process=True)
        grant = await claim(world.runs, material.id)
        await world.runs.write_rendition(
            "knowfeed", grant.id, "text", "text-1", b"ready"
        )
    [order] = await world.runs.pending_processing("knowfeed", limit=1)
    assert await world.runs.pending_processing("knowfeed", limit=1) == [order]
    assert (order.owner, order.material_id, order.version_no, order.kind) == (
        ALICE,
        waiting.id,
        1,
        "text",
    )


async def test_clearance_removes_research_authorship_and_industries(world, db):
    from uuid import UUID

    from test_durable_delivery_db import sql

    material, _ = await world.upload(
        ALICE,
        description=Description(
            doc_type="research_company",
            classification_revision=1,
            industry="ind_0021",
            service_industries=("ind_0022",),
            attributes={"analysts": ["Synthetic Author"]},
        ),
    )
    key = UUID(material.id)
    await sql(
        db, "INSERT INTO industry_import VALUES (:id,'银行',2,'ind_0021')", id=key
    )
    assert await complete_clearance(world, material) == "cleared"
    stored = await world.lib.repo.get_material(material.id)
    assert not stored.description.attributes
    assert await sql(
        db,
        """SELECT i.industry IS NULL AND i.affiliations='{}'::jsonb AND
         i.classification_revision IS NULL AND m.item_id IS NULL FROM user_data_item i
         LEFT JOIN industry_import m ON i.id=m.item_id WHERE i.id=:id""",
        id=key,
    )


async def test_competing_versions_keep_the_registered_object(world):
    import asyncio
    from uuid import UUID

    from app.domain.library_intake import IntakeDecision, IntakeReceipt, UploadBase
    from app.infrastructure.repositories import (
        library_intake,
        library_transfers,
        staging_cleanup,
    )

    material, _ = await world.upload(ALICE)
    before = set(world.objects.data)
    base = UploadBase(material_id=UUID(material.id), version_no=1)
    bodies = [CSV + b"first", CSV + b"second"]
    staged = [
        await stage_file(world.db, world.lib, ALICE, "sample.csv", body, base)
        for body in bodies
    ]

    async def confirm(index: int) -> IntakeReceipt:
        batch, item, stamp = staged[index]
        choice = IntakeDecision(
            review=stamp,
            action="append",
            material_id=base.material_id,
            expected_version=1,
            process=True,
        )
        async with world.db() as session:
            return await library_intake.save(
                session, world.lib.uploads, ALICE, batch, item, choice, None, False
            )

    outcomes = await asyncio.gather(confirm(0), confirm(1), return_exceptions=True)
    saved, body = await world.lib.download(ALICE, None, material.id, 2)
    winner = bodies.index(body)
    receipt = outcomes[winner]
    assert (
        isinstance(receipt, IntakeReceipt)
        and receipt.version_no == saved.version_no == 2
    )
    loser = outcomes[1 - winner]
    assert isinstance(loser, UserDataError) and loser.status == 409
    assert loser.code == "upload_review_changed"
    async with world.db() as session:
        batch, item, _ = staged[1 - winner]
        async with session.begin():
            [prior] = await library_transfers.read_batch(
                session, ALICE, batch, world.lib.uploads
            )
            assert prior.state == "ready" and not prior.receipt
        await library_transfers.withdraw(session, ALICE, batch, item, world.lib.now())
        assert (
            await staging_cleanup.clean(
                session, world.lib.now(), world.objects, world.lib.prefix
            )
            == 2
        )
    assert set(world.objects.data) - before == {saved.object_key}
    assert world.objects.data[saved.object_key] == body
    [order] = await world.runs.pending_processing("knowfeed")
    assert (order.material_id, order.version_no) == (material.id, 2)
    await refused(
        world.lib.download(ALICE, None, material.id, 0), 404, "version_not_found"
    )


@pytest.mark.parametrize("same_bytes", [True, False])
async def test_read_evidence_refers_only_to_the_actual_version(world, same_bytes):
    material, first = await world.upload(ALICE)
    await set_display(world.lib, ALICE, material.id, "knowbench")
    # Returning to the original bytes after a change still needs a distinct grant.
    if same_bytes:
        await place_file(
            world.db,
            world.lib,
            ALICE,
            "report.csv",
            CSV + b"changed",
            base=(material.id, 1),
        )
    _, second = await place_file(
        world.db,
        world.lib,
        ALICE,
        "report.csv",
        CSV if same_bytes else CSV + b"2",
        base=(material.id, 2 if same_bytes else 1),
    )
    assert (first.sha256 == second.sha256) is same_bytes
    assert first.id != second.id
    await refused(
        world.runs.grant_by_user(
            ALICE,
            "knowbench",
            "delegation",
            "unauthorized-v2",
            [item(second, "display", "app:knowbench")],
        ),
        403,
        "not_shown",
    )
    await set_display(
        world.lib, ALICE, material.id, "knowbench", version_no=second.version_no
    )
    grant = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "version-evidence",
        [item(v, "display", "app:knowbench") for v in (first, second)],
    )
    await world.runs.read(
        "knowbench", "reader", grant.id, material.id, second.version_no, "content"
    )
    assert await world.runs.runs.filing_constraints(
        ALICE, ref="version-evidence", session_window=None
    ) == [(material.id, second.version_no)]


@pytest.mark.parametrize("unversioned", [False, True])
async def test_run_loses_purchased_input_only_after_last_entitlement_is_revoked(
    world,
    unversioned,
):
    material, version = await world.upload(ALICE)
    await world.lib.set_license(ALICE, material.id, "sale", attest=True)
    for ref in ("trade-a", "trade-b"):
        await world.lib.purchase(ALICE, material.id, BOB, ref)
    if unversioned:
        async with world.db() as session, session.begin():
            await session.execute(
                text("UPDATE user_data_holding SET version_no=NULL WHERE ref='trade-a'")
            )
    await set_display(world.lib, BOB, material.id, "knowbench")
    grant = await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "task-purchase",
        [item(version, "display", "app:knowbench")],
    )
    await world.lib.revoke_purchase(ALICE, material.id, BOB, "trade-b")
    assert (
        await world.runs.read(
            "knowbench", "runner", grant.id, material.id, None, "content"
        )
    ).content == CSV
    await world.lib.revoke_purchase(ALICE, material.id, BOB, "trade-a")
    stored = await world.runs.runs.get_grant(grant.id)
    assert stored.revoke_reason == "violation_taken_down"
    with pytest.raises(UserDataError):
        await world.runs.read(
            "knowbench", "runner", grant.id, material.id, None, "content"
        )


async def test_display_change_checks_concurrent_task_and_keeps_signed_grant(world):
    from app.domain.display import DisplayDecision, DisplayRequest
    from app.domain.library_search import MaterialTarget

    lib = world.lib
    material, v1 = await world.upload(ALICE)
    await set_display(world.lib, ALICE, material.id, "knowbench")
    _, v2 = await place_file(
        world.db, lib, ALICE, None, CSV + b"2026,3", base=(material.id, 1)
    )
    request = DisplayRequest(
        app="knowbench",
        visible=False,
        targets=(MaterialTarget(material_id=material.id, version_no=1),),
    )

    def action(preview):
        return DisplayDecision(
            operation_id=uuid.uuid4(),
            request=request,
            checks=preview.checks,
            preview_id=preview.preview_id,
        )

    earlier = await lib.display_preview(ALICE, request)
    grant = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "signed-v1",
        [item(v1, "display", "app:knowbench")],
    )
    await refused(lib.decide_display(ALICE, action(earlier)), 409, "preview_changed")
    new = await lib.display_preview(ALICE, request)
    assert [str(g.grant_id) for g in new.unchanged_grants] == [grant.id]
    change = action(new)
    receipt = await lib.decide_display(ALICE, change)
    assert receipt == await lib.decide_display(ALICE, change)
    assert not await lib.column(ALICE, "knowbench")
    assert (
        await world.runs.read(
            "knowbench", "runner", grant.id, material.id, 1, "content"
        )
    ).content == CSV
    for v in (v1, v2):
        await refused(
            world.runs.grant_by_user(
                ALICE,
                "knowbench",
                "delegation",
                "new-task",
                [item(v, "display", "app:knowbench")],
            ),
            403,
            "not_shown",
        )
    await withdraw_input(world.runs, ALICE, grant)
    await refused(
        world.runs.read("knowbench", "runner", grant.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )
    await set_display(lib, ALICE, material.id, "knowbench", version_no=2)
    assert await lib.decide_display(ALICE, change) == receipt
    assert [e.version.version_no for e in await lib.column(ALICE, "knowbench")] == [2]


async def test_display_change_between_format_fetch_and_release(world, monkeypatch):
    material, _ = await world.upload(ALICE)
    await set_display(world.lib, ALICE, material.id, "knowlab")
    fetch = world.objects.get

    async def hide(key):
        data = await fetch(key)
        await set_display(world.lib, ALICE, material.id, "knowlab", visible=False)
        return data

    monkeypatch.setattr(world.objects, "get", hide)
    await refused(
        world.lib.read_format(ALICE, "knowlab", material.id, 1), 404, "item_not_found"
    )
    assert not await sql(world.db, "select count(*) from user_data_read")


async def test_same_historical_delivery_in_two_windows_is_one_holding(world):
    item, _ = await historical_output(
        world.runs, ALICE, "hist", "old", "report.md", b"report"
    )
    first, second = await asyncio.gather(
        *(
            world.runs.filings.convert(ALICE, item.id, operation=uuid.uuid4())
            for _ in range(2)
        )
    )
    assert first[0].id == second[0].id


async def test_retention_ends_if_last_covering_right_is_lost_before_commit(
    world, monkeypatch
):
    upstream, v = await world.upload(ALICE, "原始报价.csv")
    await set_display(world.lib, ALICE, upstream.id, "knowbench")
    grant = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "quote-12",
        [item(v, "display", "app:knowbench")],
    )
    await world.runs.read("knowbench", "r", grant.id, upstream.id, None, "content")
    source, _ = await historical_output(
        world.runs,
        ALICE,
        "quote-12",
        "run12",
        "价格.md",
        b"result",
        provenance={"grant_ref": "quote-12"},
    )
    before = set(world.objects.data)
    op = uuid.uuid4()
    put = world.objects.put

    async def withdraw(key, content, media):
        await put(key, content, media)
        await into_bin(world.db, world.lib, ALICE, upstream.id)

    monkeypatch.setattr(world.objects, "put", withdraw)
    await refused(
        world.runs.filings.convert(ALICE, source.id, operation=op),
        403,
        "retention_denied",
    )
    assert await world.runs.runs.filing(ALICE, operation=op) is None
    assert set(world.objects.data) == before
    await refused(world.runs.filings.history(ALICE, source.id), 403, "retention_denied")


async def test_pdf_text_receipt_does_not_hide_missing_pages(world):
    material, _ = await world.upload(
        ALICE, "article.pdf", b"%PDF-1.7\n" + b"x" * 100, process=True
    )
    grant = await claim(world.runs, material.id)
    await world.runs.write_rendition(
        "knowfeed", grant.id, "text", "pdf-text-1", b"ready"
    )
    await refused(
        world.runs.read_reading("knowfeed", "r", grant.id, material.id, 1, "text"),
        403,
        "outside_consent",
    )
    remaining = await world.runs.pending_processing("knowfeed")
    assert [(o.owner, o.material_id, o.version_no) for o in remaining] == [
        (ALICE, material.id, 1)
    ]
    assert [o.kind for o in remaining] == ["pages"]


async def test_processing_concurrent_claim_and_duplicate_receipt(world):
    material, _ = await world.upload(ALICE, process=True)
    [order] = await world.runs.pending_processing("knowfeed")

    async def take():
        return await world.runs.issue_processing("knowfeed", order)

    got = await asyncio.gather(take(), take(), return_exceptions=True)
    [grant] = [g for g in got if isinstance(g, RunGrant)]
    [error] = [g for g in got if isinstance(g, UserDataError)]
    assert error.status == 409
    assert await sql(world.db, "SELECT count(*) FROM user_data_run_grant") == 1
    assert not await world.runs.pending_processing("knowfeed")
    await refused(
        world.runs.write_rendition("knowfeed", grant.id, "text", "different", b"wrong"),
        403,
        "outside_consent",
    )
    await refused(
        world.runs.write_rendition(
            "knowfeed", grant.id, "pages", order.rule, None, {"reason": "no"}
        ),
        403,
        "outside_consent",
    )

    async def settle(content):
        return await world.runs.write_rendition(
            "knowfeed", grant.id, "text", order.rule, content
        )

    a, b = await asyncio.gather(settle(b"done"), settle(b"done"))
    assert a == b and a.rendition_no == 1
    await refused(settle(b"changed"), 409, "processing_changed")
    assert await sql(world.db, "SELECT count(*) FROM user_data_rendition") == 1
    assert (
        await world.runs.processing_progress("knowfeed", order.operation)
    ).status == "ready"


async def test_processing_withdrawal_after_check_blocks_read_and_write(
    world, monkeypatch
):
    material, _ = await world.upload(ALICE, process=True)
    [order] = await world.runs.pending_processing("knowfeed")
    grant = await claim(world.runs, material.id)
    write = world.runs.runs.add_rendition

    async def revoke(*args, **kwargs):
        await world.lib.withdraw_processing(ALICE, material.id, 1, order.operation)
        return await write(*args, **kwargs)

    monkeypatch.setattr(world.runs.runs, "add_rendition", revoke)
    await refused(
        world.runs.write_rendition(
            "knowfeed", grant.id, "text", order.rule, b"too late"
        ),
        403,
        "grant_inactive",
    )
    await refused(
        world.runs.read("knowfeed", "worker", grant.id, material.id, 1, "content"),
        403,
        "grant_inactive",
    )
    assert not await sql(world.db, "SELECT count(*) FROM user_data_rendition")
    assert not await sql(world.db, "SELECT count(*) FROM user_data_read")
    assert not await world.runs.pending_processing("knowfeed")
    assert (
        await world.runs.processing_progress("knowfeed", order.operation)
    ).status == "withdrawn"


async def test_only_a_definite_failure_allows_another_attempt(world):
    m, _ = await world.upload(ALICE, "weekly.pdf", b"%PDF-1.7\nweekly")
    request = await choose(world.lib, ALICE, m.id, 1, "table")
    post = world.lib.consent_processing
    await post(ALICE, m.id, 1, request)
    grant = await claim(world.runs, m.id, "table")
    await refused(
        post(ALICE, m.id, 1, request.model_copy(update={"operation": uuid.uuid4()})),
        409,
        "processing_changed",
    )
    result = await world.runs.write_rendition(
        "knowfeed",
        grant.id,
        "table",
        FACTS_VERSION,
        None,
        {"reason": "no tables"},
    )
    assert result.status == "failed"
    same = await post(ALICE, m.id, 1, request)
    assert same.status == "failed" and same.reason == "no tables"
    assert not await world.runs.pending_processing("knowfeed")
    retry = await choose(world.lib, ALICE, m.id, 1, "table")
    await post(ALICE, m.id, 1, retry)
    [order] = await world.runs.pending_processing("knowfeed")
    assert (order.operation, order.kind) == (retry.operation, "table")
    assert (await post(ALICE, m.id, 1, request)).status == "failed"
    assert await sql(world.db, "select count(distinct basis) from reading_attempt") == 1


async def test_legacy_processing_upgrade_leaves_unknown_grant_out_of_queue(world):
    from test_drop_legacy_data_db import _run

    from app.domain.user_library import Use, processing_use

    target = next((ROOT / "alembic/versions").glob("*_0050_reading_attempt.py"))

    chain = sorted(path for path in target.parent.glob("20*.py") if path >= target)

    async def migrate(direction):
        async with world.db() as session, session.begin():
            await (await session.connection()).run_sync(
                _run,
                chain if direction == "upgrade" else chain[::-1],
                direction,
            )

    # Keep both downgrade probes ahead of staging cleanup to reach 0050.
    m, v = await world.upload(ALICE, "a.pdf", b"%PDF-1.7\nlegacy", clean_parts=False)
    await migrate("downgrade")
    old = Use(
        str(uuid.uuid4()), ALICE, processing_use(v.id), world.clock.now, "user", m.id, 1
    )
    # Seed the pre-0050 representation directly. Current commands require a reading.
    from sqlalchemy import text

    async with world.db() as session, session.begin():
        await session.execute(
            text("""
            INSERT INTO user_data_use(id,subject,item_id,use,scope,version_no,
                                      created_at,created_via)
            VALUES(:id,:subject,:item,:use,'{}',1,:at,'user')
        """),
            dict(
                id=uuid.UUID(old.id),
                subject=ALICE,
                item=uuid.UUID(m.id),
                use=old.use,
                at=old.created_at,
            ),
        )
    await migrate("upgrade")
    await migrate("downgrade")
    await migrate("upgrade")
    assert not await world.runs.pending_processing("knowfeed")
    items = await world.lib.processing_items(ALICE, m.id, 1)
    assert all(i.status == "unconfirmed" and i.quote is None for i in items)
    assert (await world.lib.uses(ALICE, m.id))[0].id == old.id
    await world.upload(ALICE, process=True, clean_parts=False)
    [before] = await world.runs.pending_processing("knowfeed")
    with pytest.raises(Exception, match="cannot drop processing approvals"):
        await migrate("downgrade")
    assert await world.runs.pending_processing("knowfeed") == [before]

    from test_durable_delivery_db import sql

    from app.infrastructure.repositories.staging_cleanup import clean

    async with world.db() as session:
        await clean(session, world.lib.now(), world.objects, world.lib.prefix)
    observed = "SELECT jsonb_agg(cleanup ORDER BY id) FROM library_upload"
    traces = await sql(world.db, observed)
    assert traces and any(t.get("issued") for t in traces)
    with pytest.raises(
        RuntimeError, match="cannot discard staged object cleanup records"
    ):
        await migrate("downgrade")
    assert await sql(world.db, observed) == traces
    assert await world.runs.pending_processing("knowfeed") == [before]


async def test_withdraw_while_object_in_flight_and_claim_sibling(world, monkeypatch):
    m, v = await world.upload(ALICE, "upload.pdf", b"%PDF-1.7\nfixture", process=True)
    orders = {o.kind: o for o in await world.runs.pending_processing("knowfeed")}
    pages, body = await asyncio.gather(
        claim(world.runs, m.id, "pages"), claim(world.runs, m.id)
    )
    original = world.objects.get

    async def during(key):
        data = await original(key)
        await world.lib.withdraw_processing(ALICE, m.id, 1, orders["pages"].operation)
        return data

    with monkeypatch.context() as patch:
        patch.setattr(world.objects, "get", during)
        await refused(
            world.runs.read("knowfeed", "worker", pages.id, m.id, 1, "content"),
            403,
            "grant_inactive",
        )
    assert not await sql(world.db, "select count(*) from user_data_read")
    assert (
        await world.runs.read("knowfeed", "worker", body.id, m.id, 1, "content")
    ).content == await original(v.object_key)
    await world.lib.repo.withdraw_use(
        ALICE, m.id, body.items[0].basis_ref, world.clock.now
    )
    await refused(
        world.runs.write_rendition(
            "knowfeed", body.id, "text", orders["text"].rule, b"late"
        ),
        403,
        "grant_inactive",
    )
    assert not await sql(world.db, "select count(*) from user_data_rendition")


async def test_claim_cannot_exchange_version_kind_or_rule(world):
    m, _ = await world.upload(ALICE, process=True)
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"2,3\n", process=True, base=(m.id, 1)
    )
    pending = await world.runs.pending_processing("knowfeed")
    assert sorted(o.version_no for o in pending) == [1, 2]
    first = next(o for o in pending if o.version_no == 1)
    for changed in ({"version_no": 2}, {"kind": "pages"}, {"rule": "text-2"}):
        order = first.model_copy(update=changed)
        await refused(
            world.runs.issue_processing("knowfeed", order),
            409,
            "processing_changed",
        )
    assert not await sql(world.db, "SELECT count(*) FROM user_data_run_grant")
    assert await world.runs.pending_processing("knowfeed") == pending
    await refused(
        world.lib.withdraw_processing(ALICE, m.id, 2, first.operation),
        404,
        "attempt_not_found",
    )
    grant = await claim(world.runs, m.id, version=2)
    await world.runs.write_rendition("knowfeed", grant.id, "text", "text-1", b"new")
    assert await world.runs.pending_processing("knowfeed") == [first]
