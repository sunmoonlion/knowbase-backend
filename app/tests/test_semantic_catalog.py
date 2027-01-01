"""A definition, a planned use and a verified reference carry different evidence."""

import asyncio

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql

from app.application.services.semantic_catalog import candidates, reconcile
from app.domain import vocabulary
from app.domain.semantic_catalog import (
    CatalogConflict,
    Preset,
    SlotSource,
    SlotTerm,
    foundation,
    manifest,
)
from app.domain.semantic_index import CatalogInputs, CatalogQuery, Target, build_index
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository
from app.infrastructure.repositories.semantic_index import SemanticIndexRepository


def slots(label="年度金额", version="1", code="fin.year_amount"):
    return SlotSource(
        version=version,
        terms={"fin.year_amount": SlotTerm(group="fin", label=label)},
        presets={"amount": Preset(code=code, shape={"type": "number"})},
    )


def inputs(field="total_assets", code="BS.TOTAL_ASSETS"):
    return CatalogInputs(
        version=vocabulary.VOCAB_VERSION,
        classes={k: parent for k, (_, parent) in vocabulary.DOC_TYPES.items()},
        mappings={"statements-test." + field: code},
    )


async def seed(db, release="r1", edition="u1", terms=None, supply=None, install=True):
    async with db() as session, session.begin():
        return await reconcile(
            SemanticCatalogRepository(session),
            SemanticIndexRepository(session),
            release,
            edition,
            terms or slots(),
            supply or inputs(),
            install=install,
        )


def query(**kwargs):
    return CatalogQuery(release_id="r1", edition="u1", **kwargs)


def test_only_known_targets_and_complete_sources():
    with pytest.raises(ValueError, match="Invalid preset"):
        foundation(slots(code="missing"))
    sources = foundation(slots())
    with pytest.raises(ValueError, match="Incomplete"):
        manifest("r1", sources[:-1])
    with pytest.raises(ValueError, match="drift"):
        build_index("r1", "u1", sources, inputs(code="missing"))
    assert query(label="  ＡｂＣ  ").label == "abc"
    for invalid in (
        {"label": "  "},
        {"limit": 0},
        {"facets": {"bogus": ("x",)}},
        {"facets": {"class": ()}},
        {"offset": -1},
        {"tenant": "any"},
    ):
        with pytest.raises(ValidationError):
            query(**invalid)


async def test_atomic_concurrent_retry_and_immutable_versions(db):
    first, second = await asyncio.gather(seed(db), seed(db))
    assert first == second == await seed(db, install=False)
    # 0045/46/48/72 install classification, attributes and publication evidence.
    assert (
        await sql(
            db,
            """SELECT count(*) FROM semantic_source
            WHERE source IN ('knowbase.classification',
              'knowbase.attributes','knowbase.publication')""",
        )
        == 4
    )
    assert await sql(db, "SELECT count(*) FROM semantic_source") == 8
    assert (
        await sql(
            db,
            "SELECT count(*) FROM semantic_concept WHERE source='knowbase.member' "
            "AND kind='record_type'",
        )
        == 2
    )
    assert (
        await sql(
            db,
            "SELECT count(*) FROM semantic_concept WHERE source='knowbase.publication' "
            "AND revision='2' AND kind='knowledge_type'",
        )
        == 6
    )
    assert await sql(db, "SELECT count(*) FROM semantic_release_source") == 3
    assert await sql(db, "SELECT count(*) FROM semantic_index") == 1
    for name, reason in [("r1", "Release id"), ("r2", "Source revision")]:
        with pytest.raises(CatalogConflict, match=reason):
            await seed(db, name, terms=slots("改义"))
    assert await sql(db, "SELECT count(*) FROM semantic_release") == 1
    await seed(db, "r2", terms=slots("改义", "2"))
    async with db() as s:
        repo = SemanticCatalogRepository(s)
        old = await repo.resolve("r1", "knowlab.slot", "1", "fin.year_amount")
        new = await repo.resolve("r2", "knowlab.slot", "2", "fin.year_amount")
        assert (old.concept.label, new.concept.label) == ("年度金额", "改义")
        with pytest.raises(LookupError):
            await repo.resolve("r2", "knowlab.slot", "1", "fin.year_amount")
        with pytest.raises(LookupError):
            await repo.resolve("r1", "knowlab.slot", "1", "not_a_slot")


