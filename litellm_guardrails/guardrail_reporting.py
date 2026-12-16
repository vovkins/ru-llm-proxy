"""Per-execution decisions and their content-free LiteLLM spend-log projection."""
from contextvars import ContextVar
import logging
import time
from typing import Literal, TypedDict


class Decision(TypedDict, total=False):
    policy_result: str
    status: str
    rules: list[str]
    rule_counts: dict[str, int]
    dictionary_substitution_count: int
    entity_counts: dict[str, int]  # committed masks, never blocked occurrences
    detected_entity_count: dict[str, int]
    analysis: Literal["not_started", "partial", "complete"]
    error_code: str | None
    failure_operation: str | None
    error_type: str | None


current: ContextVar[Decision | None] = ContextVar("ru_guardrail_decision", default=None)
SUCCESS = {
    "clean", "skipped", "history_inherited", "no_mapping", "no_placeholders",
    "restored", "unsupported_response",
}
MASKING = {
    "masked", "dictionary_substituted", "masked_and_dictionary_substituted",
}
INTERVENTION = {
    "pii_blocked", "regulated_topic_policy_blocked", "pre_egress_policy_blocked",
    "final_payload_leak_check_blocked", "attachment_invalid", "attachment_too_large",
    "attachment_reference_unsupported", "attachment_format_unsupported",
}
FLAGGED = "guardrail_flagged"
FAILED = "guardrail_failed_to_respond"
INTERVENED = "guardrail_intervened"
PUBLIC_STATUSES = {"success", FLAGGED, FAILED, INTERVENED}
STATE_ERRORS = {
    "pii_history_ambiguous", "pii_history_processing_failed", "pii_history_storage_unavailable",
    "pii_history_too_large", "pii_history_unavailable",
}
PUBLIC_RESULTS = SUCCESS | MASKING | INTERVENTION | STATE_ERRORS | {
    "analyzer_overloaded", "analyzer_unavailable", "attachment_dlp_unavailable", "cancelled",
    "client_disconnected", "fail_closed", "fail_open", "guardrail_error", "incomplete",
    "post_call_failure", "preprocessing_timeout", "upstream_failure",
}
PUBLIC_ERROR_CODES = INTERVENTION | STATE_ERRORS | {
    "analyzer_overloaded", "attachment_dlp_unavailable", "dictionary_substitution_ambiguous",
    "guardrail_dependency_unavailable", "guardrail_fail_closed", "guardrail_fail_open",
    "pii_preprocessing_timeout", "required_ner_unavailable",
}
PUBLIC_OPERATIONS = {
    "analyzer", "attachment_dlp", "dictionary_substitution", "mapping_delete", "mapping_load",
    "mapping_save", "masking", "preprocessing", "response_restoration", "responses_state",
    "stream_close", "stream_consumption", "stream_mapping_load", "stream_restoration",
    "upstream_protocol", "upstream_read",
}
# The keys are wire labels; the values are the proxy's public vocabulary.
UPSTREAM_ERROR_TYPES = {
    "overloaded_error": "overloaded_error",
    "rate_limit_error": "rate_limit_error",
    "rate_limit_exceeded": "rate_limit_error",
    "api_error": "upstream_error",
    "server_error": "upstream_error",
}
PUBLIC_ERROR_TYPES = set(UPSTREAM_ERROR_TYPES.values()) | {
    "upstream_error", "internal_error", "AnalyzerOverloadedError", "AnalyzerUnavailableError",
    "ConnectError", "ConnectionError", "DictionaryPolicyAmbiguousRequestError", "DictionaryOutputCollisionError",
    "HTTPStatusError", "IncompleteUpstreamStream", "ReadError", "RestorationKeyCollision",
    "ReadTimeout", "RuntimeError", "TimeoutError", "ValueError",
}
# Public Analyzer types; custom recognizers still contribute to the PII total.
ENTITY_TYPES = frozenset("""
    PHONE_NUMBER EMAIL_ADDRESS RU_INN RU_KPP RU_OGRN RU_OGRNIP RU_BIK RU_SETTLEMENT_ACCOUNT
    RU_CORRESPONDENT_ACCOUNT RU_SNILS RU_PASSPORT CREDIT_CARD RU_ADDRESS INTERNAL_IP
    INTERNAL_DOMAIN HOSTNAME DB_URL JWT BEARER_TOKEN PRIVATE_KEY BASE64_DATA API_KEY
    SECRET_KEY AUTH_TOKEN LOGIN PASSWORD PERSON LOCATION ORGANIZATION CONTRACT_NUMBER
""".split())
# Only rules compiled into the proxy can be shown to an operator. IDs supplied
# by dictionary / regulated-topic configuration can themselves be secret data.
PUBLIC_RULES = frozenset({
    "env_secret_assignment", "kubeconfig_payload", "nginx_config_payload",
    "service_manifest_payload", "log_or_stacktrace_payload",
    "configured_canary", "bearer_token", "jwt_token",
    "private_key_marker", "provider_key",
    "aml_cft_internal_controls", "sanctions_watchlist_matching",
    "transaction_monitoring_thresholds", "suspicious_activity_playbook",
    "compliance_bypass_procedure",
})


