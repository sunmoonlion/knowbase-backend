"""资料库接口的跨应用契约 `user-data/v2`（SDD 0043，数据第四版）。

真源是 `app/interfaces/schemas/` 下 `user_library.py`、`user_runs.py`、
`user_resolution.py`、`user_facts.py` 的 pydantic 模型；
契约文件由它生成，逐字一致。
改了模型就跑：`UPDATE_CONTRACTS=1 uv run pytest tests/test_user_library_contract.py`，
核对字段差异，集中重构期间同步替换调用和消费锁，只保留在用请求。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from pydantic import BaseModel

from app.domain.classification import Definition
from app.domain.classification_sync import Progress, Report, Snapshot
from app.domain.library_favorites import FavoriteDecision, FavoriteReceipt, PublicCards
from app.domain.method_reads import (
    MethodParentRequest,
    MethodReadLookup,
    MethodReadReceipt,
)
from app.domain.personal_filing import Delivery, Filing
from app.domain.processing_order import (
    CollectedOriginalRead,
    HandoffItem,
    HandoffResult,
    ProcessingOrder,
    ProcessingProgress,
    PublicOriginalRead,
    ReferencesRead,
    SourceReturn,
)
from app.domain.reading_reference import ReadingReference
from app.domain.run_consent import ReadWithdrawal, RunUse
from app.interfaces.schemas import user_facts as facts
from app.interfaces.schemas import user_library as models
from app.interfaces.schemas import user_resolution as resolution
from app.interfaces.schemas import user_runs as runs

CONTRACT_DIR = Path(__file__).resolve().parents[3] / "contracts/user-data/v2"
SCHEMA = CONTRACT_DIR / "user-data.schema.json"
MANIFEST = CONTRACT_DIR / "contract-manifest.json"
MODELS: tuple[type[BaseModel], ...] = (
    Definition,
    Snapshot,
    Report,
    Progress,
    models.DescriptionRead,
    models.VersionRead,
    models.MaterialFormatRead,
    models.ColumnCheckIn,
    models.ColumnCheckRead,
    models.MaterialRead,
    models.HoldingRead,
    models.ShelfEntryRead,
    models.LicenseIn,
    models.HistoryEntryRead,
    models.VocabularyRead,
    models.UseRead,
    models.ExpertIn,
    models.ExpertRead,
    models.PurchaseCheck,
    models.PurchaseChecksIn,
    models.PurchaseLocation,
    models.PurchaseLocationsRead,
    models.PurchaseIn,
    models.PurchaseIdentity,
    models.PurchaseRead,
    models.PlatformItemIn,
    models.PlatformConsentIn,
    models.SubscriptionScopeIn,
    models.SubscriptionRead,
    models.FreezeIn,
    PublicOriginalRead,
    FavoriteDecision,
    FavoriteReceipt,
    ReadingReference,
    PublicCards,
    CollectedOriginalRead,
    models.ReferenceIn,
    models.ReferencesIn,
    ReferencesRead,
    models.MarketOfferItemIn,
    models.MarketOffersIn,
    models.MarketOfferStateRead,
    models.MarketOffersRead,
    models.FrozenBindingRead,
    models.FrozenLicenseIn,
    models.FrozenVoidRead,
    models.BindingCheckItemIn,
    models.BindingChecksIn,
    models.BindingStateRead,
    models.BindingChecksRead,
    MethodReadLookup,
    MethodReadReceipt,
    ReadWithdrawal,
    RunUse,
    MethodParentRequest,
    runs.GrantItemIn,
    runs.RunGrantIn,
    runs.ServiceRunGrantIn,
    runs.ConfirmedRunGrantIn,
    runs.PinRead,
    runs.GrantItemRead,
    runs.RunGrantRead,
    runs.RunGrantView,
    runs.SessionRead,
    runs.PlatformEndIn,
    runs.PlatformProcessRead,
    runs.ConvertIn,
    Delivery,
    Filing,
    runs.RenditionRead,
    runs.ReadingEdition,
    runs.GrantedFormatRead,
    runs.OutputWritten,
    ProcessingOrder,
    ProcessingProgress,
    HandoffItem,
    HandoffResult,
    SourceReturn,
    resolution.PeriodRuleIn,
    resolution.DataRequest,  # 要哪份资料
    resolution.FactRequest,  # 要哪些数（SDD 0051）
    resolution.TaskParamsIn,
    resolution.ResolveIn,
    resolution.AddNeedsIn,
    resolution.ReviseNeedsIn,
    resolution.PreferenceIn,
    resolution.DescriptionKeyModel,
    resolution.CandidateRead,
    resolution.ResultItemRead,
    resolution.ResolutionRead,
    resolution.LookupRead,
    resolution.ConfirmItemIn,
    resolution.ConfirmIn,
    resolution.BranchRead,
    resolution.ConfirmationRead,
    resolution.ConfirmationCheckRead,
    resolution.PreferenceRead,
    facts.RawFactIn,
    facts.SourceRowsIn,
    facts.FactQueryIn,
    facts.RunFactsIn,
    facts.MetricQueryIn,
    facts.RunMetricIn,
    facts.FactRowRead,
    facts.MetricRowRead,
    facts.ChartItemRead,
    facts.MetricDefinitionRead,
    facts.ChartRead,
)


def generated() -> str:
    defs: dict[str, object] = {}
    for model in MODELS:
        schema = model.model_json_schema(ref_template="#/$defs/{model}")
        defs.update(schema.pop("$defs", {}))
        defs[model.__name__] = schema
    document = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://contracts.sunmoonai.com/knowbase/user-data/v2/user-data.schema.json",
        "title": "knowbase user-data v2",
        "$defs": dict(sorted(defs.items())),
    }
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def manifest_for(schema_text: str) -> str:
    document = {
        "contract": "sunmoonai.knowbase.user-data",
        "major": 2,
        "provider": "knowbase-app",
        "service_consumers": [
            "knowbench-app",
            "knowlab-app",
            "knowmart-app",
            "knowfeed-app",
        ],
        "files": {
            "user-data.schema.json": hashlib.sha256(schema_text.encode()).hexdigest()
        },
        "compatibility": {
            "requests": "exact-fields-v2",
            "responses": "consumers-must-tolerate-additive-optional-fields",
            "breaking_change": "coordinated-replacement-and-relock",
        },
    }
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def test_contract_files_are_generated_from_the_models():
    schema_text = generated()
    if os.environ.get("UPDATE_CONTRACTS") == "1":
        CONTRACT_DIR.mkdir(parents=True, exist_ok=True)
        SCHEMA.write_text(schema_text)
        MANIFEST.write_text(manifest_for(schema_text))
    assert SCHEMA.read_text() == schema_text
    assert MANIFEST.read_text() == manifest_for(schema_text)


def test_public_contract_contains_every_resolution_request_body():
    from fastapi import FastAPI

    from app.interfaces.endpoints.user_resolution_routes import router

    api = FastAPI()
    api.include_router(router)
    schemas = json.loads(SCHEMA.read_text())["$defs"]
    for path, operations in api.openapi()["paths"].items():
        for operation in operations.values():
            body = operation.get("requestBody")
            if body is not None:
                ref = body["content"]["application/json"]["schema"]["$ref"]
                assert ref.rsplit("/", 1)[-1] in schemas, path