async def test_name_facets_alias_and_paging(db):
    await seed(db)
    async with db() as s:
        search = SemanticIndexRepository(s)
        filters = dict(
            label="营业收入",
            kind=("account",),
            facets={"statement": ("income",), "company_types": ("bank", "general")},
        )
        one = await candidates(search, query(**filters, limit=1))
        assert len(one.items) == 1 and not one.complete and one.next_cursor
        two = await candidates(search, query(**filters, limit=1), after=one.next_cursor)
        assert two.next_cursor is None and not two.complete
        assert {r.concept.code for r in one.items + two.items} == {
            "IS.BANK_OPERATING_INCOME",
            "IS.REVENUE",
        }
        alias = await candidates(search, query(label="归属于上市公司股东的净利润"))
        assert [r.concept.code for r in alias.items] == ["IS.NET_PROFIT_PARENT"]
        for facet, value, expected in [
            ("cas_element", "ifrs-full:Assets", "BS.TOTAL_ASSETS"),
            ("company_types", "bank", "IS.BANK_OPERATING_INCOME"),
            ("publisher", "媒体", "news"),
        ]:
            page = await candidates(
                search,
                query(
                    label="营业收入" if facet == "company_types" else None,
                    facets={facet: (value,)},
                ),
            )
            assert [r.concept.code for r in page.items] == [expected]
        wrong = query(label="营业收入", facets={"statement": ("balance",)})
        empty = await candidates(search, wrong)
        assert empty.complete and not empty.items


async def test_application_purpose_and_state_must_match_one_row(db):
    await seed(db)
    async with db() as s:
        search = SemanticIndexRepository(s)
        for app, purpose, stage, count in [
            ("knowbench", "data_question", "planned", 2),
            ("knowbench", "data_question", "contract", 0),
            ("knowbase", "data_question", "planned", 0),
            ("knowbase", "method_construction", "contract", 0),
            ("knowlab", "method_construction", "planned", 2),
            ("knowbase", "fact_standardization", "contract", 2),
        ]:
            page = await candidates(
                search,
                query(
                    label="营业收入",
                    application=(app,),
                    purpose=(purpose,),
                    stage=(stage,),
                ),
            )
            assert len(page.items) == count and page.complete
        actual = await search.references_for(
            "r1",
            "u1",
            Target(source="knowbase.account", revision="2", code="IS.REVENUE"),
        )
        assert actual == []
        with pytest.raises(LookupError):
            await candidates(search, CatalogQuery(release_id="r1", edition="missing"))


async def test_reverse_references_follow_index_edition_not_latest(db):
    release, index = await seed(db)
    with pytest.raises(CatalogConflict, match="Index edition"):
        await seed(db, supply=inputs("revised"))
    again, updated = await seed(db, edition="u2", supply=inputs("revised"))
    assert release == again and index.digest != updated.digest
    target = Target(source="knowbase.account", revision="2", code="BS.TOTAL_ASSETS")
    async with db() as s:
        search = SemanticIndexRepository(s)
        for edition, name in [("u1", "total_assets"), ("u2", "revised")]:
            (ref,) = await search.references_for("r1", edition, target)
            assert ref.location == "statements-test." + name
        with pytest.raises(LookupError):
            await search.references_for(
                "r1", "u1", target.model_copy(update={"revision": "8"})
            )


