"""Compare verified sibling contracts and the installed reference catalog.

Run from knowbase-backend/app as python -m scripts.semantic_foundation.
No service endpoint, credential, live workload or business record is used.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path

from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.application.services.semantic_catalog import candidates, reconcile
from app.domain.semantic_catalog import (
    CatalogConflict,
    SlotSource,
    fingerprint,
    foundation,
    manifest,
)
from app.domain.semantic_index import (
    EDITION,
    RELEASE,
    CatalogInputs,
    CatalogQuery,
    Purpose,
    Target,
    UsageIndex,
    build_index,
)
from app.domain.statement_mapping import locations
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository
from app.infrastructure.repositories.semantic_index import SemanticIndexRepository
from app.infrastructure.semantic_foundation import SLOTS, check_pins
from core.config import get_settings

WORKSPACE = Path(__file__).resolve().parents[4]

# Run the real provider and generated consumer separately, with separate module trees.
_READ_SLOTS = """
import json, sys
from typing import get_args
sys.path.insert(0, ".")
"""
_BUILD = """
presets={}
versions=set()
for name in get_args(method.SlotPresetKind):
    slot=method.build_slot_preset(name,description="验证预设")
    payload=slot.model_dump(mode="json",by_alias=True)
    meaning=payload["meaning"]
    versions.add(meaning["vocab_version"])
    presets[name]={"code":meaning["domain_id"],"shape":payload["schema"]}
version,=versions
print(json.dumps(dict(version=version,terms=method.SLOT_MEANING_CATALOG,presets=presets)))
"""
_READ_FEED = """
import json, sys
sys.path.insert(0, ".")
from app.domain.supply import vocabulary
print(json.dumps(dict(
    version=vocabulary.VOCAB_VERSION, classes=vocabulary.DOC_TYPE_CLASS
)))
"""


def _probe(name: str, program: str) -> str:
    root = WORKSPACE / f"{name}-app" / f"{name}-backend" / "app"
    return subprocess.run(
        [str(root / ".venv/bin/python"), "-I", "-B", "-c", program],
        cwd=root,
        check=True,
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        timeout=45,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


def _validate_sources(accounts: dict[str, object], snapshot: dict[str, object]) -> None:
    provider = WORKSPACE / "knowbase-app/contracts/data-request/v1"
    if accounts != json.loads((provider / "chart-of-accounts.json").read_bytes()):
        raise ValueError("Shared account source drift")
    lock = WORKSPACE / "knowfeed-app/contracts" / "knowbase-vocabulary-lock.json"
    pinned = json.loads(lock.read_bytes())
    schema = "contracts/data-request/v1/vocabulary.json"
    data = (WORKSPACE / "knowbase-app" / schema).read_bytes()
    if (
        pinned["provider"] != "knowbase-app"
        or pinned["schema"] != schema
        or pinned["sha256"] != hashlib.sha256(data).hexdigest()
        or snapshot != json.loads(data)
    ):
        raise ValueError("KnowFeed vocabulary lock or KnowBase snapshot drift")


def checked_sources() -> tuple[SlotSource, CatalogInputs]:
    lab = _probe(
        "knowlab",
        _READ_SLOTS
        + "from app.domain.knowbots import formal_method as method\n"
        + _BUILD,
    )
    bench = _probe(
        "knowbench",
        _READ_SLOTS
        + "from app.domain.workbench import formal_method_generated as method\n"
        + _BUILD,
    )
    slots = SlotSource.model_validate_json(lab)
    if slots != SlotSource.model_validate_json(bench):
        raise ValueError("KnowLab and KnowBench types or presets disagree")
    accounts, docs, _ = foundation(slots)
    _validate_sources(accounts.raw, docs.raw)
    supply = json.loads(_probe("knowfeed", _READ_FEED))
    return slots, CatalogInputs(**supply, mappings=locations())


async def check_readers(
    search: SemanticIndexRepository, index: UsageIndex, total: int
) -> None:
    """Check the consumers' intended purposes independently of index.uses."""
    for ref in index.references:
        purpose: Purpose
        match ref.application, ref.source:
            case "knowlab", "knowlab.slot":
                purpose = "method_construction"
            case "knowbench", "knowlab.slot":
                purpose = "method_execution"
            case "knowfeed", "knowbase.document":
                purpose = "supply_matching"
            case "knowbase", "knowbase.account":
                purpose = "source_mapping"
            case _:
                raise CatalogConflict("Unexpected application reference")
        await search.check_reference(
            index.release_id,
            index.edition,
            ref.application,
            ref.location,
            ref.artifact_digest,
            Target(source=ref.source, revision=ref.revision, code=ref.code),
            purpose=purpose,
        )
    # Walk all three pinned vocabularies through the application read path.
    query = CatalogQuery(release_id=index.release_id, edition=index.edition, limit=50)
    cursor = None
    seen = set()
    while True:
        page = await candidates(search, query, after=cursor)
        for item in page.items:
            key = (item.source, item.revision, item.concept.code)
            if key in seen:
                raise CatalogConflict("Repeated definition across pages")
            seen.add(key)
        cursor = page.next_cursor
        if cursor is None:
            break
    if len(seen) != total:
        raise CatalogConflict("Incomplete catalog traversal")


