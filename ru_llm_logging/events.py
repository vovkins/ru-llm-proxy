"""Only project events can supply fields. Never render third-party messages."""

import json
import logging
import math
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypeGuard

from .contract import ACTIONS, ENV_COUNTS, ENV_POLICY_VERSION
from .startup import STEPS, CAUSES

request_id: ContextVar[str | None] = ContextVar("ru_llm_request_id", default=None)
AUDIT = "gateway_guardrail_audit"
_REQUEST_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def valid_request_id(value: object) -> TypeGuard[str]:
    """Accept only the canonical UUIDv4 representation used by the gateway."""
    return isinstance(value, str) and _REQUEST_ID.fullmatch(value) is not None


LEVELS = {
    name: getattr(logging, name)
    for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
}


@dataclass(frozen=True)
class Settings:
    format: str = "json"
    level: int = logging.INFO
    limit: int = 8192
    audit: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            limit = int(os.getenv("LOG_MAX_EVENT_BYTES", "8192"))
        except ValueError:
            limit = 8192
        return cls(
            "text" if os.getenv("LOG_FORMAT", "").lower() == "text" else "json",
            LEVELS.get(os.getenv("LOG_LEVEL", "").upper(), logging.INFO),
            limit if 512 <= limit <= 1048576 else 8192,
            os.getenv("AUDIT_LOG_ENABLED", "").lower() not in ("0", "false", "no"),
        )


@dataclass(frozen=True)
class Event:
    """Fields are private until the output formatter selects public values."""

    action: str
    fields: dict[str, Any]

    def __str__(self) -> str:
        details = _safe_fields(self.fields, self.action)
        if _label(self.fields.get("error_type")):
            details["error_type"] = self.fields["error_type"]
        return f"{self.action} {json.dumps(details)}"


def emit(logger: logging.Logger, level: int, action: str, **fields: Any) -> None:
    """Keep logging failures off the inference path, including custom handlers."""
    try:
        logger.log(level, Event(action, fields))
    except Exception:  # noqa: BLE001
        # Reporting a handler failure through logging would recurse.
        return


# Numeric fields have fixed names. No client-defined dictionary becomes a mapping.
_NUMBERS = frozenset("""
    redaction_count finding_count synthetic_allowlist_hit_count dictionary_substitution_count
    hit_count mapping_size mapping_ttl_seconds masked_count restored_fields substitution_count
    retry_after_seconds attachment_bytes attachment_count shape_collection_latency_ms
    message_count input_item_count tool_definition_count text_target_count analyzer_candidate_count
    text_character_count largest_text_target_character_count opaque_encrypted_item_count
    input_character_count text_chunk_count entity_count queue_wait_ms windows_processed
    input_tokens inference_batch_size cluster_count score_threshold o_logit_bias attempt deployment_attempts
    stream previous_response_id_present prompt_cache_key_present warmed_up
    dictionary_substitutions_enabled text_field_index
""".split())
_LABELS = frozenset("""
    status guardrail_mode policy_mode policy_result failure_mode failure_operation
    pre_egress_policy_mode final_payload_leak_check_mode regulated_topic_policy_mode
    dictionary_substitutions_failure_mode block_reason operation phase outcome result
    failure_reason failure_phase failure_class ner_failure_phase ner_failure_class
    request_format api reason ner ner_state state precision device_profile
""".split())
_ENTITY_TYPES = frozenset("""
    PHONE_NUMBER EMAIL_ADDRESS RU_INN RU_KPP RU_OGRN RU_OGRNIP RU_BIK RU_SETTLEMENT_ACCOUNT
    RU_CORRESPONDENT_ACCOUNT RU_SNILS RU_PASSPORT CREDIT_CARD RU_ADDRESS INTERNAL_IP
    INTERNAL_DOMAIN HOSTNAME DB_URL JWT BEARER_TOKEN PRIVATE_KEY BASE64_DATA API_KEY
    SECRET_KEY AUTH_TOKEN LOGIN PASSWORD PERSON LOCATION ORGANIZATION CONTRACT_NUMBER
""".split())
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_RULES = frozenset("""
    env_secret_assignment kubeconfig_payload nginx_config_payload service_manifest_payload
    log_or_stacktrace_payload configured_canary bearer_token jwt_token private_key_marker
    provider_key aml_cft_internal_controls sanctions_watchlist_matching
    transaction_monitoring_thresholds suspicious_activity_playbook compliance_bypass_procedure
""".split())


