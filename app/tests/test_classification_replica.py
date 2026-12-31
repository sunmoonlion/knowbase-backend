"""Single-build adoption under missed, late and incompatible releases."""

from copy import deepcopy

import pytest
from test_classification_delivery import recipient as recipient
from test_durable_delivery_db import db as db

from app.application.classification_replica import Pending, Replica
from app.domain.classification_sync import ROOT, checksum


async def test_cold_start_grant_and_no_replayed_report(recipient):
    c, _ = recipient
    reports = []

    async def api(method, path, body=None) -> dict:
        if body:
            reports.append(body)
        res = await c.request(method, path, json=body)
        assert res.status_code == 200, res.status_code
        if len(reports) == 1 and body:
            raise TimeoutError
        return res.json()

    replica = Replica(api)
    with pytest.raises(TimeoutError):
        await replica.refresh()
    current = await replica.refresh()
    assert len(reports) == 1
    assert current.revision == 1 and len(current.definition.industries) == 29
    restarted = Replica(api)
    assert (await restarted.refresh()) == current
    assert len(reports) == 1


async def test_lost_notifications_same_revision_substitution_and_late_reply(recipient):
    c, _ = recipient
    first = (await c.get(ROOT)).json()
    current = deepcopy(first)
    log = []

    async def api(method, path, body=None) -> dict:
        if method == "GET":
            return deepcopy(current)
        assert body is not None
        log.append(body)
        current.update(body)
        return body

    client = Replica(api)
    await client.refresh()
    current["revision"] = 4
    current["definition"]["industries"][0]["label"] = "发布新名称"
    current["digest"] = checksum(current["definition"])
    assert (await client.refresh()).revision == 4
    prior = deepcopy(current)
    current = first
    with pytest.raises(Pending):
        await client.refresh()
    assert len(log) == 2
    current = deepcopy(prior)
    current["definition"]["industries"][0]["label"] = "同版异文"
    current["digest"] = checksum(current["definition"])
    with pytest.raises(Pending):
        await client.refresh()
    assert log[-1]["issue"] == "revision_conflict"
    for field, issue in (
        ("program", "unsupported_program"),
        ("term", "dependency_missing"),
    ):
        current = deepcopy(prior)
        current["revision"] = 5
        current["definition"][field] = (
            999
            if field == "program"
            else dict(current["definition"][field], source="unknown")
        )
        current["digest"] = checksum(current["definition"])
        with pytest.raises(Pending):
            await client.refresh()
        assert log[-1]["applied"] == 4 and log[-1]["issue"] == issue
    current = deepcopy(prior)
    current["revision"] = 6
    assert (await client.refresh()).revision == 6
    current = first
    assert (await client.history(1)).revision == 1
    assert client.current and client.current.revision == 6


async def test_same_word_and_revision_cannot_replace_meaning(recipient):
    c, _ = recipient
    changed = (await c.get(ROOT)).json()
    changed["definition"]["term"]["digest"] = "a" * 64
    changed["digest"] = checksum(changed["definition"])

    async def exchange(method, path, body=None):
        return changed if method == "GET" else body

    replica = Replica(exchange)
    with pytest.raises(Pending, match="dependency_missing"):
        await replica.refresh()
    assert replica.current is None
    with pytest.raises(Pending, match="dependency_missing"):
        await replica.history(1)


async def test_check_one_release_for_all_selected_industries(recipient):
    from app.application.classification_replica import check_research
    from app.domain.classification import IndustryPin

    c, _ = recipient
    calls = []

    async def exchange(method, path, body=None):
        calls.append(method)
        return (await c.request(method, path, json=body)).json()

    client = Replica(exchange)
    await check_research(client, [IndustryPin()])
    assert not calls
    selected = IndustryPin(industry="ind_0021", classification_revision=1)
    await check_research(
        client, [selected, IndustryPin(industry="ind_0001", classification_revision=1)]
    )
    assert calls.count("GET") == 1
    for invalid in [
        IndustryPin(industry="ind_0021", classification_revision=2),
        IndustryPin(industry="ind_9999", classification_revision=1),
    ]:
        with pytest.raises(ValueError):
            await check_research(client, [selected, invalid])
