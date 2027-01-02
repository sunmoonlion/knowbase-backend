from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_split_backend_shortcuts_are_absent() -> None:
    auth_service = (ROOT / "app/application/services/auth_service.py").read_text()
    api = (ROOT / "app/bootstrap/api.py").read_text()
    routes = (ROOT / "app/interfaces/http/routes.py").read_text()

    assert "AdminAuthService" not in auth_service
    assert "WebAuthService" not in auth_service
    assert "ADMIN_BACKEND_INTERNAL_URL" not in api
    assert "WEB_BACKEND_INTERNAL_URL" not in api
    assert 'allow_origins=["*"]' not in api
    assert "admin_auth_router" in routes and "web_auth_router" in routes


def test_interface_partition_and_dependency_direction_are_explicit() -> None:
    assert (ROOT / "app/interfaces/http/admin/auth.py").is_file()
    assert (ROOT / "app/interfaces/http/web/auth.py").is_file()
    assert (ROOT / "app/interfaces/endpoints/library_web_routes.py").is_file()
    assert not (ROOT / "app/interfaces/http/web/interactions.py").exists()
    assert (ROOT / "app/bootstrap/api.py").is_file()
    assert (ROOT / "app/bootstrap/worker.py").is_file()
    assert (ROOT / "app/bootstrap/scheduler.py").is_file()
    assert (ROOT / "app/bootstrap/migration.py").is_file()
    assert (ROOT / "app/infrastructure/repositories/outbox.py").is_file()
    assert (ROOT / "app/infrastructure/security/service_identity.py").is_file()

    application_sources = "\n".join(
        path.read_text() for path in (ROOT / "app/application").rglob("*.py")
    )
    assert "app.interfaces" not in application_sources


def test_one_linear_canonical_migration_chain() -> None:
    revisions = sorted(
        path
        for path in (ROOT / "alembic/versions").glob("*.py")
        if path.name != "__init__.py"
    )
    assert [path.name for path in revisions] == [
        "20260710_0001_knowledge_ingestion.py",
        "20260712_0002_auth_identity.py",
        "20260715_0003_retrieval_domain.py",
        "20260808_0004_outbox_primitives.py",
        "20260811_0005_uuid_defaults.py",
        "20260911_0006_durable_delivery.py",
        "20260927_0007_dataset_registry.py",
        "20261023_0008_user_data.py",
        "20261025_0009_auth_user_by_subject.py",
        "20261026_0010_user_data_v4.py",
        "20261027_0011_user_data_v4_runs.py",
        "20261027_0012_user_data_v4_resolution.py",
        "20261027_0013_user_data_v4_sessions.py",
        "20261027_0014_user_data_v4_public.py",
        "20261027_0015_user_data_v4_facts.py",
        "20261027_0016_description_dimensions.py",
        "20261028_0017_requests_by_task.py",
        "20261028_0018_drop_legacy_data.py",
        "20261029_0019_readings_in_postgres.py",
        "20261029_0020_recognized_log.py",
        "20261101_0021_ragflow_and_released_refs.py",
        "20261119_0022_method_read_consent.py",
        "20261128_0023_read_version.py",
        "20261128_0024_unverified_knowledge_rows.py",
        "20261128_0025_binding_freeze_receipts.py",
        "20261128_0026_version_disclosures.py",
        "20261128_0027_retrieved_citations.py",
        "20261215_0028_identity_binding.py",
        "20261215_0029_data_desk.py",
        "20261216_0030_method_access.py",
        "20261216_0031_platform_decisions.py",
        "20261216_0032_version_display.py",
        "20261216_0033_material_fields.py",
        "20261229_0034_semantic_catalog.py",
        "20261229_0035_semantic_usage.py",
        "20261230_0036_personal_methods.py",
        "20261231_0037_library_folders.py",
        "20261231_0038_read_scope.py",
        "20261231_0039_reading_marks.py",
        "20261231_0040_personal_filings.py",
        "20261231_0041_library_favorite.py",
        "20261231_0042_reading_offer.py",
        "20261231_0043_display_preference.py",
        "20261231_0044_display_outcomes.py",
        "20261231_0045_classification.py",
        "20261231_0046_dimension_terms.py",
        "20261231_0047_library_upload.py",
        "20261231_0048_knowledge_origin.py",
        "20261231_0049_source_review.py",
        "20261231_0050_reading_attempt.py",
        "20261231_0051_arrival_readings.py",
        "20261231_0052_reading_quality.py",
        "20261231_0053_intake_retry.py",
        "20261231_0054_source_rows.py",
        "20261231_0055_standard_work.py",
        "20261231_0056_approved_reading.py",
        "20261231_0057_standard_review.py",
        "20261231_0058_standard_publication.py",
        "20261231_0059_reading_correction.py",
        "20261231_0060_quality_acceptance.py",
        "20261231_0061_reading_return.py",
        "20261231_0062_reading_index.py",
        "20270101_0063_organization.py",
        "20270101_0064_organization_match.py",
        "20270101_0065_organization_bill.py",
        "20270101_0067_description_review.py",
        "20270101_0068_semantic_import.py",
        "20270101_0069_meaning_work.py",
        "20270101_0070_statement_meaning.py",
        "20270101_0071_publication_notice.py",
        "20270101_0072_publication_rules.py",
        "20270101_0073_fact_members.py",
        "20270101_0074_method_classification.py",
        "20270101_0075_access_review.py",
        "20270101_0076_private_evidence.py",
        "20270102_0077_disposal.py",
        "20270102_0078_restrictions.py",
        "20270102_0079_clearance.py",
        "20270102_0080_staging.py",
        "20270102_0081_individual_revocation.py",
        "20270102_0082_recusal.py",
        "20270102_0083_sharing.py",
        "20270102_0084_share_inbox.py",
        "20270102_0085_run_items.py",
        "20270102_0086_contributions.py",
        "20270102_0087_contribution_notice.py",
        "20270102_0088_organization_clearance.py",
        "20270102_0089_verification.py",
        "20270102_0090_round_delivery.py",
        "20270102_0091_reviewed_grants.py",
        "20270102_0092_object_rules.py",
        "20270102_0093_object_identities.py",
        "20270102_0094_object_assertions.py",
        "20270102_0095_object_feedback.py",
        "20270102_0096_personal_objects.py",
        "20270102_0097_organized_objects.py",
        "20270102_0098_personal_relations.py",
        "20270102_0099_identity_corrections.py",
    ]
    previous = None
    for path in revisions:
        content = path.read_text()
        for field, value in (("revision", path.name[:13]), ("down_revision", previous)):
            expected = f'"{value}"' if value else "None"
            assert re.findall(rf"^{field}(?::[^=]+)? = (.+)$", content, re.M) == [
                expected
            ], path
        previous = path.name[:13]


