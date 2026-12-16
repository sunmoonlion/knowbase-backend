"""Owner-signed method reads remain tied to one path and one material version."""

from datetime import timedelta
from uuid import uuid4

import pytest
from test_durable_delivery_db import db as db
from test_registered_data_functions import world as world

from app.domain.method_reads import (
    MethodNode,
    MethodParentRequest,
    MethodRead,
    MethodWithdrawal,
)
from app.domain.user_data import UserDataError
from app.domain.user_runs import GrantRequestItem, InputPin


def withdraw(receipt):
    return MethodWithdrawal(
        operation_id=uuid4(), revision=receipt.revision, preview_id=receipt.preview_id
    )


async def siblings(world):
    material, version = await world.lib.upload("alice", "scope.txt", b"approved-v1")
    await world.lib.show("alice", material.id, "app:knowbench")
    root = MethodNode(
        call_id=uuid4(), method_id=uuid4(), definition_digest="sha256:" + "a" * 64
    )
    node = MethodNode(
        call_id=uuid4(),
        method_id=uuid4(),
        definition_digest="sha256:" + "b" * 64,
        version=7,
    )
    read = MethodRead(
        task_id=uuid4(),
        path=(root, node),
        material_id=material.id,
        version_no=1,
        purpose="核验同一版来源",
    )
    first = MethodParentRequest(
        read=read,
        expires_at=world.runs.now() + timedelta(minutes=5),
        sha256=version.sha256,
    )
    parent = await world.runs.method_parent_grant("alice", "knowbench", first)
    second = another_path(first)
    for request in (first, second):
        await world.runs.consent_method_read("alice", "knowbench", parent.id, request)
    return parent, first, second


def another_path(first):
    root, node = first.read.path
    return first.model_copy(
        update={
            "read": first.read.model_copy(
                update={"path": (root, node.model_copy(update={"call_id": uuid4()}))}
            )
        }
    )


async def read(world, request):
    return await world.facts(
        name="read_method_input",
        method_read=request.read.model_dump(mode="json"),
        material_id=str(request.read.material_id),
        version_no=request.read.version_no,
    )


async def test_simultaneous_paths_and_inflight_revocation(world, monkeypatch):
    parent, first, second = await siblings(world)
    assert (await read(world, first))["text"] == "approved-v1"
    assert (await read(world, second))["text"] == "approved-v1"
    leaf = str(first.read.path[-1].call_id)
    fetch = world.runs._fetch

    async def revoke_during_read(*args, **kwargs):
        content = await fetch(*args, **kwargs)
        receipt = await world.runs.method_receipt("alice", "knowbench", leaf)
        assert receipt.in_flight == 1 and receipt.released == 1
        await world.runs.revoke_method_read(
            "alice", "knowbench", parent.id, leaf, withdraw(receipt)
        )
        return content

    with monkeypatch.context() as patch:
        patch.setattr(world.runs, "_fetch", revoke_during_read)
        assert "error" in await read(world, first)
    ended = await world.runs.method_receipt("alice", "knowbench", leaf)
    assert ended.in_flight == 0 and ended.released == 1
    with monkeypatch.context() as patch:

        async def no_access(*args, **kwargs):
            pytest.fail("a withdrawn path must stop before object access")

        patch.setattr(world.runs, "_fetch", no_access)
        assert "error" in await read(world, first)
    assert (await read(world, second))["text"] == "approved-v1"
    with pytest.raises(UserDataError):
        await world.runs.consent_method_read("alice", "knowbench", parent.id, first)


async def test_hiding_candidates_preserves_signed_paths_but_grants_no_new_ones(world):
    parent, first, second = await siblings(world)
    material_id = str(first.read.material_id)
    await world.lib.hide("alice", material_id, "app:knowbench")
    await world.lib.add_version("alice", material_id, "scope.txt", b"unshared-v2")
    assert (await read(world, first)).get("text") == "approved-v1"
    assert (await read(world, second)).get("text") == "approved-v1"
    with pytest.raises(UserDataError):
        await world.runs.consent_method_read(
            "alice", "knowbench", parent.id, another_path(first)
        )
    await world.runs.consent_method_read("alice", "knowbench", parent.id, first)
    await world.runs.revoke_by_user("alice", parent.id)
    assert "error" in await read(world, first)
    assert "error" in await read(world, second)


@pytest.mark.parametrize(
    "boundary", ["before_parent", "before_path", "parent_withdrawn"]
)
async def test_issuance_rechecks_under_lock(world, monkeypatch, boundary):
    parent, first, _ = await siblings(world)
    material = str(first.read.material_id)
    repo = world.runs.runs
    method = "add_grant" if boundary == "before_parent" else "store_method_read"
    insert = getattr(repo, method)

    async def change(*args, **kwargs):
        if boundary == "parent_withdrawn":
            await world.runs.revoke_by_user("alice", parent.id)
        else:
            await world.lib.hide("alice", material, "app:knowbench")
        return await insert(*args, **kwargs)

    monkeypatch.setattr(repo, method, change)
    third = another_path(first)
    with pytest.raises(UserDataError) as err:
        if boundary == "before_parent":
            await world.runs.method_parent_grant(
                "alice",
                "knowbench",
                third.model_copy(
                    update={"read": third.read.model_copy(update={"task_id": uuid4()})}
                ),
            )
        else:
            await world.runs.consent_method_read("alice", "knowbench", parent.id, third)
    assert err.value.code == (
        "grant_inactive" if boundary == "parent_withdrawn" else "not_shown"
    )
    assert "error" in await read(world, third)
    assert ("error" in await read(world, first)) == (boundary == "parent_withdrawn")


