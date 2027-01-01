"""交付与订阅边界用真实库验证，防止类型修复掩盖权限或重试错误。"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, timedelta

import pytest
from display_support import choose_display
from disposal_support import remove_from_web
from original_sample import header, private_origin
from test_durable_delivery_db import db as db
from test_library_web_http import INTERNAL
from test_library_web_http import api as api
from test_user_data import CSV, Clock
from test_user_library_db import library

from app.domain.user_data import UserDataError
from app.domain.user_library import SubscriptionScope
from app.domain.user_readings import TextReading, text_digest
from app.infrastructure.models.user_data import (
    ApprovedReading,
    UserDataRendition,
    UserDataText,
)


async def test_expired_subscription_returns_domain_rejection(db):
    clock = Clock()
    lib = library(db, clock=clock)
    await lib.subscribe(
        "alice",
        "test-sub",
        1,
        SubscriptionScope(
            by="description",
            starts_on=clock.now.date(),
            ends_on=clock.now.date() + timedelta(days=1),
            purpose="测试",
            subjects=("600519.SH",),
            doc_types=("annual_report",),
        ),
        "user:knowfeed",
    )
    assert (await lib.live_subscription("knowfeed", "alice", "test-sub", 1)).id
    clock.now += timedelta(days=2)
    with pytest.raises(UserDataError) as caught:
        await lib.live_subscription("knowfeed", "alice", "test-sub", 1)
    assert (caught.value.status, caught.value.code) == (403, "subscription_expired")


def params():
    return {
        "channel": "test-source",
        "channel_doc_id": "report-2024",
        "name": "report.csv",
    }


def beneficiaries():
    return [
        {
            "subject": "alice",
            "item_ref": "confirmed:item-1",
            "prefill": {
                "subject": "600519.SH",
                "doc_type": "annual_report",
                "period_start": "2024-01-01",
                "period_end": "2024-12-31",
                "disclosed_on": "2025-04-03",
            },
        }
    ]


async def test_collected_multipart_dates_processing_basis_and_retry(api):
    client, state, services = api
    state["service"] = "knowfeed"
    path = f"{INTERNAL}/service/collected-originals"

    async def send():
        return await client.post(
            path,
            params=params(),
            headers=header(private_origin()),
            files={"file": ("report.csv", CSV)},
            data={"beneficiaries": json.dumps(beneficiaries())},
        )

    first = await send()
    assert first.status_code == 201, first.text
    row = first.json()[0]
    assert row["created"]
    assert row["sha256"] == hashlib.sha256(CSV).hexdigest()
    assert not {"readings", "renditions"}.intersection(row)
    material = await services.library.repo.get_material(row["material_id"])
    assert material.description.period_end == date(2024, 12, 31)
    assert material.owner == "alice" and material.content_origin == "collected"
    uses = await services.library.repo.uses_of("alice", material.id)
    processing = [
        use
        for use in uses
        if use.use.startswith("processing:") and use.withdrawn_at is None
    ]
    assert len(processing) == 1 and processing[0].created_via == "knowfeed"
    second = await send()
    assert second.status_code == 201, second.text
    assert second.json()[0]["material_id"] == material.id
    assert not second.json()[0]["created"]
    # 用户撤回后重放交付，不能把加工同意重新签出来。
    await services.library.repo.withdraw_use(
        "alice", material.id, processing[0].use, services.library.now()
    )
    assert (await send()).status_code == 201
    uses = await services.library.repo.uses_of("alice", material.id)
    assert not any(
        use.use.startswith("processing:") and use.withdrawn_at is None for use in uses
    )


@pytest.mark.parametrize("content", ["{", '"bad"', "[1]", "[]", "{}", "null"])
async def test_invalid_beneficiaries_are_422_not_500(api, content):
    client, state, _ = api
    state["service"] = "knowfeed"
    response = await client.post(
        f"{INTERNAL}/service/collected-originals",
        params=params(),
        headers=header(private_origin()),
        files={"file": ("report.csv", CSV)},
        data={"beneficiaries": content},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "beneficiaries_invalid"


async def test_collected_file_required(api):
    client, state, _ = api
    state["service"] = "knowfeed"
    response = await client.post(
        f"{INTERNAL}/service/collected-originals",
        params=params(),
        headers=header(private_origin()),
        files={"beneficiaries": (None, json.dumps(beneficiaries()))},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "file_missing"


async def test_collected_receipt_lists_only_current_approved_readings_of_each_copy(
    api, db
):
    client, state, services = api
    state["service"] = "knowfeed"
    bens = beneficiaries()
    bens.append({**bens[0], "subject": "bob"})

    async def send():
        return await client.post(
            f"{INTERNAL}/service/collected-originals",
            params=params(),
            headers=header(private_origin()),
            files={"file": ("report.csv", CSV)},
            data={"beneficiaries": json.dumps(bens)},
        )

    first = await send()
    assert first.status_code == 201, first.text
    alice, bob = first.json()
    digest = text_digest(TextReading(body="sample", title=None, published_on=None))
    version = await services.library.repo.version(alice["material_id"], 1)
    assert version is not None
    approved_id = None
    async with db() as session:
        for kind, number, status in [
            ("text", 1, "ready"),
            ("text", 2, "ready"),
            ("text", 3, "failed"),
            ("text", 4, "ready"),
            ("pages", 1, "pending"),
            ("table", 1, "failed"),
        ]:
            key = uuid.uuid4()
            session.add(
                UserDataRendition(
                    id=key,
                    version_id=uuid.UUID(version.id),
                    kind=kind,
                    rendition_no=number,
                    processor="synthetic",
                    processor_version=str(number),
                    status=status,
                    sha256=digest if status == "ready" else None,
                    created_at=services.library.now(),
                )
            )
            if kind == "text" and number in (1, 2):
                await session.flush()
                if number == 2:
                    approved_id = key
                session.add(
                    ApprovedReading(
                        rendition_id=key,
                        version_id=uuid.UUID(version.id),
                        kind=kind,
                        operation=uuid.uuid4(),
                        current=number == 2,
                        approved_at=services.library.now(),
                    )
                )
        await session.commit()
    retry = await send()
    assert retry.status_code == 201, retry.text
    a, b = retry.json()
    assert a["material_id"] == alice["material_id"] and not a["created"]
    assert b["material_id"] == bob["material_id"]

    async def check(saved):
        request = dict(
            handoff=str(private_origin().handoff),
            subject=saved["subject"],
            item_ref=saved["item_ref"],
            version_no=saved["version_no"],
            sha256=saved["sha256"],
            material_id=saved["material_id"],
            kinds=["text", "pages", "table"],
        )
        response = await client.get(
            f"{INTERNAL}/processing/handoffs/{private_origin().handoff}",
            headers={"X-SunMoon-Item": json.dumps(request)},
        )
        assert response.status_code == 200
        return response.json()["readings"]

    assert approved_id is not None
    copy = await check(a)
    assert copy["text"]["state"] == "review"
    assert copy["text"]["reason"] == "evidence"
    async with db() as session:
        row = UserDataText(rendition_id=approved_id, body="wrong")
        session.add(row)
        await session.commit()
        assert (await check(a))["text"]["state"] == "review"
        row.body = "sample"
        await session.commit()
    copy = await check(a)
    assert copy["text"]["state"] == "ready"
    assert copy["text"]["rendition_no"] == 2
    assert copy["text"]["sha256"] == digest
    assert copy["text"]["rule"] == "2"
    assert all(copy[kind]["state"] != "ready" for kind in ("pages", "table"))
    assert all(value["state"] != "ready" for value in (await check(b)).values())


async def test_a_removed_copy_does_not_block_the_other_beneficiaries(api):
    """同一份交给几位：其中一位把自己那份删了，重试这一批时只跳过他，其他人照常交
    （以前整批 404，knowfeed 反复重试；opus-qwen 第 3 条）。被删的那位不重建，回包里
    没有他，knowfeed 把他那一项单独收成失败。"""
    client, state, services = api
    state["service"] = "knowfeed"
    bens = beneficiaries()
    bens.append({**bens[0], "subject": "bob"})

    async def send():
        return await client.post(
            f"{INTERNAL}/service/collected-originals",
            params=params(),
            headers=header(private_origin()),
            files={"file": ("report.csv", CSV)},
            data={"beneficiaries": json.dumps(bens)},
        )

    first = await send()
    assert first.status_code == 201, first.text
    alice, bob = first.json()
    await remove_from_web(client, alice["material_id"])
    retry = await send()
    assert retry.status_code == 201, retry.text
    assert [(r["subject"], r["material_id"], r["created"]) for r in retry.json()] == [
        ("bob", bob["material_id"], False)
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"basis": {"anything": "goes"}}, "beneficiary_invalid"),
        ({"basis": {"subscription_id": "s-1", "revision": "2"}}, "beneficiary_invalid"),
        ({"prefill": {"doc_type": "no_such_type"}}, None),
    ],
)
async def test_bad_basis_or_description_is_refused_before_storing(api, change, code):
    """依据只认确认单或订阅两种形状；描述核不过的不留孤儿对象。

    （opus-qwen 第 9 条）"""
    client, state, services = api
    state["service"] = "knowfeed"
    response = await client.post(
        f"{INTERNAL}/service/collected-originals",
        params=params(),
        headers=header(private_origin()),
        files={"file": ("report.csv", CSV)},
        data={"beneficiaries": json.dumps([{**beneficiaries()[0], **change}])},
    )
    assert response.status_code == 422, response.text
    if code:
        assert response.json()["code"] == code
    assert services.library.objects.data == {}


async def test_valid_bases_are_kept_in_the_provenance(api):
    client, state, services = api
    state["service"] = "knowfeed"
    confirmation = {"confirmation_id": "c-1", "item_id": "i-1"}
    subscription = {"subscription_id": "s-1", "revision": 2}
    bens = [
        {**beneficiaries()[0], "basis": confirmation},
        {**beneficiaries()[0], "subject": "bob", "basis": subscription},
    ]
    response = await client.post(
        f"{INTERNAL}/service/collected-originals",
        params=params(),
        headers=header(private_origin()),
        files={"file": ("report.csv", CSV)},
        data={"beneficiaries": json.dumps(bens)},
    )
    assert response.status_code == 201, response.text
    kept = []
    for row in response.json():
        material = await services.library.repo.get_material(row["material_id"])
        kept.append(material.provenance["basis"])
    assert kept == [confirmation, subscription]


async def test_collected_batch_is_atomic_and_replay_keeps_the_delivered_version(
    api, db
):
    import asyncio

    client, state, services = api
    state["service"] = "knowfeed"
    alice = beneficiaries()[0]
    bob = alice | {"subject": "bob", "item_ref": "confirmed:item-2"}
    changed = CSV + b"another,row\n"

    async def send(content, people):
        return await client.post(
            f"{INTERNAL}/service/collected-originals",
            params=params(),
            headers=header(private_origin()),
            files={"file": ("report.csv", content)},
            data={"beneficiaries": json.dumps(people)},
        )

    prefill = bob["prefill"]
    assert isinstance(prefill, dict)
    bad = bob | {"prefill": prefill | {"period_end": "invalid-date"}}
    assert (await send(CSV, [alice, bad])).status_code == 422
    lib = services.library
    assert await lib.repo.shelf("alice") == [] and await lib.repo.shelf("bob") == []

    await choose_display(lib, "alice", upload=(), collected=("knowlab",))
    left, right = await asyncio.gather(
        send(changed, [alice, bob]), send(changed, [alice, bob])
    )
    assert left.status_code == right.status_code == 201
    assert sorted(
        tuple(r["created"] for r in response.json()) for response in (left, right)
    ) == [(False, False), (True, True)]
    a, b = left.json()
    assert [x.material.id for x in await lib.column("alice", "knowlab")] == [
        a["material_id"]
    ]
    assert not await lib.column("alice", "knowbench")
    assert not await lib.column("bob", "knowlab")
    await choose_display(lib, "alice", upload=(), collected=("knowbench",), revision=1)
    for row in (a, b):
        assert (await lib.download(row["subject"], None, row["material_id"], 1))[
            1
        ] == changed

    from web_transfer import address, details

    from app.domain.user_data import kind_of
    from app.infrastructure.repositories.user_library import append_version

    base = {"material_id": a["material_id"], "version_no": 1}
    denied = await client.post(address(), json={**details(), "base": base})
    assert denied.status_code == 404
    # Preserve the historical two-version fixture without authorizing personal edits.
    version = lib.uploads.content_version(
        "alice", a["material_id"], 2, kind_of("report.csv", CSV), CSV, lib.now(), None
    )
    await lib.objects.put(version.object_key, CSV, version.media_type)
    async with db() as session, session.begin():
        stored = await append_version(session, version)
        assert stored.current_version == 2
    replay = await send(changed, [alice])
    assert replay.status_code == 201 and replay.json()[0]["version_no"] == 1
    assert not await lib.column("alice", "knowbench")
    stranger = bob | {"subject": "carol"}
    refused = await send(CSV, [stranger, alice])
    assert refused.status_code == 409 and await lib.repo.shelf("carol") == []
