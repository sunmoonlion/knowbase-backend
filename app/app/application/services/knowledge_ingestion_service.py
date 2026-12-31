"""Decide whether to check the original ID or permit a new attempt."""

from typing import Any

from app.application.ports.knowledge_provider import (
    ProviderError,
    ProviderParseCancelledError,
    ProviderParseDeadline,
    ProviderParseError,
)

RETRYABLE = {
    "failed",
    "ragflow_parse_failed",
    "external_api_error",
    "ragflow_config_error",
}
TERMINAL_STATUSES = {
    "succeeded",
    *RETRYABLE,
}


def classify_ingestion_error(exc: BaseException) -> tuple[str, dict[str, Any]]:
    message = str(exc)
    message_lower = message.lower()
    if "no default embedding model" in message_lower:
        return "ragflow_config_error", {"error_type": "ragflow_config_error"}
    if isinstance(exc, ProviderParseDeadline):
        return "reconciliation_required", {"error_type": "parse_unobserved"}
    if isinstance(exc, ProviderParseCancelledError):
        # 取消与失败同属可重试的 ragflow_parse_failed，但 error_type 区分开：
        # 取消多为运维动作或 RAGFlow 侧重启，排查方向与解析失败不同。
        return "ragflow_parse_failed", {"error_type": "ragflow_parse_cancelled"}
    if isinstance(exc, ProviderParseError):
        return "ragflow_parse_failed", {"error_type": "ragflow_parse_failed"}
    if isinstance(exc, ProviderError):
        return "external_api_error", {
            "error_type": "external_api_error",
        }
    if isinstance(exc, OSError):
        return "external_api_error", {"error_type": "external_api_error"}
    return "failed", {"error_type": "unknown"}