@pytest.mark.parametrize(
    ("table", "reason"),
    [
        ("semantic_label", "Label mismatch"),
        ("semantic_use", "Usage projection mismatch"),
        ("semantic_reference", "Reference projection mismatch"),
    ],
)
async def test_reconciliation_rejects_lost_rows(db, table, reason):
    await seed(db)
    async with db() as s, s.begin():
        await s.execute(text(f"DELETE FROM {table}"))
    with pytest.raises(CatalogConflict, match=reason):
        await seed(db)


async def test_forward_binding_checks_artifact_target_and_location(db):
    await seed(db)
    target = Target(source="knowbase.account", revision="2", code="BS.TOTAL_ASSETS")
    async with db() as s:
        search = SemanticIndexRepository(s)
        (ref,) = await search.references_for("r1", "u1", target)
        await search.check_reference(
            "r1",
            "u1",
            "knowbase",
            ref.location,
            ref.artifact_digest,
            target,
            purpose="source_mapping",
        )
        for location, digest, code in [
            (ref.location, "0" * 64, target.code),
            (ref.location, ref.artifact_digest, "IS.REVENUE"),
            ("unknown", ref.artifact_digest, target.code),
        ]:
            with pytest.raises(CatalogConflict, match="No matching field"):
                await search.check_reference(
                    "r1",
                    "u1",
                    "knowbase",
                    location,
                    digest,
                    target.model_copy(update={"code": code}),
                    purpose="source_mapping",
                )


async def test_cursor_cannot_skip_other_editions_facets_or_previous_pages(db):
    release, _ = await seed(db)
    await seed(db, edition="u2", supply=inputs("other"))
    await seed(db, release="r2")
    async with db() as s:
        repo = SemanticIndexRepository(s)
        first = await candidates(repo, query(limit=5))
        assert first.next_cursor and not first.complete
        for change in (
            {"edition": "u2"},
            {"release_id": "r2"},
            {"label": "银行"},
            {"facets": {"statement": ("income",)}},
            {"application": ("knowfeed",)},
            {"purpose": ("supply_matching",)},
            {"stage": ("contract",)},
        ):
            with pytest.raises(ValueError, match="different selection"):
                await candidates(
                    repo, query().model_copy(update=change), after=first.next_cursor
                )
        with pytest.raises(ValidationError):
            query(offset=0)
        with pytest.raises(ValueError, match="different selection"):
            await candidates(
                repo,
                query(),
                after=first.next_cursor.model_copy(
                    update={
                        "last": first.next_cursor.last.model_copy(
                            update={"code": "absent"}
                        )
                    }
                ),
            )
        page = first
        keys = []
        while True:
            keys.extend((hit.source, hit.concept.code) for hit in page.items)
            assert not page.complete and len(keys) <= release.concepts
            if page.next_cursor is None:
                break
            page = await candidates(repo, query(limit=19), after=page.next_cursor)
        assert keys == sorted(set(keys)) and len(keys) == release.concepts


async def test_observed_location_requires_same_application_contract_in_that_edition(db):
    await seed(db)
    await seed(db, edition="u2")
    target = Target(source="knowbase.account", revision="2", code="BS.TOTAL_ASSETS")
    async with db() as s:
        search = SemanticIndexRepository(s)
        (ref,) = await search.references_for("r1", "u1", target)

        async def verify(edition, purpose):
            await search.check_reference(
                "r1",
                edition,
                "knowbase",
                ref.location,
                ref.artifact_digest,
                target,
                purpose=purpose,
            )

        await verify("u1", "source_mapping")
        with pytest.raises(CatalogConflict):
            await verify("u1", "fact_standardization")
        await s.execute(
            text(
                "UPDATE semantic_use SET stage='planned'"
                " WHERE application='knowbase' AND purpose='source_mapping'"
                " AND edition='u1' AND code='BS.TOTAL_ASSETS'"
            )
        )
        await verify("u2", "source_mapping")
        with pytest.raises(CatalogConflict):
            await verify("u1", "source_mapping")
