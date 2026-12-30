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
    assert (ROOT / "app/interfaces/http/web/citations.py").is_file()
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
    ]
    contents = [path.read_text() for path in revisions]
    assert (
        sum(
            re.search(r"down_revision(?:\s*:[^=]+)?\s*=\s*None", content) is not None
            for content in contents
        )
        == 1
    )
    assert 'down_revision = "20260710_0001"' in contents[1]
    assert 'down_revision = "20260712_0002"' in contents[2]
    assert 'down_revision = "20260715_0003"' in contents[3]
    assert 'down_revision = "20260808_0004"' in contents[4]
    assert 'down_revision = "20260811_0005"' in contents[5]
    assert 'down_revision = "20260911_0006"' in contents[6]
    assert 'down_revision = "20260927_0007"' in contents[7]
    assert 'down_revision = "20261023_0008"' in contents[8]
    assert 'down_revision = "20261025_0009"' in contents[9]
    assert 'down_revision = "20261026_0010"' in contents[10]
    assert 'down_revision = "20261027_0011"' in contents[11]
    assert 'down_revision = "20261027_0012"' in contents[12]
    assert 'down_revision = "20261027_0013"' in contents[13]
    assert 'down_revision = "20261027_0014"' in contents[14]
    assert 'down_revision = "20261027_0015"' in contents[15]
    assert 'down_revision = "20261027_0016"' in contents[16]
    assert 'down_revision = "20261028_0017"' in contents[17]
    assert 'down_revision = "20261028_0018"' in contents[18]
    assert 'down_revision = "20261029_0019"' in contents[19]
    assert 'down_revision = "20261029_0020"' in contents[20]
    assert 'down_revision = "20261101_0021"' in contents[21]
    assert 'down_revision = "20261216_0033"' in contents[33]
    assert 'down_revision = "20261229_0034"' in contents[34]
    assert 'down_revision = "20261229_0035"' in contents[35]
    assert 'down_revision = "20261230_0036"' in contents[36]
    assert 'down_revision = "20261231_0037"' in contents[37]
    assert 'down_revision = "20261231_0038"' in contents[38]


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
