from fastapi import APIRouter, Depends

from app.interfaces.endpoints.access_review import router as access_router
from app.interfaces.endpoints.classification_sync import router as classification_router
from app.interfaces.endpoints.contribution_review import router as contribution_router
from app.interfaces.endpoints.disposal_cases import router as disposal_router
from app.interfaces.endpoints.governed_editions import router as record_router
from app.interfaces.endpoints.knowledge_routes import (
    router as knowledge_admin_router,
)
from app.interfaces.endpoints.library_favorites import router as favorites_router
from app.interfaces.endpoints.library_folders import router as folders_router
from app.interfaces.endpoints.library_web_routes import router as library_web_router
from app.interfaces.endpoints.organization import internal as organization_internal
from app.interfaces.endpoints.personal_methods import router as held_methods_router
from app.interfaces.endpoints.private_evidence import router as private_router
from app.interfaces.endpoints.reading_marks import router as marks_router
from app.interfaces.endpoints.reading_references import router as reference_router
from app.interfaces.endpoints.user_data_admin_routes import (
    materials_router as public_materials_admin_router,
)
from app.interfaces.endpoints.user_data_admin_routes import (
    router as user_data_admin_router,
)
from app.interfaces.endpoints.user_fact_routes import router as user_fact_router
from app.interfaces.endpoints.user_library_routes import router as user_library_router
from app.interfaces.endpoints.user_resolution_routes import (
    router as user_resolution_router,
)
from app.interfaces.endpoints.user_run_routes import router as user_run_router
from app.interfaces.http.admin.auth import router as admin_auth_router
from app.interfaces.http.admin.data_desk import router as desk_router
from app.interfaces.http.admin.diagnostics import router as admin_diagnostics_router
from app.interfaces.http.admin.selection import router as staff_router
from app.interfaces.http.internal.delivery_metrics import (
    router as delivery_metrics_router,
)
from app.interfaces.http.internal.followup import router as followup_router
from app.interfaces.http.internal.function_calls import (
    build_data_functions,
    build_function_router,
)
from app.interfaces.http.internal.owner_amendments import router as amendments_router
from app.interfaces.http.internal.owner_grants import router as grants_router
from app.interfaces.http.internal.visit_topics import router as visit_topics_router
from app.interfaces.http.middleware.auth import require_knowbase_admin
from app.interfaces.http.web.auth import router as web_auth_router
from app.interfaces.http.web.cross_app import router as web_cross_app_router
from app.interfaces.http.web.platform_preferences import router as preferences_router
from app.interfaces.http.web.subscription_orders import (
    router as subscription_orders_router,
)
from app.interfaces.http.web.visits import router as visits_router
from core.config import get_settings

router = APIRouter()
router.include_router(admin_auth_router)
router.include_router(staff_router)
router.include_router(desk_router)
router.include_router(web_auth_router)
router.include_router(admin_diagnostics_router)
router.include_router(delivery_metrics_router)
router.include_router(web_cross_app_router)
router.include_router(
    knowledge_admin_router,
    dependencies=[Depends(require_knowbase_admin)],
)
# 用户资料：数据第四版 user-data/v2（SDD 0043）
router.include_router(user_library_router)
router.include_router(classification_router)
router.include_router(user_run_router)
router.include_router(user_resolution_router)
router.include_router(user_fact_router)
# knowbase web端自家的资料库（SDD 0044）：本人会话，复用同一套服务
router.include_router(library_web_router)
router.include_router(organization_internal)
router.include_router(folders_router)
router.include_router(favorites_router)
router.include_router(marks_router)
router.include_router(reference_router)
router.include_router(held_methods_router)
# 管理端的按案核查、资料版本和词表维护
router.include_router(user_data_admin_router)
router.include_router(access_router)
router.include_router(contribution_router)
router.include_router(private_router)
router.include_router(disposal_router)
router.include_router(record_router)
router.include_router(public_materials_admin_router)
data_functions = build_data_functions(get_settings())
router.include_router(build_function_router(get_settings(), data_functions))
router.include_router(preferences_router)
router.include_router(visit_topics_router)
router.include_router(followup_router)
router.include_router(visits_router)
router.include_router(grants_router)
router.include_router(amendments_router)
router.include_router(subscription_orders_router)