def _label(value: Any) -> bool:
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def _safe_fields(fields: dict[str, Any], action: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if action == "env_assignment_masked":
        for key in ENV_COUNTS:
            count = fields.get(key)
            if type(count) is int and 0 <= count < 2**63:
                result[key] = count
        if fields.get("policy_version") == ENV_POLICY_VERSION:
            result["policy_version"] = ENV_POLICY_VERSION
        return result
    for key, value in fields.items():
        if key in ("startup_step", "startup_cause"):
            allowed = STEPS if key == "startup_step" else CAUSES
            result[key] = value if isinstance(value, str) and value in allowed else "unknown"
        elif (
            key in _NUMBERS
            and type(value) in (bool, int, float)
            and math.isfinite(value)
        ):
            result[key] = value
        elif key in _LABELS and _label(value):
            name = {"guardrail_mode": "mode", "block_reason": "reason"}.get(key, key)
            result[name] = value
        elif key == "call_type" and value in (
            "completion", "acompletion", "responses", "aresponses", "anthropic_messages", "messages"
        ):
            result[key] = value
        elif key in ("rules", "entity_types") and isinstance(value, (tuple, list)):
            allowed = _RULES if key == "rules" else _ENTITY_TYPES
            result[key] = sorted({item for item in value if isinstance(item, str) and item in allowed})
        elif key == "rule_counts" and isinstance(value, dict):
            result[key] = {k: v for k, v in value.items() if k in _RULES and type(v) is int}
        elif key == "capacity" and isinstance(value, dict):
            result[key] = {
                name: item for name, item in value.items()
                if name in {"active", "waiting", "concurrency_limit", "queue_limit",
                            "queue_timeout_seconds", "retry_after_seconds", "service_time_ewma_seconds"}
                and type(item) in (float, int) and math.isfinite(item)
            }
        elif key in (
            "entity_counts",
            "synthetic_allowlist_entity_counts",
        ) and isinstance(value, dict):
            counts: dict[str, int] = {}
            for entity, count in value.items():
                if type(count) is int and 0 <= count < 2**63:
                    name = entity if entity in _ENTITY_TYPES else "PII"
                    counts[name] = counts.get(name, 0) + count
            result[key] = counts
    return result


class StructuredFormatter(logging.Formatter):
    """One bounded line, without LogRecord extras, traceback text or printf args."""

    def __init__(self, service: str, settings: Settings | None = None):
        super().__init__()
        self.service = service
        self.settings = settings or Settings.from_env()

    def enabled(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, Event) and record.msg.action == AUDIT:
            return self.settings.audit
        return record.levelno >= self.settings.level

    def format(self, record: logging.LogRecord) -> str:
        event = (
            record.msg
            if isinstance(record.msg, Event)
            else Event("application_log", {})
        )
        action = event.action if event.action in ACTIONS else "application_log"
        timestamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(
            timespec="milliseconds"
        )
        base: dict[str, Any] = {
            "@timestamp": timestamp.replace("+00:00", "Z"),
            "schema_version": "1.0",
            "service": {"name": self.service},
            "log": {
                "level": record.levelname if record.levelname in LEVELS else "INFO"
            },
            "event": {"action": action},
            "message": action.replace("_", " "),
        }
        fields = event.fields
        uid = request_id.get() or fields.get("request_id")
        if valid_request_id(uid):
            base["request_id"] = uid
        try:
            doc = self._details(base, fields)
            line = self._serialize(doc)
            if len(line.encode("utf-8")) <= self.settings.limit:
                return line
        except (ValueError, TypeError, OverflowError):
            return self._serialize({**base, "truncated": True})
        reduced = {**base, "truncated": True}
        # Preserve timing, HTTP status and the decision before optional counts.
        for name in ("event", "http", "guardrail", "gateway", "error"):
            if name not in doc:
                continue
            value = doc[name]
            if name in ("guardrail", "gateway"):
                value = {k: v for k, v in value.items() if k in ("status", "mode", "outcome", "stream")}
            candidate = {**reduced, name: value}
            if value and len(self._serialize(candidate).encode()) <= self.settings.limit:
                reduced = candidate
        return self._serialize(reduced)

    def _details(self, base: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
        doc = dict(base)
        duration = fields.get("duration_ms", fields.get("latency_ms"))
        if isinstance(duration, (float, int)) and 0 <= duration < 9e12:
            doc["event"] = {**base["event"], "duration": round(duration * 1_000_000)}
        method, status = fields.get("method"), fields.get("status_code")
        if method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
            doc["http"] = {"request": {"method": method}}
        if type(status) is int and 100 <= status <= 599:
            doc.setdefault("http", {})["response"] = {"status_code": status}
        for key in ("error_type", "error_code"):
            if _label(fields.get(key)):
                doc.setdefault("error", {})[key.removeprefix("error_")] = fields[key]
        details = _safe_fields(fields, base["event"]["action"])
        if details:
            namespace = (
                "analyzer" if self.service == "presidio-analyzer" else "guardrail"
            )
            if base["event"]["action"] in ("gateway_request_completed", "gateway_deployment_attempt"):
                namespace = "gateway"
            doc[namespace] = details
        if "type" not in doc.get("error", {}):
            if type(status) is int and 400 <= status <= 599:
                doc.setdefault("error", {})["type"] = "http_error"
            elif base["log"]["level"] in ("ERROR", "CRITICAL"):
                doc.setdefault("error", {})["type"] = "application_error"
        return doc

    def _serialize(self, doc: dict[str, Any]) -> str:
        if self.settings.format == "text":
            return " ".join(f"{key}={value}" for key, value in doc.items())
        return json.dumps(
            doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