def test_uuid_mixin_has_client_and_database_defaults() -> None:
    from app.infrastructure.models.knowledge import KnowledgeIngestionJob

    identifier = KnowledgeIngestionJob.__table__.c.id
    assert identifier.default is not None
    assert identifier.server_default is not None


def test_runtime_image_context_excludes_credentials_and_tests() -> None:
    dockerignore = (ROOT.parent / ".dockerignore").read_text().splitlines()
    assert "app/.env" in dockerignore
    assert "app/.env.*" in dockerignore
    assert "app/tests" in dockerignore


def test_package_version_matches_the_formal_release() -> None:
    """源码版本必须等于正式发布版本 2.0.0。

    2026-08-13 的 Architecture v2 正式发布采用 exact-digest-alias 晋升：
    不重建镜像，给已通过 R7 门禁的 digest 打 `2.0.0` 别名
    历史 R7 发布清单：k8s:sunmoonai/docs/legacy-backlog/verification-index.md。
    本测试钉住源码侧的版本字符串，使 `/api/version` 与该别名一致。

    本测试的前身 `test_candidate_does_not_claim_the_formal_release` 禁止源码写
    `2.0.0`，那是 2026-08-01 重构期的护栏；发布已于 8-13 完成，护栏反向。
    """
    project = (ROOT / "pyproject.toml").read_text()
    assert 'version = "2.0.0"' in project
    assert "dev0" not in project

    # uv.lock 与 pyproject 必须同步，否则 Dockerfile 的 `uv sync --frozen` 会失败
    match = re.search(r'^name = "(.+?)"', project, re.M)
    assert match is not None
    name = match.group(1)
    lock = (ROOT / "uv.lock").read_text()
    assert re.search(rf'name = "{re.escape(name)}"\nversion = "2\.0\.0"\n', lock)

    # 版本只能来自包元数据，不得在代码里硬写
    api = (ROOT / "app/bootstrap/api.py").read_text()
    assert 'version="2.0.0"' not in api
    assert f'version("{name}")' in api