async def test_general_delegation_cannot_be_rebound_to_a_method(world):
    _, first, _ = await siblings(world)
    request = another_path(first)
    item = GrantRequestItem(
        InputPin(str(request.read.material_id), 1, request.sha256),
        "display",
        "app:knowbench",
    )
    for ref in ("formal-task:" + str(request.read.task_id), request.read.parent_ref):
        general = await world.runs.grant_by_user(
            "alice", "knowbench", "delegation", ref, [item]
        )
        with pytest.raises(UserDataError):
            await world.runs.consent_method_read(
                "alice", "knowbench", general.id, request
            )
    assert "error" in await read(world, request)


async def test_version_limited_display_cannot_issue_a_different_version(world, db):
    from sqlalchemy import update

    from app.infrastructure.models.user_data import UserDataUse

    _, first, _ = await siblings(world)
    _, version = await world.lib.add_version(
        "alice", str(first.read.material_id), "scope.txt", b"unshared-v2"
    )
    async with db() as session, session.begin():
        await session.execute(
            update(UserDataUse)
            .where(
                UserDataUse.item_id == first.read.material_id,
                UserDataUse.use == "app:knowbench",
            )
            .values(version_no=1)
        )
    second = first.model_copy(
        update={
            "read": first.read.model_copy(update={"version_no": 2}),
            "sha256": version.sha256,
        }
    )
    with pytest.raises(UserDataError) as err:
        await world.runs.method_parent_grant("alice", "knowbench", second)
    assert err.value.code == "not_shown"
    assert (await read(world, first))["text"] == "approved-v1"


async def test_receipt_is_a_lookup_after_hide_revoke_or_lost_reply(world):
    parent, first, _ = await siblings(world)
    third = another_path(first)
    leaf = str(third.read.path[-1].call_id)
    lookup = world.runs.method_receipt
    approve = world.runs.approve_method_read
    assert await lookup("alice", "knowbench", leaf) is None
    original = await approve("alice", "knowbench", third)
    assert original.state == "active" and str(original.grant_id) == parent.id
    assert original.revision == parent.revision and original.read == third.read
    assert original.sha256 == third.sha256
    assert await lookup("bob", "knowbench", leaf) is None
    with pytest.raises(UserDataError):
        await lookup("alice", "knowlab", leaf)
    await world.lib.hide("alice", str(third.read.material_id), "app:knowbench")
    assert await lookup("alice", "knowbench", leaf) == original
    assert await approve("alice", "knowbench", third) == original
    with pytest.raises(UserDataError):
        await approve(
            "alice", "knowbench", third.model_copy(update={"sha256": "9" * 64})
        )
    with pytest.raises(UserDataError):
        await world.runs.revoke_method_read(
            "alice", "knowbench", parent.id, str(uuid4()), withdraw(original)
        )
    action = withdraw(original)
    await world.runs.revoke_method_read("alice", "knowbench", parent.id, leaf, action)
    ended = await lookup("alice", "knowbench", leaf)
    assert ended.state == "revoked" and ended.revoked_at
    await world.runs.revoke_method_read("alice", "knowbench", parent.id, leaf, action)
    assert await lookup("alice", "knowbench", leaf) == ended
    with pytest.raises(UserDataError):
        await approve("alice", "knowbench", third)
    assert (
        await lookup("alice", "knowbench", str(first.read.path[-1].call_id))
    ).state == "active"
    await world.runs.revoke_by_user("alice", parent.id)
    assert (
        await lookup("alice", "knowbench", str(first.read.path[-1].call_id))
    ).state == "revoked"


async def test_changed_preview_and_duplicate_read_have_no_second_effect(
    world, monkeypatch
):
    parent, first, second = await siblings(world)
    leaf = str(first.read.path[-1].call_id)
    stale = await world.runs.method_receipt("alice", "knowbench", leaf)
    op = str(uuid4())
    await world.runs.read_for_method("alice", first.read, op)
    active = await world.runs.method_receipt("alice", "knowbench", leaf)
    assert (
        active.released == 1
        and active.in_flight == 0
        and stale.preview_id != active.preview_id
    )

    async def never(*args, **kwargs):
        pytest.fail("no second object read")

    monkeypatch.setattr(world.runs, "_fetch", never)
    with pytest.raises(UserDataError) as err:
        await world.runs.read_for_method("alice", first.read, op)
    assert err.value.code == "read_already_started"
    for bad in (
        withdraw(stale),
        withdraw(active).model_copy(update={"revision": active.revision + 1}),
    ):
        with pytest.raises(UserDataError) as error:
            await world.runs.revoke_method_read(
                "alice", "knowbench", parent.id, leaf, bad
            )
        assert error.value.code == "preview_changed"
    action = withdraw(active)
    ended = await world.runs.revoke_method_read(
        "alice", "knowbench", parent.id, leaf, action
    )
    assert ended.withdrawal_id == action.operation_id
    other = str(second.read.path[-1].call_id)
    receipt = await world.runs.method_receipt("alice", "knowbench", other)
    with pytest.raises(UserDataError) as conflict:
        await world.runs.revoke_method_read(
            "alice",
            "knowbench",
            parent.id,
            other,
            action.model_copy(update={"preview_id": receipt.preview_id}),
        )
    assert conflict.value.code == "withdrawal_conflict"
    assert (
        await world.runs.method_receipt("alice", "knowbench", other)
    ).state == "active"
