"""Public schema 1.0 actions, including the Nginx and vendor adapters."""

ENV_POLICY_VERSION = "env54-v1"
ENV_COUNTS = ("name_count", "value_count")

ACTIONS = frozenset({
    "application_starting", "application_ready", "application_stopped", "application_start_failed",
    "application_exited", "application_log", "application_error", "asgi_log", "asgi_error",
    "litellm_log", "litellm_error", "router_log", "router_error", "proxy_log", "proxy_error",
    "vendor_log", "http_access", "analyzer_access", "triton_access", "codex_lb_request",
    "dmz_api_access", "dmz_admin_access",
    "gateway_attachment_request_shape", "gateway_deployment_attempt", "gateway_guardrail_audit",
    "gateway_guardrail_request_shape", "gateway_request_completed", "dictionary_substitution_applied",
    "dictionary_substitution_config_invalid", "dictionary_substitution_failed_closed",
    "dictionary_substitution_failed_open", "env_assignment_masked", "final_payload_leak_check_blocked",
    "pii_analysis_cache", "pii_guardrail_analyzer_overloaded", "pii_guardrail_analyzer_unavailable",
    "pii_guardrail_blocked", "pii_guardrail_cleanup_failed", "pii_guardrail_client_disconnected",
    "pii_guardrail_failed_open", "pii_guardrail_failed_closed", "pii_guardrail_dependency_client_close_failed",
    "pii_guardrail_failure_cleanup", "pii_guardrail_failure_cleanup_failed", "pii_guardrail_masked",
    "pii_guardrail_messages_stream_incomplete", "pii_guardrail_no_mapping", "pii_guardrail_restored",
    "pii_guardrail_stream_close_failed", "pii_guardrail_stream_restored", "pii_guardrail_stream_incomplete",
    "pii_guardrail_unsupported_response", "pii_history_error", "pii_request_cleanup_failed",
    "pre_egress_policy_blocked", "presidio_analyzer_phase", "presidio_analyzer_request",
    "presidio_ner_boundary_fallback", "presidio_ner_inference", "presidio_ner_startup_begin",
    "presidio_ner_startup_failed", "presidio_ner_startup_ready", "presidio_ner_unavailable",
    "regulated_topic_policy_blocked", "synthetic_pii_allowlist_applied", "upstream_http_pool_close_failed",
    "upstream_http_pool_closed", "upstream_messages_tool_stream_failed", "upstream_responses_bridge_rejected",
    "upstream_stream_close_failed", "upstream_stream_result",
})