def upstream_error_type(value):
    return UPSTREAM_ERROR_TYPES.get(value, "upstream_error") if isinstance(value, str) else "upstream_error"


def _public_label(value, allowed, default=None):
    return value if isinstance(value, str) and value in allowed else default


def _safe_entity_counts(values):
    safe = {}
    for entity, count in (values or {}).items():
        if type(count) is int and count > 0:
            key = entity if entity in ENTITY_TYPES else "PII"
            safe[key] = safe.get(key, 0) + count
    return safe


def note_analysis(state):
    decision = current.get()
    if decision is not None:
        decision["analysis"] = state


def note_detections(counts):
    decision = current.get()
    if decision is not None:
        detected = decision.setdefault("detected_entity_count", {})
        for entity, count in _safe_entity_counts(counts).items():
            detected[entity] = detected.get(entity, 0) + count


def set_decision(policy_result, *, decision=None, status=None, rules=None, rule_counts=None,
                 entity_counts=None, error_code=None, failure_operation=None, error_type=None,
                 dictionary_substitution_count=None):
    if decision is None:
        decision = current.get()
    if decision is None:
        return
    if status is None:
        status = ("success" if policy_result in SUCCESS else
                  FLAGGED if policy_result in MASKING else
                   INTERVENED if policy_result in INTERVENTION else FAILED)
    decision.update(
        policy_result=policy_result, status=status,
        rules=sorted({r for r in rules or () if r in PUBLIC_RULES})
        if policy_result != "regulated_topic_policy_blocked" else [],
        rule_counts={k: v for k, v in (rule_counts or {}).items()
                     if k in PUBLIC_RULES and type(v) is int and v > 0}
        if policy_result != "regulated_topic_policy_blocked" else {},
        entity_counts=_safe_entity_counts(entity_counts),
        error_code=error_code, failure_operation=failure_operation, error_type=error_type,
    )
    if type(dictionary_substitution_count) is int and dictionary_substitution_count > 0:
        decision["dictionary_substitution_count"] = dictionary_substitution_count


def stream_failure(decision, result, operation, error=None, *, error_type=None):
    """Cleanup and exception translation must preserve the first diagnosed failure."""
    from litellm_guardrails.request_id import mark_failure
    mark_failure(result if result in PUBLIC_RESULTS else "stream_error")
    if decision is not None and decision.get("status") not in {FAILED, INTERVENED}:
        set_decision(result, decision=decision, status=FAILED, failure_operation=operation,
                     error_type=error_type if error is None else type(error).__name__)


_INFORMATION_KEY = "standard_logging_guardrail_information"


