"""A candidate is separate from official lookups even after a successful trial."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_standard_fields_db import BASE, FIELDS, correct, issue
from test_user_facts_db import world as world

from app.domain.standard_trial import Edit
from app.domain.statement_mapping import ACCOUNTS, RULE
from app.domain.user_data import UserDataError
from app.domain.user_facts import FactQuery
from app.infrastructure.repositories import standard_work

SAVE = BASE + "/drafts"
TRY = BASE + "/trials"
RECEIPT = BASE + "/receipts/"
RULES = BASE + "/rules"


async def prepare(editor, db, world, monkeypatch):
    client, user = editor
    user.roles = ("knowbase.standards",)
    issue(monkeypatch, label="本期营业收入")
    await world.publish("600519.SH", 1500, 300, 1300)
    [row] = (await client.get(FIELDS)).json()["rows"]
    return dict(
        operation=str(uuid4()),
        version=0,
        base=RULE,
        row=row["raw"]["id"],
        table_digest=row["table_digest"],
        rule=dict(
            account_revision=ACCOUNTS.revision,
            account_digest=ACCOUNTS.digest,
            document="annual_report",
            subject="600519.SH",
            statement="合并利润表",
            scope="consolidated",
            start="2020-01-01",
            until=None,
            except_on=[],
            inputs=[dict(label="本期营业收入", unit="万元")],
            target="IS.REVENUE",
            formula="copy",
            precision=2,
            reason="核对本期合并报表附注与计量币种一致",
        ),
    )


async def allow(db, user):
    await sql(
        db,
        "INSERT INTO standard_authority(subject,can_draft) VALUES(:u,true)",
        u=user.subject,
    )


def trial(draft):
    return dict(
        operation=str(uuid4()),
        draft=draft["draft"],
        version=draft["version"],
        digest=draft["digest"],
        samples={
            "normal": {"values": ["100"], "expected": "1000000"},
            "negative": {"values": ["-2.0025"], "expected": "-20025"},
            "zero": {"values": ["0"], "expected": "0"},
            "missing": {"values": [None], "expected": None},
            "boundary": {"values": ["0.000001"], "expected": "0.01"},
        },
        history="15000000",
    )


async def submit(client, path, payload):
    response = await client.post(path, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def counts(db):
    return await sql(
        db,
        """SELECT jsonb_build_array(
        (SELECT count(*) FROM user_data_fact),(SELECT count(*) FROM user_data_fact_raw),
        (SELECT count(*) FROM user_data_rendition),
        (SELECT count(*) FROM reading_attempt),(SELECT count(*) FROM outbox_message),
        (SELECT count(*) FROM user_data_run_grant),(SELECT count(*) FROM data_case),
        (SELECT count(*) FROM user_data_read))""",
    )


async def test_draft_and_trials_require_separate_authority_and_expectations(
    editor, db, world, monkeypatch
):
    client, user = editor
    change = await prepare(editor, db, world, monkeypatch)
    fixed = await counts(db)
    assert (await client.post(SAVE, json=change)).status_code == 403
    await allow(db, user)
    user.roles = ("knowbase.intake",)
    assert (await client.post(SAVE, json=change)).status_code == 403
    user.roles = ("knowbase.standards",)
    draft = await submit(client, SAVE, change)
    assert (
        draft["draft"] == draft["operation"] == change["operation"]
        and draft["version"] == 1
    )
    assert draft["rule"] == change["rule"]
    rules = (await client.get(RULES)).json()
    assert rules["drafts"] == [draft] and rules["can_draft"]
    assert rules["active"]["合并利润表"]["营业收入"]["code"] == "IS.REVENUE"
    choices = (await client.get(BASE + "/choices/" + change["row"])).json()
    assert choices["revision"]["current"] == draft
    assert change["rule"]["inputs"][0] in choices["inputs"]

    command = trial(draft)
    for bad in ("normal", "negative", "zero", "missing", "boundary"):
        invalid = deepcopy(command)
        del invalid["samples"][bad]
        assert (await client.post(TRY, json=invalid)).status_code == 422
    failed = deepcopy(command)
    failed["operation"] = str(uuid4())
    failed["samples"]["negative"]["expected"] = "0"
    result = await submit(client, TRY, failed)
    assert result["passed"] is False and not result["checks"]["negative"]["passed"]
    checks = await submit(client, TRY, command)
    assert checks["passed"] and len(checks["checks"]) == 6
    assert checks["row"] == change["row"]
    history = checks["checks"]["history"]
    assert history["old"] is None and history["new"] == "15000000.00"
    assert history["rows"] == [1] and history["old_issue"] == "unmapped"
    assert checks["checks"]["zero"]["new"] == "0.00"
    assert checks["checks"]["missing"]["new"] is None
    assert (await client.get(RECEIPT + command["operation"])).json() == checks
    assert (await client.get(SAVE + "/" + draft["draft"])).json()["trial"] == checks
    assert fixed == await counts(db)
    rows = await world.runs.query_market("alice", FactQuery(codes=("IS.REVENUE",)))
    assert len(rows) == 1 and rows[0].period_end.year == 2024
    user.subject = "other"
    assert (await client.get(RECEIPT + command["operation"])).status_code in (403, 404)
    assert (await client.post(TRY, json=command)).status_code == 403


async def test_same_operation_different_text_and_concurrent_edits(
    editor, db, world, monkeypatch
):
    client, user = editor
    payload = await prepare(editor, db, world, monkeypatch)
    await allow(db, user)
    first, second = await asyncio.gather(
        *(submit(client, SAVE, payload) for _ in range(2))
    )
    assert first == second
    assert (await client.get(RECEIPT + first["operation"])).json() == first
    rule = payload["rule"]
    other = payload | dict(rule=rule | dict(precision=3))
    assert (await client.post(SAVE, json=other)).status_code == 409
    req = trial(first)
    a, b = await asyncio.gather(*(submit(client, TRY, req) for _ in range(2)))
    assert a == b and a["passed"]
    assert (await client.post(TRY, json=req | {"history": "1"})).status_code == 409
    commands = [
        other
        | dict(
            operation=str(uuid4()),
            draft=first["draft"],
            version=1,
            rule=rule | dict(precision=n),
        )
        for n in (3, 4)
    ]
    other_editor = SimpleNamespace(subject="editor-2", roles=user.roles)
    await allow(db, other_editor)

    async def amend(actor, command):
        async with db() as session:
            try:
                result = await standard_work.submit(
                    session, actor, Edit.model_validate(command)
                )
            except UserDataError as error:
                return error.status
            assert result.operation.hex == command["operation"].replace("-", "")
            return 200

    changed = await asyncio.gather(
        amend(user, commands[0]), amend(other_editor, commands[1])
    )
    assert sorted(changed) == [200, 409]
    stale = commands[changed.index(409)] | dict(operation=str(uuid4()))
    assert (await client.post(SAVE, json=stale)).status_code == 409
    latest = (await client.get(SAVE + "/" + first["draft"])).json()
    assert latest["current"]["version"] == 2 and latest["trial"] is None
    assert latest["current"]["digest"] != first["digest"]
    assert (
        await client.post(TRY, json=req | dict(operation=str(uuid4())))
    ).status_code == 409
    assert (await client.get(RECEIPT + req["operation"])).json() == a
    assert await sql(db, "SELECT count(*) FROM standard_work") == 3
    await sql(db, "DELETE FROM standard_authority")
    assert (await client.get(RECEIPT + req["operation"])).status_code == 403
    assert (await client.post(SAVE, json=payload)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM standard_work") == 3


@pytest.mark.parametrize(
    "problem",
    [
        "scope",
        "unit",
        "label",
        "account",
        "subject",
        "revision",
        "table",
        "duplicate",
        "future",
        "source",
    ],
)
async def test_unproven_rules_have_no_effects(editor, db, world, monkeypatch, problem):
    client, user = editor
    payload = await prepare(editor, db, world, monkeypatch)
    await allow(db, user)
    rule = payload["rule"]
    if problem == "scope":
        rule["scope"] = "parent"
    elif problem == "unit":
        rule["inputs"][0]["unit"] = "元"
    elif problem == "label":
        rule["inputs"][0]["label"] = "营业总收入"
    elif problem == "account":
        rule["account_digest"] = "3" * 64
    elif problem == "subject":
        rule["subject"] = "600008.SH"
    elif problem == "revision":
        payload["base"] = "obsolete"
    elif problem == "table":
        payload["table_digest"] = "9" * 64
    elif problem == "duplicate":
        rule["formula"] = "sum"
        rule["inputs"] *= 2
    elif problem == "future":
        rule["start"] = "2030-01-01"
    else:
        await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    before = await counts(db)
    result = await client.post(SAVE, json=payload)
    assert result.status_code in ((404,) if problem == "source" else (409, 422)), (
        result.text
    )
    assert (
        await counts(db) == before
        and await sql(db, "SELECT count(*) FROM standard_work") == 0
    )


async def test_upgrade_and_refuse_to_lose_a_trial(editor, db, world, monkeypatch):
    scripts = [
        next((ROOT / "alembic/versions").glob(f"*_{n}_*.py"))
        for n in ("0055", "0057", "0058")
    ]

    async def migrate(direction):
        async with db() as session, session.begin():
            await (await session.connection()).run_sync(
                _run, scripts if direction == "upgrade" else scripts[::-1], direction
            )

    client, user = editor
    change = await prepare(editor, db, world, monkeypatch)
    fixed = await counts(db)
    await migrate("downgrade")
    await migrate("upgrade")
    assert fixed == await counts(db)
    await allow(db, user)
    draft = await submit(client, SAVE, change)
    example = await submit(client, TRY, trial(draft))
    with pytest.raises(DBAPIError, match="cannot discard standard work"):
        await migrate("downgrade")
    assert (await client.get(RECEIPT + example["operation"])).json() == example
    await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    assert (await client.get(RECEIPT + example["operation"])).status_code == 404
    assert (await client.get(RULES)).json()["drafts"] == []
    assert (await client.get(SAVE + "/" + draft["draft"])).status_code == 404
    assert fixed == await counts(db)


async def test_new_public_version_blocks_a_trial_but_keeps_the_receipt(
    editor, db, world, monkeypatch
):
    client, user = editor
    payload = await prepare(editor, db, world, monkeypatch)
    await allow(db, user)
    draft = await submit(client, SAVE, payload)
    await correct(world)
    before = await counts(db)
    assert (await client.post(TRY, json=trial(draft))).status_code == 409
    assert (await client.get(RECEIPT + draft["operation"])).json() == draft
    assert (await client.get(BASE + "/choices/" + payload["row"])).json()[
        "can_draft"
    ] is False
    assert await counts(db) == before