async def run(slots: SlotSource, inputs: CatalogInputs) -> None:
    url = make_url(get_settings().database_url)
    socket = url.query.get("host")
    if (
        url.database not in {"knowbase_semantic_dev", "knowbase_semantic_tests"}
        or url.host
        or not isinstance(socket, str)
        or not Path(socket).is_absolute()
        or set(url.query) != {"host"}
    ):
        raise ValueError("Use a dedicated semantic dev database on a Unix socket")
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            actual = (
                await session.execute(
                    text(
                        "SELECT current_database(), current_setting('listen_addresses')"
                    )
                )
            ).one()
            if tuple(actual) != (url.database, ""):
                raise RuntimeError("Expected an isolated cluster without TCP")
            store = SemanticCatalogRepository(session)
            search = SemanticIndexRepository(session)
            release, index = await reconcile(
                store, search, RELEASE, EDITION, slots, inputs
            )
            check_pins(release.digest, index.digest)
            await check_readers(search, index, release.concepts)
            revenue = Target(source="knowbase.account", revision="2", code="IS.REVENUE")
            digest = fingerprint(inputs.mappings)
            await search.check_reference(
                RELEASE,
                EDITION,
                "knowbase",
                "statements-1.合并利润表.营业收入",
                digest,
                revenue,
                purpose="source_mapping",
            )
            try:
                await search.check_reference(
                    RELEASE,
                    EDITION,
                    "knowbase",
                    "statements-1.合并利润表.营业收入",
                    digest,
                    revenue.model_copy(update={"code": "IS.BANK_OPERATING_INCOME"}),
                    purpose="source_mapping",
                )
            except CatalogConflict:
                pass
            else:
                raise RuntimeError("Same label accepted for a different account")
            target = Target(
                source="knowbase.account", revision="2", code="BS.TOTAL_ASSETS"
            )
            refs = await search.references_for(RELEASE, EDITION, target)
            if ("knowbase", "statements-1.合并资产负债表.资产总计") not in {
                (r.application, r.location) for r in refs
            }:
                raise ValueError("Missing field reference")
            for preset in slots.presets.values():
                result = await store.resolve(
                    RELEASE, "knowlab.slot", slots.version, preset.code
                )
                if result.concept.label != slots.terms[preset.code].label:
                    raise ValueError("Incorrect preset interpretation")
            for kind, expected in [
                (None, {"IS.REVENUE", "IS.BANK_OPERATING_INCOME"}),
                ("bank", {"IS.BANK_OPERATING_INCOME"}),
                ("general", {"IS.REVENUE"}),
            ]:
                page = await candidates(
                    search,
                    CatalogQuery(
                        release_id=RELEASE,
                        edition=EDITION,
                        label="营业收入",
                        application=("knowbase",),
                        purpose=("fact_standardization",),
                        stage=("contract",),
                        facets={"company_types": (kind,)} if kind else {},
                    ),
                )
                if (
                    not page.complete
                    or {m.concept.code for m in page.items} != expected
                ):
                    raise ValueError("Company scope or label reconciliation failed")
        print(release.model_dump_json())
        print(
            json.dumps(
                dict(
                    edition=index.edition,
                    uses=len(index.uses),
                    references=len(index.references),
                    digest=index.digest,
                )
            )
        )
    finally:
        await engine.dispose()


def check_bundle(slots: SlotSource, inputs: CatalogInputs, *, write: bool) -> None:
    if write:
        sources = foundation(slots)
        check_pins(
            manifest(RELEASE, sources).digest,
            build_index(RELEASE, EDITION, sources, inputs).digest,
        )
    payload = (
        json.dumps(
            slots.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, indent=2
        )
        + "\n"
    )
    if write:
        SLOTS.write_text(payload)
    elif SLOTS.read_text() != payload:
        raise CatalogConflict("Generated KnowLab slot bundle differs from its source")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--export-slots",
        action="store_true",
        help="Export the checked external presets for the KnowBase image",
    )
    args = cli.parse_args()
    source, observed = checked_sources()
    check_bundle(source, observed, write=args.export_slots)
    if not args.export_slots:
        asyncio.run(run(source, observed))