def _dict_cards(value):
    """Return only structurally valid entries from a guardrail-card sequence."""
    if not isinstance(value, (list, tuple)):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def _metadata_cards(bucket):
    """Normalize a metadata bucket without letting malformed input suppress a card."""
    value = bucket.get(_INFORMATION_KEY)
    if isinstance(value, list):
        cards = _dict_cards(value)
        if len(cards) != len(value):
            value[:] = cards
        return value
    cards = _dict_cards(value)
    bucket[_INFORMATION_KEY] = cards
    return cards


def _request_cards(data):
    bucket = data.get("litellm_metadata") if "litellm_metadata" in data else data.get("metadata")
    return _dict_cards(bucket.get(_INFORMATION_KEY)) if isinstance(bucket, dict) else []


_CREATED_CARDS = "_ru_guardrail_created_cards"


def _created_cards(logging_obj):
    attributes = getattr(logging_obj, "__dict__", None)
    if not isinstance(attributes, dict):
        return None
    created = attributes.get(_CREATED_CARDS)
    if not isinstance(created, list):
        # Keep references, not integer IDs: deepcopy of the request (ENV
        # masking) must preserve the association with its server-created cards.
        created = []
        attributes[_CREATED_CARDS] = created
    return created


def clear_inbound_information(data, guardrail=None):
    """Clear RU cards selectively; LiteLLM already stripped caller input at ingress."""
    created = _created_cards(data.get("litellm_logging_obj"))
    trusted_ids = {id(card) for card in created or ()}
    for field in ("metadata", "litellm_metadata"):
        bucket = data.get(field)
        if not isinstance(bucket, dict) or _INFORMATION_KEY not in bucket:
            continue
        cards = _metadata_cards(bucket)
        cards[:] = [
            card for card in cards
            if id(card) in trusted_ids
            or (card.get("guardrail_name"), card.get("guardrail_mode")) != (guardrail, "pre_call")
        ]
        if not cards:
            bucket.pop(_INFORMATION_KEY, None)


def write_information(guardrail, data, mode, decision: Decision, started_wall, started_perf):
    if not guardrail.guardrail_name:
        return
    try:
        from litellm.litellm_core_utils.core_helpers import get_or_create_metadata_bucket

        _, bucket = get_or_create_metadata_bucket(data)
        cards = _metadata_cards(bucket)
        logging_obj = data.get("litellm_logging_obj")
        created = _created_cards(logging_obj)

        def matches(entry):
            return (entry.get("guardrail_name") == guardrail.guardrail_name
                    and entry.get("guardrail_mode") == mode)

        existing = [entry for entry in cards if matches(entry)]
        should_write = True
        if existing:
            if created is None:
                return
            created_ids = {id(card) for card in created}
            trusted = [entry for entry in existing if id(entry) in created_ids]
            if trusted:
                # Keep the one server-created result, but discard any duplicate
                # entries that arrived from an untrusted metadata snapshot.
                keep = id(trusted[0])
                cards[:] = [entry for entry in cards if not matches(entry) or id(entry) == keep]
                should_write = False
            else:
                cards[:] = [entry for entry in cards if not matches(entry)]

        if should_write:
            result = _public_label(decision.get("policy_result"), PUBLIC_RESULTS, "guardrail_error")
            rules = sorted(PUBLIC_RULES.intersection(decision.get("rules", ())))
            details = {
                "rules": rules,
                "rule_counts": {k: v for k, v in decision.get("rule_counts", {}).items()
                                if k in PUBLIC_RULES and type(v) is int and v > 0},
            }
            count = decision.get("dictionary_substitution_count")
            if type(count) is int and count > 0:
                details["dictionary_substitution_count"] = count
            details["error_code"] = _public_label(decision.get("error_code"), PUBLIC_ERROR_CODES)
            details["failure_operation"] = _public_label(decision.get("failure_operation"), PUBLIC_OPERATIONS)
            if error_type := decision.get("error_type"):
                fallback = "upstream_error" if result == "upstream_failure" else "internal_error"
                details["error_type"] = _public_label(error_type, PUBLIC_ERROR_TYPES, fallback)
            details = {key: value for key, value in details.items() if value}
            masked = _safe_entity_counts(decision.get("entity_counts"))
            detected = _safe_entity_counts(decision.get("detected_entity_count"))
            guardrail.add_standard_logging_guardrail_information_to_request_data(
                guardrail_json_response={"policy_result": result, **details},
                request_data=data, guardrail_provider="ru-llm-proxy", event_type=mode,
                guardrail_status=_public_label(decision.get("status"), PUBLIC_STATUSES, FAILED),
                start_time=started_wall, end_time=time.time(),
                duration=max(0., time.perf_counter() - started_perf),
                masked_entity_count=masked,
                tracing_detail={
                    "guardrail_action": result,
                    "violation_categories": sorted(set(rules) | masked.keys() | detected.keys()),
                    # LiteLLM copies tracing_detail into the spend entry before independently
                    # redacting guardrail_response. Never copy the request/exception here.
                    "ru_guardrail_report": {
                        "version": 1,
                        "analysis": _public_label(decision.get("analysis"), ("not_started", "partial", "complete"),
                                                  "not_started"),
                        "detected_entity_count": detected, **details,
                    },
                },
            )
            cards = _metadata_cards(bucket)
            if created is not None:
                created.extend(entry for entry in cards if matches(entry))
        # A pre-call exception bypasses LiteLLM's normal model-call setup. On
        # Responses SSE its logging object may likewise retain an earlier
        # metadata snapshot. Keep the native logging object's metadata in sync
        # before its ordinary success/failure callback snapshots the spend row.
        if logging_obj is not None:
            params = getattr(logging_obj, "litellm_params", None)
            if isinstance(params, dict):
                trusted_ids = {id(card) for card in created or ()}
                for field in ("metadata", "litellm_metadata"):
                    internal = params.setdefault(field, {})
                    if not isinstance(internal, dict):
                        continue
                    existing = _metadata_cards(internal)
                    if existing is cards:
                        continue
                    authoritative = {
                        (entry.get("guardrail_name"), entry.get("guardrail_mode")): entry
                        for entry in cards
                    }
                    merged = []
                    seen = set()
                    for entry in existing:
                        identity = (entry.get("guardrail_name"), entry.get("guardrail_mode"))
                        replacement = authoritative.get(identity)
                        if replacement is None:
                            # A snapshot can retain caller input even after the
                            # request bucket was cleaned. Keep unmatched entries
                            # only when this logging object created them.
                            if id(entry) not in trusted_ids:
                                continue
                            replacement = entry
                        if identity in seen:
                            continue
                        seen.add(identity)
                        # The request bucket is authoritative. LiteLLM 1.111.0
                        # may already have appended the server card to an early
                        # snapshot that also retained a caller-supplied lookalike;
                        # keep one server decision, never both entries.
                        merged.append(replacement)
                    for entry in cards:
                        identity = (entry.get("guardrail_name"), entry.get("guardrail_mode"))
                        if identity not in seen:
                            seen.add(identity)
                            merged.append(entry)
                    existing[:] = merged
                details_obj = getattr(logging_obj, "model_call_details", None)
                if isinstance(details_obj, dict):
                    details_obj["litellm_params"] = params
                    # Responses streaming can assemble this standard payload at
                    # the provider's terminal event, before our iterator's
                    # finally block records the restoration result.
                    payload = details_obj.get("standard_logging_object")
                    if isinstance(payload, dict):
                        payload["guardrail_information"] = list(cards)
    except Exception as error:
        logging.getLogger(__name__).warning("pii_guardrail_information_failed: %s", type(error).__name__)
