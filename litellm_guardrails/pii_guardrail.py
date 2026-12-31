"""Custom LiteLLM guardrail for Russian PII masking via Presidio."""

import asyncio
from contextvars import ContextVar
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import time
import uuid
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Union
from weakref import WeakKeyDictionary

import anyio
import httpx
import litellm
import yaml
from litellm.integrations.custom_guardrail import CustomGuardrail
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.caching.caching import DualCache
from litellm.types.utils import ImageResponse

from litellm_guardrails.dictionary_policy import (
    DictionaryOutputCollisionError,
    DictionaryPolicyAmbiguousRequestError,
    DictionaryPolicyConfigError,
    DictionarySubstitutionPolicy,
    DictionarySubstitutionResult,
    verify_unique_argument_keys,
)
from litellm_guardrails.anthropic_restoration import (
    AnthropicStreamRestorer, AnthropicToolInputTarget, SSEEventRestorer, is_anthropic_message,
    is_messages_route, message_targets as anthropic_message_targets, messages_stream_error,
    restore_tool_input, normalize_messages_bridge_output,
)
from litellm_guardrails.restoration_mapping import (
    RestorationMapping, decode_mapping, encode_mapping, json_atom_spans, json_escape_spans, json_key_spans,
    RestorationKeyCollision,
)

from litellm_guardrails.streaming_restoration import (
    ResponsesStreamNormalizer,
    StreamingResponseRestorer,
    restore_arguments,
    restore_text,
)
from litellm_guardrails.stream_cleanup import finish_stream_cleanup as _finish_stream_cleanup
from litellm_guardrails import guardrail_reporting as reporting
from litellm_guardrails.sse_integrity import IncompleteUpstreamStream
from litellm_guardrails.attachment_policy import (
    AttachmentPolicyError, AttachmentTextTarget, collect_attachment_targets,
)
from litellm_guardrails.request_cancellation import (
    ClientDisconnected, until_client_disconnect, register_request_cleanup, unregister_request_cleanup,
    bind_guardrail_audit_id, mark_guardrail_http_refusal,
)
from litellm_guardrails.session_affinity import GLM_ROUTES, current as routing_session
from litellm_guardrails.responses_state import (
    STATE_METADATA_KEY,
    ResponsesStateError,
    ResponsesStateStore,
    missing_state,
    unavailable_state,
    placeholder_counters,
)
from litellm_guardrails.upstream_stream import TRANSPORT_ID, assert_request_stream_valid, close_request_streams
from litellm_guardrails.metrics import (
    DICTIONARY_SUBSTITUTION_MAPPING_SIZE,
    DICTIONARY_SUBSTITUTIONS_APPLIED,
    FINAL_PAYLOAD_LEAK_CHECK_BLOCKED,
    PII_ANALYSIS_CACHE_LATENCY,
    PII_ANALYSIS_CACHE_REQUESTS,
    PII_ANALYZER_LATENCY,
    PII_BLOCKED_ENTITIES,
    PII_ENTITIES_DETECTED,
    PII_FAIL_CLOSED,
    PII_FAIL_OPEN,
    PII_MAPPING_SIZE,
    PII_POST_CALLS,
    PII_PRE_CALLS,
    PII_PREPROCESSING_LATENCY,
    PII_REDIS_LATENCY,
    PRE_EGRESS_POLICY_BLOCKED,
    REGULATED_TOPIC_POLICY_BLOCKED,
    SYNTHETIC_PII_ALLOWLIST_HITS,
)

try:
    from fastapi import HTTPException
except ImportError:  # pragma: no cover - local lightweight test env without FastAPI.
    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: Any):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

if not any(
    getattr(handler, "_ru_llm_proxy_guardrail_handler", False)
    for handler in logger.handlers
):
    _guardrail_log_handler = logging.StreamHandler()
    _guardrail_log_handler.setLevel(logging.INFO)
    _guardrail_log_handler.setFormatter(logging.Formatter("%(message)s"))
    _guardrail_log_handler._ru_llm_proxy_guardrail_handler = True
    logger.addHandler(_guardrail_log_handler)


# Presidio Analyzer service URL from environment
PRESIDIO_ANALYZER_URL = os.getenv("PRESIDIO_ANALYZER_URL", "http://presidio-analyzer:5001")
DEFAULT_DICTIONARY_SUBSTITUTIONS_FILE = os.getenv(
    "DICTIONARY_SUBSTITUTIONS_FILE",
    os.path.join(
        os.path.dirname(__file__),
        "dictionary-substitutions.default.json",
    ),
)
DICTIONARY_SUBSTITUTIONS_ENABLED = os.getenv(
    "DICTIONARY_SUBSTITUTIONS_ENABLED",
    "true",
)
DICTIONARY_SUBSTITUTIONS_FILE = DEFAULT_DICTIONARY_SUBSTITUTIONS_FILE
DICTIONARY_SUBSTITUTIONS_JSON = os.getenv("DICTIONARY_SUBSTITUTIONS_JSON", "")
DICTIONARY_SUBSTITUTIONS_FAILURE_MODE = os.getenv(
    "DICTIONARY_SUBSTITUTIONS_FAILURE_MODE",
    "fail_closed",
)

FAILURE_MODES = {"fail_open", "fail_closed"}
POLICY_MODES = {"mask", "block"}
PRE_EGRESS_POLICY_MODES = {"block", "off"}
FINAL_PAYLOAD_LEAK_CHECK_MODES = {"block", "off"}
REGULATED_TOPIC_POLICY_MODES = {"block", "off"}
REGULATED_TOPIC_POLICY_ACTIONS = {"block"}
SYNTHETIC_PII_ALLOWLIST_MODES = {"allow", "off"}
SYNTHETIC_PII_ALLOWLIST_POLICIES = {"pii"}
SYNTHETIC_PII_ALLOWLIST_SAFE_PATTERN_MARKERS = (
    "EXAMPLE\\.TEST",
    "EXAMPLE\\.COM",
    "EXAMPLE\\.ORG",
    "EXAMPLE\\.NET",
    "\\.TEST",
    "TEST_",
    "RU_PROXY_",
    "SYNTHETIC_",
    "CANARY_",
)
SYNTHETIC_PII_ALLOWLIST_MAX_PATTERN_LENGTH = 256
RESPONSES_OPAQUE_ENCRYPTED_ITEM_TYPES = frozenset({"reasoning", "compaction"})
RESPONSES_OPAQUE_ENCRYPTED_FIELD = "encrypted_content"
FINAL_PAYLOAD_LEAK_CHECK_PROVIDER_BOUND_FIELDS = (
    "tools",
    "tool_choice",
    "functions",
    "function_call",
    "prediction",
    "response_format",
    "text",
    "extra_body",
    "stop",
    "stop_sequences",
    "prompt_cache_key",
    "safety_identifier",
    "web_search_options",
    "user",
    "metadata",
)
FINAL_PAYLOAD_LEAK_CHECK_PROVIDER_BOUND_REQUEST_FIELDS = (
    "messages",
    "input",
    "instructions",
    "system",
)
DEFAULT_PII_MAPPING_TTL_SECONDS = 3600
ANALYSIS_CACHE_SCHEMA_VERSION = 1
JSON_ARGUMENTS_CACHE_CONTRACT_VERSION = 1
ANALYSIS_CACHE_KEY_PREFIX = "pii_analysis_cache:v1:"
ANALYSIS_CACHE_INDEX_KEY = "pii_analysis_cache_index:v1"
ANALYSIS_CACHE_MAX_ENTRIES = 10_000
ANALYSIS_CACHE_MAX_VALUE_BYTES = 64 * 1024
ANALYSIS_CACHE_MAX_ENTITIES = 2_000
ANALYSIS_CACHE_SCORE_THRESHOLD = 0.35
ANALYSIS_CACHE_SIGNATURE_PATTERN = re.compile(r"^[0-9a-f]{64}$")
ANALYSIS_CACHE_ENTITY_TYPE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
LITELLM_SALT_KEY = os.getenv("LITELLM_SALT_KEY", "")
PII_BLOCKED_MESSAGE = "Request contains personal data and was blocked by PII policy."
PRE_EGRESS_POLICY_BLOCKED_MESSAGE = (
    "Request contains configuration or log data and was blocked by pre-egress policy."
)
FINAL_PAYLOAD_LEAK_CHECK_BLOCKED_MESSAGE = (
    "Request contains a confirmed raw leak marker and was blocked before provider egress."
)
REGULATED_TOPIC_POLICY_BLOCKED_MESSAGE = (
    "Request contains regulated internal compliance content and was blocked by regulated-topic policy."
)
PII_REQUEST_ID_METADATA_KEY = "pii_request_id"
PII_STREAMING_RESTORATION_DONE_METADATA_KEY = "pii_streaming_restoration_done"
ANALYZER_OVERLOADED_MESSAGE = "PII guardrail analyzer overloaded"
ANALYZER_UNAVAILABLE_MESSAGE = "PII guardrail required analyzer unavailable"
DEPENDENCY_UNAVAILABLE_MESSAGE = "PII guardrail dependency unavailable"
ANALYZER_OVERLOAD_REASONS = frozenset({"queue_full", "queue_timeout"})
DEFAULT_ANALYZER_RETRY_AFTER_SECONDS = 1
DEFAULT_DEPENDENCY_RETRY_AFTER_SECONDS = 1
MAX_ANALYZER_RETRY_AFTER_SECONDS = 3_600
ANALYZER_REQUEST_ID_HEADER = "X-Ru-LLM-Request-ID"
ANALYZER_TEXT_FIELD_INDEX_HEADER = "X-Ru-LLM-Text-Field-Index"
ANALYZER_BUDGET_HEADER = "X-Ru-LLM-Analysis-Budget-Seconds"
_ANALYSIS_DEADLINE: ContextVar[Optional[float]] = ContextVar("pii_analysis_deadline", default=None)
_ATTACHMENT_DLP_REQUIRED: ContextVar[bool] = ContextVar("attachment_dlp_required", default=False)
_DICTIONARY_RESERVED_PLACEHOLDERS = ContextVar('dictionary_reserved_placeholders', default=frozenset())
_DICTIONARY_REQUEST_PLAN = ContextVar('dictionary_request_plan', default=None)
_ANALYZER_CALL_CONTEXT: ContextVar[Optional[tuple[str, int, bool]]] = ContextVar(
    "ru_llm_proxy_analyzer_call_context",
    default=None,
)
_STANDARD_LOGGING_DECISION = reporting.current
ANALYZER_FAILURE_PHASES = frozenset(
    {
        "artifact_verification",
        "model_validation",
        "model_loading",
        "warmup",
        "readiness",
        "normalization",
        "tokenization",
        "windowing",
        "inference",
        "decoding",
        "offset_mapping",
        "startup",
        "triton_loading",
        "triton_readiness",
        "postprocessing",
    }
)
ANALYZER_FAILURE_CLASSES = frozenset(
    {
        "artifact_invalid",
        "manifest_contract_invalid",
        "dependency_import_failed",
        "tokenizer_load_failed",
        "model_load_failed",
        "runtime_contract_invalid",
        "warmup_failed",
        "not_ready",
        "normalization_failed",
        "tokenizer_failed",
        "window_planning_failed",
        "window_boundary_unresolved",
        "forward_pass_failed",
        "bio_decoding_failed",
        "offset_mapping_failed",
        "unexpected_failure",
        "startup_failed",
        "triton_load_failed",
        "triton_unavailable",
        "triton_overloaded",
        "triton_contract_invalid",
        "analysis_deadline_exceeded",
        "span_postprocessing_failed",
    }
)

_ENV_SECRET_KEY_PATTERN = (
    r"DATABASE_URL|REDIS_URL|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|"
    r"PGPASSWORD|MYSQL_PWD|DOCKER_AUTH_CONFIG|"
    r"SECRET_KEY|JWT_SECRET|"
    r"(?:[A-Z][A-Z0-9_]*_)?(?:"
    r"API_KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY|MASTER_KEY|SALT_KEY|"
    r"PASS|PWD|DSN|URI|CONNECTION_STRING|AUTH_CONFIG"
    r")(?:_[0-9]+)?"
)
_ENV_SECRET_ASSIGNMENT_RE = re.compile(
    rf"(?m)(?:^[ \t]*(?:-[ \t]*)?(?:export[ \t]+)?[\"']?|[\[{{,][ \t]*[\"']?)"
    rf"(?:{_ENV_SECRET_KEY_PATTERN})[\"']?[ \t]*=[ \t]*\S"
)
_ENV_SECRET_YAML_MAPPING_RE = re.compile(
    rf"(?m)(?:^[ \t-]*[\"']?|(?:(?P<brace>\{{)|[\[,])[ \t]*[\"']?)"
    rf"(?:{_ENV_SECRET_KEY_PATTERN})[\"']?[ \t]*:[ \t]*\S"
)
# Keep detecting a continued secret in snippets that are not complete YAML
# documents, including after masking has changed the value's syntax.
_YAML_BLANK_OR_COMMENT_LINE = r"[ \t]*(?:#[^\r\n]*)?\r?\n"
_YAML_NODE_PROPERTIES = r"(?:[&!][^ \t\r\n]+(?:[ \t]+|\r?\n[ \t]+))*"
_YAML_ENV_SECRET_KEY = rf"{_YAML_NODE_PROPERTIES}[\"']?(?:{_ENV_SECRET_KEY_PATTERN})[\"']?"
_ENV_SECRET_YAML_MULTILINE_VALUE_RE = re.compile(
    rf"(?m)^(?P<indent>[ \t]*)"
    rf"(?:-[ \t]+{_YAML_ENV_SECRET_KEY}[ \t]*="
    rf"|{_YAML_ENV_SECRET_KEY}[ \t]*:"
    rf"|\?[ \t]+{_YAML_ENV_SECRET_KEY}[ \t]*(?:#[^\r\n]*)?\r?\n"
    rf"(?:{_YAML_BLANK_OR_COMMENT_LINE})*(?P=indent):)"
    rf"[ \t]*(?:#[^\r\n]*)?\r?\n"
    rf"(?:{_YAML_BLANK_OR_COMMENT_LINE})*(?P=indent)[ \t]+[^ \t\r\n#]"
)
_ENV_SECRET_KEY_RE = re.compile(rf"^(?:{_ENV_SECRET_KEY_PATTERN})$")
_YAML_CONTAINER_HINT_RE = re.compile(
    r"(?m)^[ \t]*(?:[\[{'\"]|[-?](?=[ \t\r\n]|$)|[\w.-]+[ \t]*:(?=[ \t\r\n]|$))"
)
_YAML_ENV_SECRET_HINT_RE = re.compile(
    rf"\benvironment[\"']?[ \t]*:|\b(?:{_ENV_SECRET_KEY_PATTERN})[\"']?[ \t]*[=:]"
)
_YAML_EVENT_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_CONTEXT_CHARACTER_LIMIT = 256 * 1024
_YAML_CONTEXT_EVENT_LIMIT = 8192
_YAML_CONTEXT_DEPTH_LIMIT = 64
# Recognize only a whole test command line, optionally with a simple failure
# handler. The restricted suffix covers the originating script without skipping
# a second assignment in an arbitrary shell command on the same line.
_SHELL_EMPTY_DEFAULT_TEST_RE = re.compile(
    r'[ \t]*test[ \t]+-[nz][ \t]+"(?P<reference>\$\{[A-Za-z_][A-Za-z0-9_]*:-\})"'
    r'(?:[ \t]*\|\|[ \t]*[A-Za-z_][A-Za-z0-9_]*[ \t]+(?:[0-9]+|"[A-Za-z0-9_ ]+"))?'
    r"[ \t]*\r?\Z"
)
# Recognize narrow zsh path-history modifiers on standard $PWD (e.g. ${PWD:t}, ${PWD:h:t}),
# which otherwise overlap with YAML flow-mapping syntax `{PWD: <value>}`.
_SHELL_PWD_MODIFIER_RE = re.compile(r"\$\{PWD(?::[threaAP]){1,4}\}")
_SHELL_REFERENCE_LINE_LIMIT = 4096
_ENV_SECRET_REFERENCE_SKIP_LIMIT = 256


def _is_shell_pwd_modifier_reference(text: str, brace: int) -> bool:
    if brace <= 0 or text[brace - 1] != "$":
        return False
    if brace >= 2 and text[brace - 2] == "\\":
        return False
    return _SHELL_PWD_MODIFIER_RE.match(text, brace - 1) is not None


def _is_empty_default_test_reference(text: str, brace: int) -> bool:
    if brace <= 0 or text[brace - 1] != "$":
        return False

    line_start = text.rfind("\n", 0, brace) + 1
    if text[max(0, line_start - 3):line_start].endswith(("\\\n", "\\\r\n")):
        return False
    line_end = text.find("\n", line_start, line_start + _SHELL_REFERENCE_LINE_LIMIT + 1)
    if line_end == -1:
        line_end = len(text)
    if line_end - line_start > _SHELL_REFERENCE_LINE_LIMIT:
        return False

    check = _SHELL_EMPTY_DEFAULT_TEST_RE.match(text, line_start, line_end)
    return check is not None and check.start("reference") == brace - 1


@dataclass
class _YamlMapping:
    expects_key: bool = True
    secret_key: bool = False


def _yaml_has_env_secret_value(text: str) -> bool:
    """Inspect YAML node roles without constructing tagged objects or expanding aliases."""
    if len(text) > _YAML_CONTEXT_CHARACTER_LIMIT:
        return True
    containers: list[_YamlMapping | None] = []
    scalar_anchors: dict[str, str] = {}
    try:
        for count, event in enumerate(yaml.parse(text, Loader=_YAML_EVENT_LOADER), 1):
            if count > _YAML_CONTEXT_EVENT_LIMIT or len(containers) > _YAML_CONTEXT_DEPTH_LIMIT:
                return True
            if isinstance(event, yaml.events.DocumentStartEvent):
                scalar_anchors.clear()
            if isinstance(event, (yaml.events.MappingEndEvent, yaml.events.SequenceEndEvent)):
                containers.pop()
            if not isinstance(event, yaml.events.NodeEvent):
                continue

            value = None
            if isinstance(event, yaml.events.ScalarEvent):
                value = event.value
                if event.anchor is not None:
                    scalar_anchors[event.anchor] = value
            elif isinstance(event, yaml.events.AliasEvent):
                value = scalar_anchors.get(event.anchor)

            if containers:
                parent = containers[-1]
                if parent is None and value is not None:
                    key, separator, literal = value.partition("=")
                    if separator and literal.strip() and _ENV_SECRET_KEY_RE.fullmatch(key.strip()):
                        return True
                if parent is not None:
                    if parent.expects_key:
                        parent.secret_key = (
                            value is not None and _ENV_SECRET_KEY_RE.fullmatch(value) is not None
                        )
                    elif parent.secret_key and (value is None or value.strip()):
                        return True
                    parent.expects_key = not parent.expects_key

            if isinstance(event, yaml.events.MappingStartEvent):
                containers.append(_YamlMapping())
            elif isinstance(event, yaml.events.SequenceStartEvent):
                containers.append(None)
    except yaml.YAMLError:
        # Mixed shell/YAML text is common. Confirmed assignments in those
        # fragments are handled by the scoped lexical checks above.
        pass
    return False


def _env_secret_assignment_present(text: str) -> bool:
    """Detect secret assignments, ignoring a narrow Bash/YAML syntax overlap."""
    # Real assignments keep their original policy regardless of value spelling.
    if _ENV_SECRET_ASSIGNMENT_RE.search(text) or _ENV_SECRET_YAML_MULTILINE_VALUE_RE.search(text):
        return True

    shell_reference_seen = False
    for count, match in enumerate(_ENV_SECRET_YAML_MAPPING_RE.finditer(text), 1):
        if count >= _ENV_SECRET_REFERENCE_SKIP_LIMIT:
            return True
        brace = match.start("brace")
        if not (
            _is_empty_default_test_reference(text, brace)
            or _is_shell_pwd_modifier_reference(text, brace)
        ):
            return True
        shell_reference_seen = True
    if _YAML_CONTAINER_HINT_RE.search(text) is None:
        return False
    return (
        shell_reference_seen or _YAML_ENV_SECRET_HINT_RE.search(text) is not None
    ) and _yaml_has_env_secret_value(text)


_ENV_CREDENTIAL_URL_RE = re.compile(
    r"(?m)(?:^[ \t]*(?:-[ \t]*)?(?:export[ \t]+)?[\"']?|[\[{,][ \t]*[\"']?)"
    r"[A-Z][A-Z0-9_]*"
    r"(?:_URL|_URI|_DSN|_CONNECTION_STRING)?[ \t]*=[ \t]*"
    r"[A-Za-z][A-Za-z0-9+.-]*://[^:\s/@]+:[^@\s]+@\S+"
)
_ENV_CREDENTIAL_URL_YAML_MAPPING_RE = re.compile(
    r"(?m)(?:^[ \t-]*[\"']?|[\[{,][ \t]*[\"']?)"
    r"[A-Z][A-Z0-9_]*"
    r"(?:_URL|_URI|_DSN|_CONNECTION_STRING)?[ \t]*:[ \t]*"
    r"[A-Za-z][A-Za-z0-9+.-]*://[^:\s/@]+:[^@\s]+@\S+"
)
_RAW_CREDENTIAL_URL_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]*://[^:\s/@]+:[^@\s]+@\S+"
)
_ACCESS_LOG_RE = re.compile(
    r'(?m)^\S+\s+\S+\s+\S+\s+\[[^\]\n]+\]\s+"'
    r"(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+\S+\s+HTTP/\d(?:\.\d)?"
    r'"\s+\d{3}\b'
)
_STACK_TRACE_RE = re.compile(
    r"(?m)^(?:Traceback \(most recent call last\):|"
    r"\s+at\s+(?:\S+\s+)?\(?[^)\n]+:\d+(?::\d+)?\)?|"
    r'\s+File "[^"\n]+", line \d+, in \w+)'
)
_RFC3164_SYSLOG_PREFIX_RE = (
    r"[A-Z][a-z]{2}\s+\d{1,2}\s+(?:\d{2}:\d{2}:\d{2}\s+)?\S+\s+"
)
_RFC3339_TIMESTAMP_RE = (
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})"
)
_RFC3339_SYSLOG_PREFIX_RE = rf"{_RFC3339_TIMESTAMP_RE}\s+\S+\s+"
_SYSLOG_PREFIX_RE = (
    rf"(?:{_RFC3164_SYSLOG_PREFIX_RE}|{_RFC3339_SYSLOG_PREFIX_RE})"
)
_AUTH_LOG_RE = re.compile(
    r"(?im)^(?:"
    rf"{_SYSLOG_PREFIX_RE}(?:sshd\[\d+\]:\s+)?(?:failed|accepted) password\b"
    r".*\bfrom\s+\S+\s+port\s+\d+\b|"
    r"sshd\[\d+\]:\s+(?:failed|accepted) password\b"
    r".*\bfrom\s+\S+\s+port\s+\d+\b|"
    rf"{_SYSLOG_PREFIX_RE}.*\bpam_unix\b.*\bauthentication failure\b|"
    rf"{_SYSLOG_PREFIX_RE}sudo:\s+.*\bCOMMAND="
    r")"
)
_JSON_STACKTRACE_FIELD_RE = re.compile(
    r"(?i)\b(?:stack|stacktrace|traceback|exception|error)\b"
)
_PRIVATE_KEY_MARKER_RE = re.compile(
    r"(?i)-----BEGIN (?:[A-Z0-9]+[ \t]+)*PRIVATE KEY(?:[ \t]+BLOCK)?-----"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{20,}\b|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"
)
_JWT_TOKEN_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:sk-ant-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,})\b"
)
_AML_CFT_TOPIC_RE = re.compile(
    r"(?iu)(?:"
    r"\bAML\b|\bCFT\b|anti[-\s]?money[-\s]?laundering|"
    r"counter[-\s]?terror(?:ism)?[-\s]?financ(?:e|ing)|"
    r"ПОД\s*/\s*ФТ|ПОД[-\s]?ФТ|"
    r"противодейств\w*\s+легализац\w*|"
    r"отмыван\w*\s+доход\w*|"
    r"финансирован\w*\s+террор"
    r")"
)
_REGULATED_INTERNAL_CONTEXT_RE = re.compile(
    r"(?iu)\b(?:"
    r"internal|non[-\s]?public|confidential|restricted|"
    r"внутренн\w*|непубличн\w*|конфиденциальн\w*|служебн\w*|закрыт\w*"
    r")\b"
)
_REGULATED_CONTROL_CONTEXT_RE = re.compile(
    r"(?iu)\b(?:"
    r"controls?|procedures?|polic(?:y|ies)|rules?|logic|algorithm|"
    r"thresholds?|scenarios?|typolog(?:y|ies)|risk[-\s]?scor(?:e|ing)|playbooks?|"
    r"регламент\w*|методик\w*|процедур\w*|контрол\w*|правил\w*|"
    r"логик\w*|алгоритм\w*|порог\w*|сценари\w*|типолог\w*|"
    r"скоринг\w*|риск[-\s]?модел\w*"
    r")\b"
)
_SANCTIONS_TOPIC_RE = re.compile(
    r"(?iu)(?:"
    r"sanctions?\s+screening|\bsanctions?\b|"
    r"санкционн\w+\s+скрининг\w*|"
    r"провер\w+\s+по\s+санкционн\w+\s+списк\w*|"
    r"санкци\w+"
    r")"
)
_WATCHLIST_MATCHING_CONTEXT_RE = re.compile(
    r"(?iu)(?:"
    r"watch[-\s]?list|blacklist|deny[-\s]?list|stop[-\s]?list|\bSDN\b|\bOFAC\b|"
    r"санкционн\w+\s+списк\w*|стоп[-\s]?лист|черн\w+\s+список|"
    r"matching|fuzzy[-\s]?match|матчинг\w*|нечетк\w+\s+сравнен\w*"
    r")"
)
_TRANSACTION_MONITORING_TOPIC_RE = re.compile(
    r"(?iu)(?:"
    r"transaction\s+monitoring|мониторинг\s+операц\w*|"
    r"мониторинг\s+транзакц\w*|транзакционн\w+\s+мониторинг"
    r")"
)
_THRESHOLD_SCENARIO_CONTEXT_RE = re.compile(
    r"(?iu)\b(?:"
    r"thresholds?|triggers?|rules?|scenarios?|typolog(?:y|ies)|alerts?|red[-\s]?flags?|"
    r"порог\w*|триггер\w*|правил\w*|сценари\w*|типолог\w*|"
    r"алерт\w*|сигнал\w*|красн\w+\s+флаг\w*"
    r")\b"
)
_SUSPICIOUS_ACTIVITY_TOPIC_RE = re.compile(
    r"(?iu)(?:"
    r"suspicious\s+activity|\bSAR\b|\bSTR\b|"
    r"подозрительн\w+\s+операц\w*|сомнительн\w+\s+операц\w*|"
    r"сообщени\w+\s+о\s+подозрительн\w+"
    r")"
)
_INVESTIGATION_PLAYBOOK_CONTEXT_RE = re.compile(
    r"(?iu)(?:"
    r"investigation\s+playbook|case\s+workflow|escalation\s+matrix|"
    r"decision\s+tree|step[-\s]?by[-\s]?step|"
    r"плейбук|маршрут\s+эскалац\w*|матриц\w+\s+эскалац\w*|"
    r"дерев\w+\s+решен\w*|порядок\s+расследован\w*|шаг\w+\s+расследован\w*"
    r")"
)
_BYPASS_SENSITIVE_CONTEXT_RE = re.compile(
    r"(?iu)(?:"
    r"bypass|evad(?:e|ing)|avoid\s+(?:detection|triggering|alerts?)|work\s+around|"
    r"обойти|обход\w*|уклонит\w*|не\s+попасть|избежат\w+\s+срабатыван\w*|"
    r"скрыть\s+от|как\s+пройти\s+провер"
    r")"
)
REGULATED_TOPIC_POLICY_DEFAULT_RULES = (
    {
        "category": "aml_cft",
        "rule_id": "aml_cft_internal_controls",
        "action": "block",
    },
    {
        "category": "sanctions_screening",
        "rule_id": "sanctions_watchlist_matching",
        "action": "block",
    },
    {
        "category": "transaction_monitoring",
        "rule_id": "transaction_monitoring_thresholds",
        "action": "block",
    },
    {
        "category": "suspicious_activity_investigation",
        "rule_id": "suspicious_activity_playbook",
        "action": "block",
    },
    {
        "category": "bypass_sensitive_procedure",
        "rule_id": "compliance_bypass_procedure",
        "action": "block",
    },
)


class AnalyzerOverloadedError(RuntimeError):
    """Raised when the Presidio Analyzer rejects work due to capacity policy."""

    def __init__(
        self,
        reason: str = "unknown",
        retry_after_seconds: int = DEFAULT_ANALYZER_RETRY_AFTER_SECONDS,
    ):
        normalized_reason = (
            reason if reason in ANALYZER_OVERLOAD_REASONS else "unknown"
        )
        super().__init__(f"Presidio Analyzer overloaded: {normalized_reason}")
        self.reason = normalized_reason
        self.retry_after_seconds = _normalize_analyzer_retry_after(
            retry_after_seconds
        )


class AnalyzerUnavailableError(RuntimeError):
    """Raised when the required Presidio NER backend is unavailable."""

    def __init__(self, *, phase: str = "readiness", failure_class: str = "not_ready",
                 retry_after_seconds: int = DEFAULT_ANALYZER_RETRY_AFTER_SECONDS):
        super().__init__(ANALYZER_UNAVAILABLE_MESSAGE)
        self.phase = phase if phase in ANALYZER_FAILURE_PHASES else "readiness"
        self.failure_class = (
            failure_class
            if failure_class in ANALYZER_FAILURE_CLASSES
            else "unexpected_failure"
        )
        self.retryable = self.failure_class not in {
            "analysis_deadline_exceeded", "triton_contract_invalid", "window_boundary_unresolved",
        }
        self.retry_after_seconds = _normalize_analyzer_retry_after(retry_after_seconds)


def _normalize_analyzer_retry_after(value: object) -> int:
    """Return bounded Retry-After delta seconds from an internal response."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return DEFAULT_ANALYZER_RETRY_AFTER_SECONDS
    try:
        seconds = int(value)
    except ValueError:
        return DEFAULT_ANALYZER_RETRY_AFTER_SECONDS
    if not 1 <= seconds <= MAX_ANALYZER_RETRY_AFTER_SECONDS:
        return DEFAULT_ANALYZER_RETRY_AFTER_SECONDS
    return seconds


def _get_int_env(name: str, default: int) -> int:
    """Read integer environment variable with a safe fallback."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        logger.warning("Invalid %s=%r, falling back to %s", name, raw_value, default)
        return default
    return _normalize_positive_int(name, value, default)


def _normalize_positive_int(name: str, value: int, default: int) -> int:
    """Return value when positive, otherwise log and return default."""
    if value > 0:
        return value
    logger.warning("Invalid %s=%r, falling back to %s", name, value, default)
    return default


def _get_float_env(name: str, default: float) -> float:
    """Read float environment variable with a safe fallback."""
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = float(raw_value)
    except ValueError:
        logger.warning("Invalid %s=%r, falling back to %s", name, raw_value, default)
        return default
    return _normalize_positive_float(name, value, default)


def _normalize_positive_float(name: str, value: float, default: float) -> float:
    """Return a finite positive limit, otherwise log and return default."""
    if math.isfinite(value) and value > 0:
        return value
    logger.warning("Invalid %s=%r, falling back to %s", name, value, default)
    return default


# Redis for storing PII mappings (for unmasking responses)
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")
PII_GUARDRAIL_REDIS_MAX_CONNECTIONS = _get_int_env(
    "PII_GUARDRAIL_REDIS_MAX_CONNECTIONS",
    20,
)
PII_GUARDRAIL_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS = _get_float_env(
    "PII_GUARDRAIL_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS",
    1.0,
)
PII_GUARDRAIL_REDIS_SOCKET_TIMEOUT_SECONDS = _get_float_env(
    "PII_GUARDRAIL_REDIS_SOCKET_TIMEOUT_SECONDS",
    2.0,
)
PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS = _get_float_env(
    "PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS",
    240.0,
)
PII_GUARDRAIL_ANALYZER_CONNECT_TIMEOUT_SECONDS = _get_float_env(
    "PII_GUARDRAIL_ANALYZER_CONNECT_TIMEOUT_SECONDS",
    5.0,
)
PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS = _get_int_env(
    "PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS",
    20,
)
PII_GUARDRAIL_ANALYZER_MAX_KEEPALIVE_CONNECTIONS = _get_int_env(
    "PII_GUARDRAIL_ANALYZER_MAX_KEEPALIVE_CONNECTIONS",
    10,
)
PII_MAPPING_TTL_SECONDS = _get_int_env(
    "PII_MAPPING_TTL_SECONDS",
    DEFAULT_PII_MAPPING_TTL_SECONDS,
)
PII_GUARDRAIL_FAILURE_MODE = os.getenv("PII_GUARDRAIL_FAILURE_MODE", "fail_closed")
PII_GUARDRAIL_MODE = os.getenv("PII_GUARDRAIL_MODE", "mask")
PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS = os.getenv(
    "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS",
    "false",
)
_PLACEHOLDER_TOKEN_RE = re.compile(r"<([A-Z][A-Z0-9_]*)_([1-9][0-9]*)>")
PRE_EGRESS_POLICY_MODE = os.getenv("PRE_EGRESS_POLICY_MODE", "block")
FINAL_PAYLOAD_LEAK_CHECK_MODE = os.getenv("FINAL_PAYLOAD_LEAK_CHECK_MODE", "block")
REGULATED_TOPIC_POLICY_MODE = os.getenv("REGULATED_TOPIC_POLICY_MODE", "off")
REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON = os.getenv(
    "REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON",
    "",
)
SYNTHETIC_PII_ALLOWLIST_MODE = os.getenv("SYNTHETIC_PII_ALLOWLIST_MODE", "off")
SYNTHETIC_PII_ALLOWLIST_JSON = os.getenv("SYNTHETIC_PII_ALLOWLIST_JSON", "[]")
FINAL_PAYLOAD_LEAK_CHECK_CANARIES = tuple(
    token.strip()
    for token in re.split(r"[\n,]", os.getenv("FINAL_PAYLOAD_LEAK_CHECK_CANARIES", ""))
    if token.strip()
)
_REDIS_CLIENTS_BY_LOOP = WeakKeyDictionary()
_ANALYZER_HTTP_CLIENTS_BY_LOOP = WeakKeyDictionary()
_ANALYSIS_CACHE_INFLIGHT_BY_LOOP = WeakKeyDictionary()


@dataclass
class _AnalysisCacheFlight:
    task: asyncio.Task
    waiters: int = 0


def _unique_clients(clients: list[Any]) -> list[Any]:
    """Return clients once even if the same object appears in multiple loops."""
    unique = []
    seen = set()
    for client in clients:
        marker = id(client)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(client)
    return unique


def _get_shared_redis_client():
    """Return a per-event-loop Redis client shared by guardrail instances."""
    loop = asyncio.get_running_loop()
    client = _REDIS_CLIENTS_BY_LOOP.get(loop)
    if client is None:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            REDIS_URL,
            decode_responses=True,
            max_connections=PII_GUARDRAIL_REDIS_MAX_CONNECTIONS,
            socket_connect_timeout=(
                PII_GUARDRAIL_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS
            ),
            socket_timeout=PII_GUARDRAIL_REDIS_SOCKET_TIMEOUT_SECONDS,
        )
        _REDIS_CLIENTS_BY_LOOP[loop] = client
    return client


def _get_shared_analyzer_http_client() -> httpx.AsyncClient:
    """Return a per-event-loop HTTP client shared by guardrail instances."""
    loop = asyncio.get_running_loop()
    client = _ANALYZER_HTTP_CLIENTS_BY_LOOP.get(loop)
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout=PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS,
                connect=PII_GUARDRAIL_ANALYZER_CONNECT_TIMEOUT_SECONDS,
            ),
            limits=httpx.Limits(
                max_connections=PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS,
                max_keepalive_connections=(
                    PII_GUARDRAIL_ANALYZER_MAX_KEEPALIVE_CONNECTIONS
                ),
            ),
        )
        _ANALYZER_HTTP_CLIENTS_BY_LOOP[loop] = client
    return client


def _get_analysis_cache_inflight() -> dict[str, _AnalysisCacheFlight]:
    """Return in-flight field analyses shared by guardrails in one event loop."""
    loop = asyncio.get_running_loop()
    tasks = _ANALYSIS_CACHE_INFLIGHT_BY_LOOP.get(loop)
    if tasks is None:
        tasks = {}
        _ANALYSIS_CACHE_INFLIGHT_BY_LOOP[loop] = tasks
    return tasks


async def _maybe_await(value: Any) -> None:
    """Await async close results and ignore synchronous close results."""
    if inspect.isawaitable(value):
        await value


async def _close_client(
    client: Any,
    *,
    operation: str,
    close_connection_pool: bool = False,
) -> None:
    """Close a dependency client without leaking cleanup errors into shutdown."""
    close = getattr(client, "aclose", None)
    if callable(close):
        try:
            if close_connection_pool:
                await _maybe_await(close(close_connection_pool=True))
            else:
                await _maybe_await(close())
            return
        except TypeError:
            try:
                await _maybe_await(close())
            except Exception as exc:
                _safe_log(
                    logging.WARNING,
                    "pii_guardrail_dependency_client_close_failed",
                    operation=operation,
                    error_type=type(exc).__name__,
                )
            return
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                "pii_guardrail_dependency_client_close_failed",
                operation=operation,
                error_type=type(exc).__name__,
            )
            return

    close = getattr(client, "close", None)
    if callable(close):
        try:
            await _maybe_await(close())
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                "pii_guardrail_dependency_client_close_failed",
                operation=operation,
                error_type=type(exc).__name__,
            )


async def close_guardrail_dependency_clients() -> None:
    """Close shared guardrail dependency clients and clear process-local caches."""
    redis_clients = _unique_clients(list(_REDIS_CLIENTS_BY_LOOP.values()))
    analyzer_clients = _unique_clients(list(_ANALYZER_HTTP_CLIENTS_BY_LOOP.values()))
    flights = _ANALYSIS_CACHE_INFLIGHT_BY_LOOP.get(asyncio.get_running_loop(), {})
    pending = [flight.task for flight in flights.values() if not flight.task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    _REDIS_CLIENTS_BY_LOOP.clear()
    _ANALYZER_HTTP_CLIENTS_BY_LOOP.clear()
    _ANALYSIS_CACHE_INFLIGHT_BY_LOOP.clear()

    for client in analyzer_clients:
        await _close_client(client, operation="analyzer_http_client")
    for client in redis_clients:
        await _close_client(
            client,
            operation="redis_client",
            close_connection_pool=True,
        )

def _safe_log(level: int, event: str, **fields) -> None:
    """Write structured logs without prompt text or raw PII values."""
    logger.log(
        level,
        json.dumps(
            {"event": event, **fields},
            ensure_ascii=False,
            sort_keys=True,
        ),
    )


def _latency_ms(started_at: float) -> float:
    """Return elapsed milliseconds rounded for stable structured logs."""
    return round((time.perf_counter() - started_at) * 1000, 3)


class RuPIIGuardrail(CustomGuardrail):
    """LiteLLM custom guardrail that masks or blocks Russian PII using Presidio.

    Flow:
    1. async_pre_call_hook: block operational payloads, mask/block PII, then
       run final provider-bound leak checks before saving mappings
    2. async_post_call_success_hook: unmask PII in responses when mapping exists
    """

    _set_logging_decision = staticmethod(reporting.set_decision)
    _write_guardrail_information = reporting.write_information

    def __init__(
        self,
        failure_mode: Optional[str] = None,
        pii_mode: Optional[str] = None,
        pre_egress_policy_mode: Optional[str] = None,
        final_payload_leak_check_mode: Optional[str] = None,
        final_payload_leak_check_canaries: Optional[tuple[str, ...]] = None,
        regulated_topic_policy_mode: Optional[str] = None,
        regulated_topic_policy_extra_rules_json: Optional[str] = None,
        synthetic_pii_allowlist_mode: Optional[str] = None,
        synthetic_pii_allowlist_json: Optional[str] = None,
        dictionary_substitutions_enabled: Optional[Union[str, bool]] = None,
        dictionary_substitutions_file: Optional[str] = None,
        dictionary_substitutions_json: Optional[str] = None,
        dictionary_substitutions_failure_mode: Optional[str] = None,
        dictionary_collision_resolution: str = "reject",
        mapping_ttl_seconds: Optional[int] = None,
        deduplicate_placeholders: Optional[Union[str, bool]] = None,
        **kwargs,
    ):
        self._redis = None
        self._analysis_cache_secret = (
            LITELLM_SALT_KEY.encode("utf-8") if LITELLM_SALT_KEY else None
        )
        self.failure_mode = self._normalize_failure_mode(
            failure_mode or PII_GUARDRAIL_FAILURE_MODE
        )
        self.pii_mode = self._normalize_policy_mode(pii_mode or PII_GUARDRAIL_MODE)
        self.deduplicate_placeholders = self._normalize_bool_setting(
            deduplicate_placeholders
            if deduplicate_placeholders is not None
            else PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS,
            default=False,
        )
        self.pre_egress_policy_mode = self._normalize_pre_egress_policy_mode(
            pre_egress_policy_mode or PRE_EGRESS_POLICY_MODE
        )
        self.final_payload_leak_check_mode = (
            self._normalize_final_payload_leak_check_mode(
                final_payload_leak_check_mode or FINAL_PAYLOAD_LEAK_CHECK_MODE
            )
        )
        self.final_payload_leak_check_canaries = tuple(
            token
            for token in (
                final_payload_leak_check_canaries
                if final_payload_leak_check_canaries is not None
                else FINAL_PAYLOAD_LEAK_CHECK_CANARIES
            )
            if token
        )
        self.regulated_topic_policy_mode = (
            self._normalize_regulated_topic_policy_mode(
                regulated_topic_policy_mode or REGULATED_TOPIC_POLICY_MODE
            )
        )
        self.regulated_topic_policy_extra_rules = (
            self._load_regulated_topic_policy_extra_rules(
                regulated_topic_policy_extra_rules_json
                if regulated_topic_policy_extra_rules_json is not None
                else REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON
            )
        )
        self.synthetic_pii_allowlist_mode = (
            self._normalize_synthetic_pii_allowlist_mode(
                synthetic_pii_allowlist_mode or SYNTHETIC_PII_ALLOWLIST_MODE
            )
        )
        self.synthetic_pii_allowlist_rules = (
            self._load_synthetic_pii_allowlist_rules(
                synthetic_pii_allowlist_json
                if synthetic_pii_allowlist_json is not None
                else SYNTHETIC_PII_ALLOWLIST_JSON
            )
        )
        self.dictionary_substitutions_failure_mode = self._normalize_failure_mode(
            dictionary_substitutions_failure_mode
            or DICTIONARY_SUBSTITUTIONS_FAILURE_MODE
        )
        if dictionary_collision_resolution not in {"reject", "unique_aliases"}:
            raise ValueError("dictionary_collision_resolution must be reject or unique_aliases")
        self.dictionary_collision_resolution = dictionary_collision_resolution
        self.dictionary_substitutions_enabled = self._normalize_bool_setting(
            dictionary_substitutions_enabled
            if dictionary_substitutions_enabled is not None
            else DICTIONARY_SUBSTITUTIONS_ENABLED,
            default=True,
        )
        self.dictionary_substitution_policy = (
            self._load_dictionary_substitution_policy(
                dictionary_substitutions_file
                if dictionary_substitutions_file is not None
                else DICTIONARY_SUBSTITUTIONS_FILE,
                dictionary_substitutions_json
                if dictionary_substitutions_json is not None
                else DICTIONARY_SUBSTITUTIONS_JSON,
            )
            if self.dictionary_substitutions_enabled
            else DictionarySubstitutionPolicy([])
        )
        self.mapping_ttl_seconds = _normalize_positive_int(
            "PII_MAPPING_TTL_SECONDS",
            mapping_ttl_seconds
            if mapping_ttl_seconds is not None
            else PII_MAPPING_TTL_SECONDS,
            PII_MAPPING_TTL_SECONDS,
        )
        super().__init__(**kwargs)

    @staticmethod
    def _normalize_failure_mode(value: str) -> str:
        """Normalize and validate guardrail failure behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode not in FAILURE_MODES:
            logger.warning(
                "Unknown PII_GUARDRAIL_FAILURE_MODE=%r, falling back to fail_closed",
                value,
            )
            return "fail_closed"
        return mode

    @staticmethod
    def _normalize_policy_mode(value: str) -> str:
        """Normalize and validate normal PII policy behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode not in POLICY_MODES:
            logger.warning(
                "Unknown PII_GUARDRAIL_MODE=%r, falling back to mask",
                value,
            )
            return "mask"
        return mode

    @staticmethod
    def _normalize_pre_egress_policy_mode(value: str) -> str:
        """Normalize and validate config/log pre-egress policy behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode in {"disabled", "disable", "false", "0"}:
            mode = "off"
        if mode in {"enabled", "enable", "true", "1"}:
            mode = "block"
        if mode not in PRE_EGRESS_POLICY_MODES:
            logger.warning(
                "Unknown PRE_EGRESS_POLICY_MODE=%r, falling back to block",
                value,
            )
            return "block"
        return mode

    @staticmethod
    def _normalize_final_payload_leak_check_mode(value: str) -> str:
        """Normalize and validate final provider-bound leak-check behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode in {"disabled", "disable", "false", "0"}:
            mode = "off"
        if mode in {"enabled", "enable", "true", "1"}:
            mode = "block"
        if mode not in FINAL_PAYLOAD_LEAK_CHECK_MODES:
            logger.warning(
                "Unknown FINAL_PAYLOAD_LEAK_CHECK_MODE=%r, falling back to block",
                value,
            )
            return "block"
        return mode

    @staticmethod
    def _normalize_regulated_topic_policy_mode(value: str) -> str:
        """Normalize and validate regulated-topic policy behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode in {"disabled", "disable", "false", "0"}:
            mode = "off"
        if mode in {"enabled", "enable", "true", "1"}:
            mode = "block"
        if mode not in REGULATED_TOPIC_POLICY_MODES:
            logger.warning(
                "Unknown REGULATED_TOPIC_POLICY_MODE=%r, falling back to off",
                value,
            )
            return "off"
        return mode

    @staticmethod
    def _normalize_synthetic_pii_allowlist_mode(value: str) -> str:
        """Normalize and validate synthetic/test PII allowlist behavior."""
        mode = value.strip().lower().replace("-", "_")
        if mode in {"disabled", "disable", "false", "0"}:
            mode = "off"
        if mode in {"enabled", "enable", "true", "1"}:
            mode = "allow"
        if mode not in SYNTHETIC_PII_ALLOWLIST_MODES:
            logger.warning(
                "Unknown SYNTHETIC_PII_ALLOWLIST_MODE=%r, falling back to off",
                value,
            )
            return "off"
        return mode

    @staticmethod
    def _normalize_bool_setting(value: Union[str, bool], default: bool) -> bool:
        """Normalize common env-style boolean values."""
        if isinstance(value, bool):
            return value
        normalized = str(value or "").strip().lower()
        if normalized in {"1", "true", "yes", "on", "enabled", "enable"}:
            return True
        if normalized in {"0", "false", "no", "off", "disabled", "disable"}:
            return False
        logger.warning("Unknown boolean setting value=%r, falling back", value)
        return default

    @staticmethod
    def _normalize_policy_label(value: Any, fallback: str) -> str:
        """Return a bounded label safe for logs and metrics."""
        normalized = re.sub(
            r"[^a-zA-Z0-9_:-]+",
            "_",
            str(value or "").strip().lower(),
        ).strip("_:-")
        return (normalized[:80] or fallback)

    def _load_dictionary_substitution_policy(
        self,
        file_path: str,
        raw_json: str,
    ) -> DictionarySubstitutionPolicy:
        """Load reversible dictionary substitutions from JSON env or file."""
        try:
            if raw_json and raw_json.strip():
                return DictionarySubstitutionPolicy.from_json_text(raw_json)
            if file_path and file_path.strip():
                return DictionarySubstitutionPolicy.from_file(file_path)
            return DictionarySubstitutionPolicy([])
        except DictionaryPolicyConfigError as exc:
            _safe_log(
                logging.ERROR,
                "dictionary_substitution_config_invalid",
                failure_mode=self.dictionary_substitutions_failure_mode,
                error_type=type(exc).__name__,
            )
            if self.dictionary_substitutions_failure_mode == "fail_closed":
                raise
            return DictionarySubstitutionPolicy([])

    @classmethod
    def _load_regulated_topic_policy_extra_rules(
        cls,
        raw_config: str,
    ) -> list[dict[str, Any]]:
        """Load operator-defined block-only regulated-topic regex rules."""
        if not raw_config.strip():
            return []

        try:
            parsed = json.loads(raw_config)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON, ignoring extra rules"
            )
            return []

        if not isinstance(parsed, list):
            logger.warning(
                "REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON must be a JSON array"
            )
            return []

        rules: list[dict[str, Any]] = []
        for index, entry in enumerate(parsed):
            if not isinstance(entry, dict):
                logger.warning(
                    "Ignoring regulated-topic extra rule %s: expected object",
                    index,
                )
                continue

            action = str(entry.get("action") or "block").strip().lower()
            action = action.replace("-", "_")
            if action not in REGULATED_TOPIC_POLICY_ACTIONS:
                logger.warning(
                    "Ignoring regulated-topic extra rule %s: unsupported action",
                    index,
                )
                continue

            pattern = entry.get("pattern")
            if not isinstance(pattern, str) or not pattern.strip():
                logger.warning(
                    "Ignoring regulated-topic extra rule %s: missing pattern",
                    index,
                )
                continue

            flags = re.IGNORECASE | re.UNICODE
            raw_flags = str(entry.get("flags") or "")
            if "m" in raw_flags.lower():
                flags |= re.MULTILINE
            if "s" in raw_flags.lower():
                flags |= re.DOTALL

            try:
                compiled = re.compile(pattern, flags)
            except re.error:
                logger.warning(
                    "Ignoring regulated-topic extra rule %s: invalid regex",
                    index,
                )
                continue

            rules.append(
                {
                    "category": cls._normalize_policy_label(
                        entry.get("category"),
                        "custom_regulated_topic",
                    ),
                    "rule_id": cls._normalize_policy_label(
                        entry.get("rule_id"),
                        f"custom_regulated_topic_{index + 1}",
                    ),
                    "action": "block",
                    "pattern": compiled,
                }
            )

        return rules

    @staticmethod
    def _normalize_policy_list(value: Any, default: tuple[str, ...]) -> set[str]:
        """Normalize a JSON policy list to lowercase bounded names."""
        if value is None:
            items = list(default)
        elif isinstance(value, str):
            items = [value]
        elif isinstance(value, list):
            items = value
        else:
            return set()

        policies = set()
        for item in items:
            normalized = re.sub(
                r"[^a-z0-9_:-]+",
                "_",
                str(item or "").strip().lower(),
            ).strip("_:-")
            if normalized:
                policies.add(normalized)
        return policies

    @staticmethod
    def _safe_string_list(value: Any) -> list[str]:
        """Return non-empty strings without logging their raw contents."""
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, str) and item]

    @staticmethod
    def _synthetic_pattern_has_required_anchors(pattern: str) -> bool:
        """Return whether a regex is anchored to the complete synthetic value."""
        stripped = pattern.strip()
        starts = stripped.startswith("^") or stripped.startswith(r"\A")
        ends = stripped.endswith("$") or stripped.endswith(r"\Z")
        return starts and ends

    @staticmethod
    def _synthetic_pattern_has_safe_namespace(pattern: str) -> bool:
        """Return whether a regex references an approved synthetic namespace."""
        upper_pattern = pattern.upper()
        return any(
            marker in upper_pattern
            for marker in SYNTHETIC_PII_ALLOWLIST_SAFE_PATTERN_MARKERS
        )

    @classmethod
    def _is_safe_synthetic_allowlist_pattern(cls, pattern: str) -> bool:
        """Reject broad regexes; allow only anchored controlled namespaces."""
        stripped = pattern.strip()
        if not stripped or len(stripped) > SYNTHETIC_PII_ALLOWLIST_MAX_PATTERN_LENGTH:
            return False
        if stripped in {".*", ".+", "^.*$", "^.+$", r"\A.*\Z", r"\A.+\Z"}:
            return False
        return (
            cls._synthetic_pattern_has_required_anchors(stripped)
            and cls._synthetic_pattern_has_safe_namespace(stripped)
        )

    @classmethod
    def _load_synthetic_pii_allowlist_rules(
        cls,
        raw_config: str,
    ) -> list[dict[str, Any]]:
        """Load exact-value and safe-pattern synthetic/test PII allowlist rules."""
        if not raw_config.strip():
            return []

        try:
            parsed = json.loads(raw_config)
        except (TypeError, ValueError):
            logger.warning("Invalid SYNTHETIC_PII_ALLOWLIST_JSON, ignoring rules")
            return []

        if not isinstance(parsed, list):
            logger.warning("SYNTHETIC_PII_ALLOWLIST_JSON must be a JSON array")
            return []

        rules: list[dict[str, Any]] = []
        for index, entry in enumerate(parsed):
            if not isinstance(entry, dict):
                logger.warning(
                    "Ignoring synthetic PII allowlist rule %s: expected object",
                    index,
                )
                continue

            policies = cls._normalize_policy_list(
                entry.get("policies"),
                tuple(SYNTHETIC_PII_ALLOWLIST_POLICIES),
            )
            if not policies.intersection(SYNTHETIC_PII_ALLOWLIST_POLICIES):
                continue

            raw_entity_types = cls._safe_string_list(entry.get("entity_types"))
            entity_types = {
                cls._normalize_entity_type(entity_type)
                for entity_type in raw_entity_types
            }
            if not entity_types:
                logger.warning(
                    "Ignoring synthetic PII allowlist rule %s: missing entity_types",
                    index,
                )
                continue

            values = frozenset(cls._safe_string_list(entry.get("values")))

            compiled_patterns = []
            for pattern in cls._safe_string_list(entry.get("patterns")):
                if not cls._is_safe_synthetic_allowlist_pattern(pattern):
                    logger.warning(
                        "Ignoring synthetic PII allowlist pattern in rule %s: unsafe pattern",
                        index,
                    )
                    continue
                try:
                    compiled_patterns.append(re.compile(pattern, re.UNICODE))
                except re.error:
                    logger.warning(
                        "Ignoring synthetic PII allowlist pattern in rule %s: invalid regex",
                        index,
                    )

            if not values and not compiled_patterns:
                logger.warning(
                    "Ignoring synthetic PII allowlist rule %s: no exact values or safe patterns",
                    index,
                )
                continue

            rule_id = cls._normalize_policy_label(
                entry.get("rule_id"),
                f"synthetic_pii_allowlist_{index + 1}",
            )
            rules.append(
                {
                    "rule_id": rule_id,
                    "entity_types": frozenset(entity_types),
                    "values": values,
                    "patterns": tuple(compiled_patterns),
                    "policies": frozenset(SYNTHETIC_PII_ALLOWLIST_POLICIES),
                }
            )

        return rules

    def _handle_failure(
        self, operation: str, error: Exception, data: dict, *, request_id: Optional[str] = None,
    ) -> dict:
        """Apply configured fail-open/fail-closed behavior."""
        operation_label = operation.replace(" ", "_")
        if self.failure_mode == "fail_closed":
            PII_FAIL_CLOSED.labels(operation=operation_label).inc()
        else:
            PII_FAIL_OPEN.labels(operation=operation_label).inc()
        _safe_log(
            logging.ERROR,
            "pii_guardrail_failed_open"
            if self.failure_mode == "fail_open"
            else "pii_guardrail_failed_closed",
            operation=operation_label,
            failure_mode=self.failure_mode,
            error_type=type(error).__name__,
        )
        if self.failure_mode == "fail_closed":
            if operation in {"mapping save", "mapping load", "stream mapping load"}:
                self._raise_dependency_unavailable(operation, error, request_id)
            raise RuntimeError(f"PII guardrail {operation} failed") from error
        return data

    def _handle_dictionary_failure(
        self,
        operation: str,
        error: Exception,
        data: dict,
        *,
        request_id: Optional[str] = None,
        force_closed: bool = False,
    ) -> dict:
        """Apply dictionary substitution failure behavior."""
        operation_label = operation.replace(" ", "_")
        closed = (force_closed or isinstance(error, DictionaryOutputCollisionError)
                  or self.dictionary_substitutions_failure_mode == "fail_closed")
        if closed:
            PII_FAIL_CLOSED.labels(operation=f"dictionary_{operation_label}").inc()
        else:
            PII_FAIL_OPEN.labels(operation=f"dictionary_{operation_label}").inc()
        _safe_log(
            logging.ERROR,
            "dictionary_substitution_failed_closed" if closed
            else "dictionary_substitution_failed_open",
            operation=operation_label,
            failure_mode="fail_closed" if closed else "fail_open",
            error_type=type(error).__name__,
        )
        if closed:
            if operation == "ambiguous request":
                error = {
                    "message": "Request contains conflicting original terms and dictionary aliases. Start a clean history or remove the ambiguous alias text.",
                    "type": "dictionary_substitution_ambiguous",
                    "code": "dictionary_substitution_ambiguous",
                    "details": {"retryable": False},
                }
                exc = ProxyException(
                    message=error["message"], type=error["type"], code=422,
                    param={"dictionary_substitution": {"code": error["code"], "details": error["details"]}},
                    provider_specific_fields={"error": error},
                )
                exc.status_code = 422
                raise exc from None
            if operation in {"mapping save", "mapping load", "stream mapping load"}:
                self._raise_dependency_unavailable(operation, error, request_id)
            raise RuntimeError(
                f"Dictionary substitution {operation} failed"
            ) from error
        return data

    def _raise_dependency_unavailable(
        self,
        operation: str,
        error: Exception,
        request_id: Optional[str],
    ) -> None:
        """Expose transient state-store failures as retryable service outages."""
        operation_label = operation.replace(" ", "_")
        structured_error = {
            "message": DEPENDENCY_UNAVAILABLE_MESSAGE,
            "type": "guardrail_dependency_unavailable",
            "code": "guardrail_dependency_unavailable",
            "details": {
                "operation": operation_label,
                "retry_after_seconds": DEFAULT_DEPENDENCY_RETRY_AFTER_SECONDS,
            },
        }
        exc = ProxyException(
            message=DEPENDENCY_UNAVAILABLE_MESSAGE,
            type="guardrail_dependency_unavailable",
            param={
                "guardrail_dependency": {
                    "code": structured_error["code"],
                    "details": structured_error["details"],
                }
            },
            code=503,
            headers={"Retry-After": str(DEFAULT_DEPENDENCY_RETRY_AFTER_SECONDS)},
            provider_specific_fields={"error": structured_error},
        )
        exc.status_code = 503
        mark_guardrail_http_refusal(
            request_id, 503, retry_after_seconds=DEFAULT_DEPENDENCY_RETRY_AFTER_SECONDS,
        )
        raise exc from error

    def _handle_mapping_load_failure(
        self, data: dict, request_id: str, started_at: float, error: Exception, *, stream: bool,
        decision=None,
    ) -> None:
        PII_POST_CALLS.labels(result="error").inc()
        operation = "stream mapping load" if stream else "mapping load"
        self._set_logging_decision(
            "fail_closed" if self._responses_state_context(data) else self.failure_mode,
            decision=decision, failure_operation=operation.replace(" ", "_"),
            error_code="guardrail_dependency_unavailable", error_type=type(error).__name__,
        )
        if self._responses_state_context(data):
            self._raise_responses_state_error(unavailable_state(), decision=decision)
        if self.failure_mode == "fail_closed":
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=started_at,
                status="blocked",
                policy_result="fail_closed",
                guardrail_mode="post_call",
                block_reason="guardrail_failure",
                error_code="guardrail_dependency_unavailable",
                failure_operation=operation.replace(" ", "_"),
                error_type=type(error).__name__,
            )
        self._handle_failure(operation, error, data, request_id=request_id)

    def _log_gateway_audit(
        self,
        *,
        request_id: str,
        data: dict,
        started_at: float,
        status: str,
        policy_result: str,
        guardrail_mode: str = "pre_call",
        call_type: Optional[str] = None,
        redaction_count: int = 0,
        entity_counts: Optional[dict[str, int]] = None,
        block_reason: Optional[str] = None,
        error_code: Optional[str] = None,
        categories: Optional[list[str]] = None,
        rules: Optional[list[str]] = None,
        actions: Optional[list[str]] = None,
        category_counts: Optional[dict[str, int]] = None,
        rule_counts: Optional[dict[str, int]] = None,
        finding_count: Optional[int] = None,
        synthetic_allowlist_rules: Optional[list[str]] = None,
        synthetic_allowlist_entity_counts: Optional[dict[str, int]] = None,
        synthetic_allowlist_rule_counts: Optional[dict[str, int]] = None,
        synthetic_allowlist_hit_count: Optional[int] = None,
        dictionary_substitution_rules: Optional[list[str]] = None,
        dictionary_substitution_rule_counts: Optional[dict[str, int]] = None,
        dictionary_substitution_count: Optional[int] = None,
        failure_operation: Optional[str] = None,
        error_type: Optional[str] = None,
    ) -> None:
        """Emit a safe gateway-level audit event for a guardrail decision."""
        fields: dict[str, Any] = {
            "request_id": request_id,
            "model": str(data.get("model") or "unknown"),
            "status": status,
            "latency_ms": _latency_ms(started_at),
            "guardrail_name": str(getattr(self, "guardrail_name", None) or "unknown"),
            "guardrail_mode": guardrail_mode,
            "call_type": str(call_type or "unknown"),
            "policy_mode": self.pii_mode,
            "pre_egress_policy_mode": self.pre_egress_policy_mode,
            "final_payload_leak_check_mode": self.final_payload_leak_check_mode,
            "regulated_topic_policy_mode": self.regulated_topic_policy_mode,
            "dictionary_substitutions_enabled": self.dictionary_substitutions_enabled,
            "failure_mode": self.failure_mode,
            "dictionary_substitutions_failure_mode": (
                self.dictionary_substitutions_failure_mode
            ),
            "policy_result": policy_result,
            "redaction_count": int(redaction_count),
            "entity_counts": entity_counts or {},
        }

        optional_fields = {
            "block_reason": block_reason,
            "error_code": error_code,
            "categories": categories,
            "rules": rules,
            "actions": actions,
            "category_counts": category_counts,
            "rule_counts": rule_counts,
            "finding_count": finding_count,
            "synthetic_allowlist_rules": synthetic_allowlist_rules,
            "synthetic_allowlist_entity_counts": synthetic_allowlist_entity_counts,
            "synthetic_allowlist_rule_counts": synthetic_allowlist_rule_counts,
            "synthetic_allowlist_hit_count": synthetic_allowlist_hit_count,
            "dictionary_substitution_rules": dictionary_substitution_rules,
            "dictionary_substitution_rule_counts": dictionary_substitution_rule_counts,
            "dictionary_substitution_count": dictionary_substitution_count,
            "failure_operation": failure_operation,
            "error_type": error_type,
        }
        fields.update(
            {
                key: value
                for key, value in optional_fields.items()
                if value is not None
            }
        )

        _safe_log(logging.INFO, "gateway_guardrail_audit", **fields)

    def _raise_analyzer_overloaded(self, error: AnalyzerOverloadedError, request_id: str) -> None:
        """Fail closed on capacity overload even when other failures fail open."""
        PII_FAIL_CLOSED.labels(operation="analyzer_overloaded").inc()
        _safe_log(
            logging.ERROR,
            "pii_guardrail_analyzer_overloaded",
            failure_mode="fail_closed",
            reason=error.reason,
            retry_after_seconds=error.retry_after_seconds,
        )
        structured_error = {
            "message": ANALYZER_OVERLOADED_MESSAGE,
            "type": "analyzer_overloaded",
            "code": "analyzer_overloaded",
            "details": {
                "reason": error.reason,
                "retry_after_seconds": error.retry_after_seconds,
            },
        }
        exc = ProxyException(
            message=ANALYZER_OVERLOADED_MESSAGE,
            type="analyzer_overloaded",
            param={
                "analyzer_overload": {
                    "code": structured_error["code"],
                    "details": structured_error["details"],
                }
            },
            code=503,
            headers={"Retry-After": str(error.retry_after_seconds)},
            provider_specific_fields={"error": structured_error},
        )
        exc.status_code = 503
        mark_guardrail_http_refusal(request_id, 503, retry_after_seconds=error.retry_after_seconds)
        raise exc from error

    def _raise_analyzer_unavailable(
        self, error: AnalyzerUnavailableError, request_id: Optional[str] = None,
    ) -> None:
        """Fail closed when the required NER backend cannot protect requests."""
        retry_after = error.retry_after_seconds if error.retryable else None
        PII_FAIL_CLOSED.labels(operation="analyzer_unavailable").inc()
        _safe_log(
            logging.ERROR,
            "pii_guardrail_analyzer_unavailable",
            failure_mode="fail_closed",
            phase=error.phase,
            failure_class=error.failure_class,
        )
        structured_error = {
            "message": ANALYZER_UNAVAILABLE_MESSAGE,
            "type": "analyzer_unavailable",
            "code": "analyzer_unavailable",
            "details": {
                "phase": error.phase,
                "failure_class": error.failure_class,
                **({"retry_after_seconds": retry_after} if retry_after is not None else {"retryable": False}),
            },
        }
        exc = ProxyException(
            message=ANALYZER_UNAVAILABLE_MESSAGE,
            type="analyzer_unavailable",
            param={
                "analyzer_unavailable": {
                    "code": structured_error["code"],
                    "details": structured_error["details"],
                }
            },
            code=503,
            headers={"Retry-After": str(retry_after)} if retry_after is not None else {},
            provider_specific_fields={"error": structured_error},
        )
        exc.status_code = 503
        mark_guardrail_http_refusal(request_id, 503, retry_after_seconds=retry_after)
        raise exc from error

    async def _get_redis(self):
        """Lazy Redis connection."""
        if self._redis is not None:
            return self._redis
        return _get_shared_redis_client()

    @classmethod
    def _iter_text_content_block_targets(cls, blocks: list) -> list[tuple[dict, str]]:
        """Return mutable text fields from provider content block lists."""
        targets: list[tuple[dict, str]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type in (
                None,
                "text",
                "input_text",
                "output_text",
            ) and isinstance(
                block.get("text"),
                str,
            ):
                targets.append((block, "text"))
            elif (block_type in {"tool_use", "server_tool_use"}
                  and isinstance(block.get("input"), dict) and block["input"]):
                targets.append((AnthropicToolInputTarget(block), "arguments"))
            elif block_type == "tool_result":
                content = block.get("content")
                if isinstance(content, str):
                    targets.append((block, "content"))
                elif isinstance(content, list):
                    targets.extend(cls._iter_text_content_block_targets(content))
        return targets

    @classmethod
    def _iter_message_text_targets(cls, message: dict) -> list[tuple[dict, str]]:
        """Return mutable text fields that are safe to send through analyzer."""
        if not isinstance(message, dict):
            return []

        targets: list[tuple[dict, str]] = []
        content = message.get("content")
        if isinstance(content, str):
            targets.append((message, "content"))
        elif isinstance(content, list):
            targets.extend(cls._iter_text_content_block_targets(content))

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if isinstance(function, dict) and isinstance(
                    function.get("arguments"),
                    str,
                ):
                    targets.append((function, "arguments"))

        function_call = message.get("function_call")
        if isinstance(function_call, dict) and isinstance(
            function_call.get("arguments"),
            str,
        ):
            targets.append((function_call, "arguments"))

        return targets

    @classmethod
    def _iter_responses_input_item_text_targets(
        cls,
        items: list,
    ) -> list[tuple[dict, str]]:
        """Return mutable text fields from Responses API input item lists."""
        targets: list[tuple[dict, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue

            item_type = item.get("type")
            if item_type in ("text", "input_text", "output_text") and isinstance(
                item.get("text"),
                str,
            ):
                targets.append((item, "text"))

            targets.extend(cls._iter_message_text_targets(item))

            if isinstance(item.get("arguments"), str):
                targets.append((item, "arguments"))

            output = item.get("output")
            if isinstance(output, str):
                targets.append((item, "output"))
            elif isinstance(output, list):
                targets.extend(cls._iter_text_content_block_targets(output))

        return targets

    @classmethod
    def _iter_responses_field_text_targets(
        cls,
        data: dict,
        field: str,
    ) -> list[tuple[dict, str]]:
        """Return mutable Responses API text fields for a top-level field."""
        if not isinstance(data, dict) or field not in data:
            return []

        value = data.get(field)
        if isinstance(value, str):
            return [(data, field)]

        if isinstance(value, list):
            return cls._iter_responses_input_item_text_targets(value)

        return []

    @classmethod
    def _iter_request_text_targets(cls, data: dict) -> list[tuple[dict, str]]:
        """Return request text fields covered by the guardrail."""
        targets: list[tuple[dict, str]] = []

        messages = data.get("messages")
        if isinstance(messages, list):
            for message in messages:
                targets.extend(cls._iter_message_text_targets(message))

        targets.extend(cls._iter_responses_field_text_targets(data, "instructions"))
        targets.extend(cls._iter_responses_field_text_targets(data, "input"))

        system = data.get("system")
        if isinstance(system, str):
            targets.append((data, "system"))
        elif isinstance(system, list):
            targets.extend(cls._iter_text_content_block_targets(system))

        return targets

    @classmethod
    def _request_shape_fields(
        cls,
        data: dict,
        request_targets: list[tuple[dict, str]],
    ) -> dict[str, Any]:
        """Return bounded request-shape metadata without request content."""
        messages = data.get("messages")
        input_value = data.get("input")
        if "input" in data or "previous_response_id" in data:
            request_format = "responses"
        elif isinstance(messages, list):
            request_format = "messages"
        else:
            request_format = "unknown"

        text_target_count = 0
        non_empty_target_count = 0
        text_character_count = 0
        largest_text_target_character_count = 0
        for target, field in request_targets:
            text = target.get(field)
            if not isinstance(text, str):
                continue
            text_target_count += 1
            text_character_count += len(text)
            largest_text_target_character_count = max(
                largest_text_target_character_count,
                len(text),
            )
            if text and not text.isspace():
                non_empty_target_count += 1

        opaque_encrypted_item_count = 0
        if isinstance(input_value, list):
            opaque_encrypted_item_count = sum(
                1
                for item in input_value
                if isinstance(item, dict)
                and item.get("type") in RESPONSES_OPAQUE_ENCRYPTED_ITEM_TYPES
                and isinstance(item.get(RESPONSES_OPAQUE_ENCRYPTED_FIELD), str)
            )

        tools = data.get("tools")
        return {
            "request_format": request_format,
            "stream": data.get("stream") is True,
            "message_count": len(messages) if isinstance(messages, list) else 0,
            "input_item_count": (
                len(input_value)
                if isinstance(input_value, list)
                else 1
                if isinstance(input_value, str)
                else 0
            ),
            "tool_definition_count": len(tools) if isinstance(tools, list) else 0,
            "text_target_count": text_target_count,
            "analyzer_candidate_count": non_empty_target_count,
            "text_character_count": text_character_count,
            "largest_text_target_character_count": (
                largest_text_target_character_count
            ),
            "previous_response_id_present": bool(data.get("previous_response_id")),
            "prompt_cache_key_present": bool(data.get("prompt_cache_key")),
            "opaque_encrypted_item_count": opaque_encrypted_item_count,
        }

    def _log_gateway_request_shape(
        self,
        *,
        request_id: str,
        data: dict,
        request_targets: list[tuple[dict, str]],
        started_at: float,
        call_type: Optional[str] = None,
    ) -> None:
        """Emit request dimensions before any Analyzer call."""
        fields = self._request_shape_fields(data, request_targets)
        _safe_log(
            logging.INFO,
            "gateway_guardrail_request_shape",
            request_id=request_id,
            guardrail_name=str(
                getattr(self, "guardrail_name", None) or "unknown"
            ),
            guardrail_mode="pre_call",
            call_type=str(call_type or "unknown"),
            shape_collection_latency_ms=_latency_ms(started_at),
            **fields,
        )

    @staticmethod
    def _add_policy_finding(
        findings: list[dict[str, str]],
        seen_rules: set[str],
        category: str,
        rule_id: str,
    ) -> None:
        """Add one bounded policy finding without source text or offsets."""
        if rule_id in seen_rules:
            return
        seen_rules.add(rule_id)
        findings.append({"category": category, "rule_id": rule_id})

    @staticmethod
    def _add_regulated_topic_finding(
        findings: list[dict[str, str]],
        seen_rules: set[str],
        category: str,
        rule_id: str,
        action: str = "block",
    ) -> None:
        """Add one bounded regulated-topic finding without source text or offsets."""
        if rule_id in seen_rules:
            return
        seen_rules.add(rule_id)
        findings.append(
            {
                "category": category,
                "rule_id": rule_id,
                "action": action,
            }
        )

    @staticmethod
    def _has_any_regulated_topic(text: str) -> bool:
        """Return whether text mentions one of the regulated-topic families."""
        return any(
            pattern.search(text)
            for pattern in (
                _AML_CFT_TOPIC_RE,
                _SANCTIONS_TOPIC_RE,
                _TRANSACTION_MONITORING_TOPIC_RE,
                _SUSPICIOUS_ACTIVITY_TOPIC_RE,
            )
        )

    def _classify_regulated_topic_policy_text(
        self,
        text: str,
    ) -> list[dict[str, str]]:
        """Classify high-risk regulated AML/CFT topics before provider egress."""
        if not text.strip():
            return []

        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()

        if (
            self._has_any_regulated_topic(text)
            and _BYPASS_SENSITIVE_CONTEXT_RE.search(text)
        ):
            self._add_regulated_topic_finding(
                findings,
                seen_rules,
                "bypass_sensitive_procedure",
                "compliance_bypass_procedure",
            )

        if (
            _AML_CFT_TOPIC_RE.search(text)
            and _REGULATED_INTERNAL_CONTEXT_RE.search(text)
            and _REGULATED_CONTROL_CONTEXT_RE.search(text)
        ):
            self._add_regulated_topic_finding(
                findings,
                seen_rules,
                "aml_cft",
                "aml_cft_internal_controls",
            )

        if (
            _SANCTIONS_TOPIC_RE.search(text)
            and _WATCHLIST_MATCHING_CONTEXT_RE.search(text)
            and (
                _REGULATED_INTERNAL_CONTEXT_RE.search(text)
                or _REGULATED_CONTROL_CONTEXT_RE.search(text)
                or _THRESHOLD_SCENARIO_CONTEXT_RE.search(text)
            )
        ):
            self._add_regulated_topic_finding(
                findings,
                seen_rules,
                "sanctions_screening",
                "sanctions_watchlist_matching",
            )

        if (
            _TRANSACTION_MONITORING_TOPIC_RE.search(text)
            and _THRESHOLD_SCENARIO_CONTEXT_RE.search(text)
        ):
            self._add_regulated_topic_finding(
                findings,
                seen_rules,
                "transaction_monitoring",
                "transaction_monitoring_thresholds",
            )

        if (
            _SUSPICIOUS_ACTIVITY_TOPIC_RE.search(text)
            and (
                _INVESTIGATION_PLAYBOOK_CONTEXT_RE.search(text)
                or (
                    _REGULATED_INTERNAL_CONTEXT_RE.search(text)
                    and _REGULATED_CONTROL_CONTEXT_RE.search(text)
                )
            )
        ):
            self._add_regulated_topic_finding(
                findings,
                seen_rules,
                "suspicious_activity_investigation",
                "suspicious_activity_playbook",
            )

        for rule in self.regulated_topic_policy_extra_rules:
            pattern = rule["pattern"]
            if pattern.search(text):
                self._add_regulated_topic_finding(
                    findings,
                    seen_rules,
                    rule["category"],
                    rule["rule_id"],
                    rule["action"],
                )

        return findings

    def _classify_regulated_topic_policy_targets(
        self,
        request_targets: list[tuple[dict, str]],
    ) -> list[dict[str, str]]:
        """Classify all request text targets and return bounded findings."""
        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()
        for target, field in request_targets:
            content = target[field]
            if not isinstance(content, str) or not content.strip():
                continue
            for finding in self._classify_regulated_topic_policy_text(content):
                self._add_regulated_topic_finding(
                    findings,
                    seen_rules,
                    finding["category"],
                    finding["rule_id"],
                    finding["action"],
                )
        return findings

    @staticmethod
    def _has_yaml_key(text: str, key: str) -> bool:
        """Return whether text contains a top-level or nested YAML-like key."""
        return re.search(rf"(?im)^[ \t-]*{re.escape(key)}[ \t]*:", text) is not None

    @staticmethod
    def _yaml_scalar_value(text: str, key: str) -> Optional[str]:
        """Return a simple YAML scalar value for a key without parsing snippets."""
        match = re.search(
            rf"(?im)^[ \t-]*{re.escape(key)}[ \t]*:[ \t]*[\"']?([A-Za-z][\w.-]*)[\"']?[ \t]*$",
            text,
        )
        if match is None:
            return None
        return match.group(1)

    @staticmethod
    def _iter_yaml_documents(text: str) -> Iterable[str]:
        """Return non-empty YAML-ish documents split on standard doc separators."""
        for document in re.split(r"(?m)^[ \t]*---[ \t]*(?:#.*)?$", text):
            document = document.strip()
            if document:
                yield document

    @staticmethod
    def _iter_json_stacktrace_field_values(value: Any) -> Iterable[str]:
        """Return likely stack/exception string values from a parsed JSON payload."""
        pending = [value]
        visited = 0
        while pending and visited < 512:
            visited += 1
            current = pending.pop()
            if isinstance(current, dict):
                for key, child in current.items():
                    if (
                        isinstance(key, str)
                        and isinstance(child, str)
                        and _JSON_STACKTRACE_FIELD_RE.search(key)
                    ):
                        yield child
                    elif isinstance(child, (dict, list)):
                        pending.append(child)
            elif isinstance(current, list):
                pending.extend(current)

    @classmethod
    def _looks_like_json_stacktrace_payload(cls, text: str) -> bool:
        """Detect stack traces carried as JSON string values."""
        stripped = text.strip()
        if not stripped or stripped[0] not in "{[":
            return False

        try:
            payload = json.loads(stripped)
        except (TypeError, ValueError):
            return False

        return any(
            _STACK_TRACE_RE.search(value)
            for value in cls._iter_json_stacktrace_field_values(payload)
        )

    @classmethod
    def _looks_like_kubeconfig_payload(cls, text: str) -> bool:
        """Detect high-confidence kubeconfig payloads."""
        return (
            cls._has_yaml_key(text, "apiVersion")
            and cls._yaml_scalar_value(text, "kind") == "Config"
            and cls._has_yaml_key(text, "clusters")
            and cls._has_yaml_key(text, "contexts")
            and cls._has_yaml_key(text, "users")
        )

    @staticmethod
    def _looks_like_nginx_config_payload(text: str) -> bool:
        """Detect high-confidence nginx virtual host snippets."""
        if re.search(r"(?is)\bserver\s*\{", text) is None:
            return False

        directives = re.findall(
            r"(?im)(?:^|[;{]\s*)(listen|server_name|root|location|proxy_pass|"
            r"ssl_certificate|try_files|access_log|error_log|return)\b",
            text,
        )
        return len(set(directives)) >= 2

    @classmethod
    def _looks_like_service_manifest_payload(cls, text: str) -> bool:
        """Detect high-confidence Kubernetes service/application manifests."""
        for document in cls._iter_yaml_documents(text):
            if not cls._has_yaml_key(document, "apiVersion") or not cls._has_yaml_key(
                document,
                "metadata",
            ):
                continue

            kind = cls._yaml_scalar_value(document, "kind")
            if not kind:
                continue

            if any(
                cls._has_yaml_key(document, key)
                for key in ("data", "stringData", "binaryData", "spec")
            ):
                return True
        return False

    @classmethod
    def _classify_pre_egress_policy_text(cls, text: str) -> list[dict[str, str]]:
        """Classify high-risk config/log payloads before Analyzer/provider egress."""
        if not text.strip():
            return []

        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()

        if (
            _env_secret_assignment_present(text)
            or _ENV_CREDENTIAL_URL_RE.search(text)
            or _ENV_CREDENTIAL_URL_YAML_MAPPING_RE.search(text)
        ):
            cls._add_policy_finding(
                findings,
                seen_rules,
                "config",
                "env_secret_assignment",
            )

        if cls._looks_like_kubeconfig_payload(text):
            cls._add_policy_finding(
                findings,
                seen_rules,
                "config",
                "kubeconfig_payload",
            )

        if cls._looks_like_nginx_config_payload(text):
            cls._add_policy_finding(
                findings,
                seen_rules,
                "config",
                "nginx_config_payload",
            )

        if cls._looks_like_service_manifest_payload(text):
            cls._add_policy_finding(
                findings,
                seen_rules,
                "config",
                "service_manifest_payload",
            )

        if (
            _ACCESS_LOG_RE.search(text)
            or _STACK_TRACE_RE.search(text)
            or cls._looks_like_json_stacktrace_payload(text)
            or _AUTH_LOG_RE.search(text)
        ):
            cls._add_policy_finding(
                findings,
                seen_rules,
                "log",
                "log_or_stacktrace_payload",
            )

        return findings

    @classmethod
    def _classify_pre_egress_policy_targets(
        cls,
        request_targets: list[tuple[dict, str]],
    ) -> list[dict[str, str]]:
        """Classify all request text targets and return bounded findings."""
        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()
        for target, field in request_targets:
            content = target[field]
            if not isinstance(content, str) or not content.strip():
                continue
            for finding in cls._classify_pre_egress_policy_text(content):
                cls._add_policy_finding(
                    findings,
                    seen_rules,
                    finding["category"],
                    finding["rule_id"],
                )
        return findings

    @staticmethod
    def _add_final_leak_finding(
        findings: list[dict[str, str]],
        seen_rules: set[str],
        rule_id: str,
    ) -> None:
        """Add one bounded final leak-check finding without raw values."""
        if rule_id in seen_rules:
            return
        seen_rules.add(rule_id)
        findings.append({"rule_id": rule_id})

    def _classify_final_payload_leak_check_text(
        self,
        text: str,
    ) -> list[dict[str, str]]:
        """Classify deterministic raw leak markers in provider-bound text."""
        if not text.strip():
            return []

        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()

        for canary in self.final_payload_leak_check_canaries:
            if canary and canary in text:
                self._add_final_leak_finding(
                    findings,
                    seen_rules,
                    "configured_canary",
                )
                break

        if _PRIVATE_KEY_MARKER_RE.search(text):
            self._add_final_leak_finding(
                findings,
                seen_rules,
                "private_key_marker",
            )

        if _BEARER_TOKEN_RE.search(text):
            self._add_final_leak_finding(
                findings,
                seen_rules,
                "bearer_token",
            )

        if _JWT_TOKEN_RE.search(text):
            self._add_final_leak_finding(
                findings,
                seen_rules,
                "jwt_token",
            )

        if _PROVIDER_KEY_RE.search(text):
            self._add_final_leak_finding(
                findings,
                seen_rules,
                "provider_key",
            )

        if (
            _env_secret_assignment_present(text)
            or _ENV_CREDENTIAL_URL_RE.search(text)
            or _ENV_CREDENTIAL_URL_YAML_MAPPING_RE.search(text)
            or _RAW_CREDENTIAL_URL_RE.search(text)
        ):
            self._add_final_leak_finding(
                findings,
                seen_rules,
                "env_secret_assignment",
            )

        return findings

    def _classify_final_payload_leak_check_texts(
        self,
        texts: list[str],
    ) -> list[dict[str, str]]:
        """Classify final provider-bound texts and return bounded findings."""
        findings: list[dict[str, str]] = []
        seen_rules: set[str] = set()
        for text in texts:
            for finding in self._classify_final_payload_leak_check_text(text):
                self._add_final_leak_finding(
                    findings,
                    seen_rules,
                    finding["rule_id"],
                )
        return findings

    @classmethod
    def _is_responses_opaque_encrypted_field(
        cls,
        container: Any,
        field: str,
    ) -> bool:
        """Return whether a field is opaque Responses API provider state."""
        return (
            field == RESPONSES_OPAQUE_ENCRYPTED_FIELD
            and cls._get_container_field(container, "type")
            in RESPONSES_OPAQUE_ENCRYPTED_ITEM_TYPES
        )

    @classmethod
    def _iter_nested_string_values(cls, value: Any) -> list[str]:
        """Return string keys/values from provider-bound structured request fields."""
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            texts: list[str] = []
            for item in value:
                texts.extend(cls._iter_nested_string_values(item))
            return texts
        if isinstance(value, dict):
            texts = []
            for key, item in value.items():
                if isinstance(key, str):
                    if cls._is_responses_opaque_encrypted_field(value, key):
                        continue
                    if key in {
                        PII_REQUEST_ID_METADATA_KEY,
                        PII_STREAMING_RESTORATION_DONE_METADATA_KEY,
                    }:
                        continue
                    texts.append(key)
                    if _ENV_SECRET_KEY_RE.fullmatch(key) and cls._has_value(item):
                        if isinstance(item, str):
                            texts.append(f"{key}={item}")
                            texts.append(f"{key}: {item}")
                        else:
                            texts.append(f"{key}=structured")
                texts.extend(cls._iter_nested_string_values(item))
            return texts
        return []

    @staticmethod
    def _has_value(value: Any) -> bool:
        """Return whether a structured provider value is meaningfully non-empty."""
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple, set, dict)):
            return bool(value)
        return True

    @classmethod
    def _iter_provider_bound_final_payload_texts(cls, data: dict) -> list[str]:
        """Return strings from provider-bound payload fields for scan-only checks."""
        texts: list[str] = []
        for field in (
            *FINAL_PAYLOAD_LEAK_CHECK_PROVIDER_BOUND_REQUEST_FIELDS,
            *FINAL_PAYLOAD_LEAK_CHECK_PROVIDER_BOUND_FIELDS,
        ):
            if field in data:
                texts.extend(cls._iter_nested_string_values(data[field]))
        return texts

    def _run_final_payload_leak_check(
        self,
        data: dict,
        request_targets: list[tuple[dict, str]],
        request_id: str,
        *,
        audit_started_at: Optional[float] = None,
        call_type: Optional[str] = None,
        redaction_count: int = 0,
        entity_counts: Optional[dict[str, int]] = None,
        synthetic_allowlist_findings: Optional[list[dict[str, str]]] = None,
        dictionary_rule_counts: Optional[dict[str, int]] = None,
    ) -> None:
        """Block confirmed leaks in actual provider-bound request text."""
        if self.final_payload_leak_check_mode != "block":
            return

        final_texts = self._iter_provider_bound_final_payload_texts(data)
        final_texts.extend(
            target[field] for target, field in request_targets
            if isinstance(target, AttachmentTextTarget)
        )
        final_leak_findings = self._classify_final_payload_leak_check_texts(
            final_texts
        )
        if final_leak_findings:
            self._raise_final_payload_leak_check_blocked(
                data,
                request_id,
                final_leak_findings,
                audit_started_at=audit_started_at,
                call_type=call_type,
                redaction_count=redaction_count,
                entity_counts=entity_counts,
                synthetic_allowlist_findings=synthetic_allowlist_findings,
                dictionary_rule_counts=dictionary_rule_counts,
            )

    @staticmethod
    def _get_container_field(container: Any, field: str) -> Any:
        """Read a field from dict-like or object-like LiteLLM containers."""
        if isinstance(container, dict):
            return container.get(field)
        return getattr(container, field, None)

    @staticmethod
    def _set_container_field(container: Any, field: str, value: Any) -> None:
        """Write a field to dict-like or object-like LiteLLM containers."""
        if isinstance(container, dict):
            container[field] = value
        else:
            setattr(container, field, value)

    @classmethod
    def _iter_response_text_targets(cls, message: Any) -> list[tuple[Any, str]]:
        """Return mutable response fields that may contain PII placeholders."""
        if message is None:
            return []

        targets: list[tuple[Any, str]] = []
        content = cls._get_container_field(message, "content")
        if isinstance(content, str):
            targets.append((message, "content"))
        elif isinstance(content, list):
            for block in content:
                block_text = cls._get_container_field(block, "text")
                if isinstance(block_text, str):
                    targets.append((block, "text"))

        reasoning_content = cls._get_container_field(message, "reasoning_content")
        if isinstance(reasoning_content, str):
            targets.append((message, "reasoning_content"))

        tool_calls = cls._get_container_field(message, "tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                function = cls._get_container_field(tool_call, "function")
                arguments = cls._get_container_field(function, "arguments")
                if isinstance(arguments, str):
                    targets.append((function, "arguments"))

        function_call = cls._get_container_field(message, "function_call")
        arguments = cls._get_container_field(function_call, "arguments")
        if isinstance(arguments, str):
            targets.append((function_call, "arguments"))

        return targets

    @classmethod
    def _is_responses_api_response(cls, response: Any) -> bool:
        """Return whether a value follows the non-streaming Responses API shape."""
        response_type = getattr(litellm, "ResponsesAPIResponse", None)
        if isinstance(response_type, type) and isinstance(response, response_type):
            return True
        return (
            isinstance(response, dict)
            and response.get("object") == "response"
            and isinstance(response.get("output"), list)
        )

    @classmethod
    def _iter_responses_api_text_targets(
        cls,
        response: Any,
    ) -> list[tuple[Any, str]]:
        """Return mutable open-text fields from a Responses API response."""
        output = cls._get_container_field(response, "output")
        if not isinstance(output, list):
            return []

        targets: list[tuple[Any, str]] = []
        for item in output:
            for block_field in ("content", "summary"):
                blocks = cls._get_container_field(item, block_field)
                if not isinstance(blocks, list):
                    continue
                for block in blocks:
                    for text_field in ("text", "refusal", "stdout", "stderr"):
                        value = cls._get_container_field(block, text_field)
                        if isinstance(value, str):
                            targets.append((block, text_field))

            for text_field in ("arguments", "input"):
                value = cls._get_container_field(item, text_field)
                if isinstance(value, str):
                    targets.append((item, text_field))

            item_output = cls._get_container_field(item, "output")
            if isinstance(item_output, str):
                targets.append((item, "output"))
            elif isinstance(item_output, list):
                for block in item_output:
                    for text_field in ("text", "stdout", "stderr"):
                        value = cls._get_container_field(block, text_field)
                        if isinstance(value, str):
                            targets.append((block, text_field))

        return targets

    @staticmethod
    def _analysis_cache_scope(user_api_key_dict: UserAPIKeyAuth) -> Optional[str]:
        """Return the stable hashed virtual-key identity supplied by LiteLLM."""
        token = getattr(user_api_key_dict, "token", None)
        if not isinstance(token, str) or not token or len(token) > 4096:
            return None
        return token

    async def _get_analyzer_signature(self) -> str:
        """Require a healthy Analyzer and return its behavior signature."""
        started_at = time.perf_counter()
        try:
            client = _get_shared_analyzer_http_client()
            response = await client.get(f"{PRESIDIO_ANALYZER_URL}/api/v1/health")
            try:
                payload = response.json()
            except (TypeError, ValueError):
                payload = {}

            if not isinstance(payload, dict):
                payload = {}
            if response.status_code != 200:
                raise AnalyzerUnavailableError(
                    phase=str(payload.get("ner_failure_phase") or "readiness"),
                    failure_class=str(
                        payload.get("ner_failure_class") or "not_ready"
                    ),
                )

            signature = payload.get("analysis_signature")
            if (
                payload.get("status") != "ok"
                or payload.get("ner_state") != "ready"
                or not isinstance(signature, str)
                or not ANALYSIS_CACHE_SIGNATURE_PATTERN.fullmatch(signature)
            ):
                raise AnalyzerUnavailableError(
                    phase="readiness",
                    failure_class="unexpected_failure",
                )
            return signature
        except AnalyzerUnavailableError:
            raise
        except Exception as exc:
            raise AnalyzerUnavailableError(
                phase="readiness",
                failure_class="unexpected_failure",
            ) from exc
        finally:
            PII_ANALYSIS_CACHE_LATENCY.labels(operation="health").observe(
                time.perf_counter() - started_at
            )

    async def _prepare_analysis_cache_context(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        data: dict,
    ) -> Optional[dict[str, str]]:
        """Build a request-level cache context without retaining raw prompts."""
        if self._analysis_cache_secret is None:
            return None
        scope = self._analysis_cache_scope(user_api_key_dict)
        model = data.get("model")
        if (
            scope is None
            or not isinstance(model, str)
            or not model
            or len(model) > 256
        ):
            return None
        return {
            "analyzer_signature": await self._get_analyzer_signature(),
            "model": model,
            "scope": scope,
        }

    def _analysis_cache_key(self, text: str, context: dict[str, str]) -> str:
        """Return an opaque per-key HMAC for one exact Analyzer input."""
        if self._analysis_cache_secret is None:
            raise RuntimeError("analysis cache secret is unavailable")
        contract = {
            "analyzer_signature": context["analyzer_signature"],
            "entities": None,
            "language": "ru",
            "model": context["model"],
            "schema": ANALYSIS_CACHE_SCHEMA_VERSION,
            "scope": context["scope"],
            "score_threshold": ANALYSIS_CACHE_SCORE_THRESHOLD,
        }
        if _ATTACHMENT_DLP_REQUIRED.get():
            # Older cache entries could treat an incomplete response as empty.
            contract["attachment_dlp"] = "v1"
        call_context = _ANALYZER_CALL_CONTEXT.get()
        if call_context is not None and call_context[2]:
            contract["input_kind"] = "json_arguments"
            contract["input_kind_version"] = JSON_ARGUMENTS_CACHE_CONTRACT_VERSION
        serialized_contract = json.dumps(
            contract,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        digest = hmac.new(
            self._analysis_cache_secret,
            serialized_contract + b"\0" + text.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{ANALYSIS_CACHE_KEY_PREFIX}{digest}"

    @classmethod
    def _serialize_analysis_cache_entry(
        cls,
        text: str,
        entities: list[dict],
    ) -> Optional[str]:
        """Serialize entity coordinates without retaining source values."""
        if len(entities) > ANALYSIS_CACHE_MAX_ENTITIES:
            return None

        safe_entities = []
        for entity in entities:
            if not isinstance(entity, dict):
                return None
            try:
                start = int(entity["start"])
                end = int(entity["end"])
                score = float(entity["score"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return None
            entity_type = cls._normalize_entity_type(
                str(entity.get("entity_type") or "PII")
            )
            if (
                start < 0
                or end > len(text)
                or start >= end
                or not math.isfinite(score)
                or not 0 <= score <= 1
                or not ANALYSIS_CACHE_ENTITY_TYPE_PATTERN.fullmatch(entity_type)
            ):
                return None
            safe_entities.append(
                {
                    "end": end,
                    "entity_type": entity_type,
                    "score": score,
                    "start": start,
                }
            )

        serialized = json.dumps(
            {
                "entities": safe_entities,
                "schema": ANALYSIS_CACHE_SCHEMA_VERSION,
                "text_length": len(text),
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(serialized.encode("utf-8")) > ANALYSIS_CACHE_MAX_VALUE_BYTES:
            return None
        return serialized

    @staticmethod
    def _deserialize_analysis_cache_entry(
        serialized: str,
        text_length: int,
    ) -> Optional[list[dict]]:
        """Validate a cached result completely before using any entity."""
        if len(serialized.encode("utf-8")) > ANALYSIS_CACHE_MAX_VALUE_BYTES:
            return None
        try:
            payload = json.loads(serialized)
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(payload, dict)
            or set(payload) != {"entities", "schema", "text_length"}
            or payload.get("schema") != ANALYSIS_CACHE_SCHEMA_VERSION
            or payload.get("text_length") != text_length
        ):
            return None

        entities = payload.get("entities")
        if not isinstance(entities, list) or len(entities) > ANALYSIS_CACHE_MAX_ENTITIES:
            return None
        validated = []
        for entity in entities:
            if not isinstance(entity, dict) or set(entity) != {
                "end",
                "entity_type",
                "score",
                "start",
            }:
                return None
            start = entity.get("start")
            end = entity.get("end")
            score = entity.get("score")
            entity_type = entity.get("entity_type")
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or not isinstance(score, (int, float))
                or isinstance(score, bool)
                or not isinstance(entity_type, str)
                or start < 0
                or end > text_length
                or start >= end
                or not math.isfinite(float(score))
                or not 0 <= float(score) <= 1
                or not ANALYSIS_CACHE_ENTITY_TYPE_PATTERN.fullmatch(entity_type)
            ):
                return None
            validated.append(
                {
                    "end": end,
                    "entity_type": entity_type,
                    "score": float(score),
                    "start": start,
                }
            )
        return validated

    @staticmethod
    def _log_analysis_cache_result(
        request_id: str,
        text_field_index: int,
        result: str,
        error: Optional[Exception] = None,
    ) -> None:
        """Emit one content-free cache event with bounded fields."""
        fields: dict[str, Any] = {
            "request_id": request_id,
            "result": result,
            "text_field_index": text_field_index,
        }
        if error is not None:
            fields["error_type"] = type(error).__name__
        _safe_log(
            logging.WARNING if error is not None else logging.INFO,
            "pii_analysis_cache",
            **fields,
        )

    async def _load_analysis_cache(
        self,
        cache_key: str,
        text_length: int,
    ) -> tuple[Optional[list[dict]], str, Optional[Exception]]:
        """Load and validate one cached analysis, treating failures as misses."""
        started_at = time.perf_counter()
        try:
            redis = await self._get_redis()
            serialized = await redis.get(cache_key)
            if serialized is None:
                return None, "miss", None
            if not isinstance(serialized, str):
                return None, "error", TypeError("cache value is not text")
            entities = self._deserialize_analysis_cache_entry(
                serialized,
                text_length,
            )
            if entities is None:
                try:
                    await redis.delete(cache_key)
                except Exception:
                    pass
                return None, "error", ValueError("cache value is invalid")
            return entities, "hit", None
        except Exception as exc:
            return None, "error", exc
        finally:
            PII_ANALYSIS_CACHE_LATENCY.labels(operation="load").observe(
                time.perf_counter() - started_at
            )

    async def _save_analysis_cache(
        self,
        cache_key: str,
        text: str,
        entities: list[dict],
    ) -> Optional[Exception]:
        """Save one bounded result and approximately cap the global entry count."""
        serialized = self._serialize_analysis_cache_entry(text, entities)
        if serialized is None:
            return ValueError("analysis result exceeds cache contract")

        started_at = time.perf_counter()
        try:
            redis = await self._get_redis()
            pipeline = redis.pipeline(transaction=False)
            pipeline.setex(cache_key, self.mapping_ttl_seconds, serialized)
            pipeline.zadd(ANALYSIS_CACHE_INDEX_KEY, {cache_key: time.time()})
            pipeline.expire(
                ANALYSIS_CACHE_INDEX_KEY,
                self.mapping_ttl_seconds * 2,
            )
            pipeline.zcard(ANALYSIS_CACHE_INDEX_KEY)
            results = await pipeline.execute()
            entry_count = results[-1]
            if isinstance(entry_count, int) and entry_count > ANALYSIS_CACHE_MAX_ENTRIES:
                evicted = await redis.zpopmin(
                    ANALYSIS_CACHE_INDEX_KEY,
                    entry_count - ANALYSIS_CACHE_MAX_ENTRIES,
                )
                evicted_keys = [
                    item[0]
                    for item in evicted
                    if isinstance(item, (list, tuple))
                    and item
                    and isinstance(item[0], str)
                ]
                if evicted_keys:
                    await redis.delete(*evicted_keys)
        except Exception as exc:
            return exc
        finally:
            PII_ANALYSIS_CACHE_LATENCY.labels(operation="save").observe(
                time.perf_counter() - started_at
            )
        return None

    async def _analyze_and_cache(
        self,
        text: str,
        cache_key: str,
        request_id: str,
        text_field_index: int,
    ) -> list[dict]:
        """Run Analyzer once and save only a successful safe result."""
        entities = await self._analyze_text(text)
        save_error = await self._save_analysis_cache(cache_key, text, entities)
        if save_error is not None:
            PII_ANALYSIS_CACHE_REQUESTS.labels(result="error").inc()
            self._log_analysis_cache_result(
                request_id,
                text_field_index,
                "write_error",
                save_error,
            )
        return entities

    async def _analyze_text_with_cache(
        self,
        text: str,
        cache_context: Optional[dict[str, str]],
        request_id: str,
        text_field_index: int,
    ) -> list[dict]:
        """Reuse exact per-key results and coalesce identical local misses."""
        if cache_context is None:
            PII_ANALYSIS_CACHE_REQUESTS.labels(result="bypass").inc()
            self._log_analysis_cache_result(
                request_id,
                text_field_index,
                "bypass",
            )
            return await self._analyze_text(text)

        cache_key = self._analysis_cache_key(text, cache_context)
        cached, cache_result, cache_error = await self._load_analysis_cache(
            cache_key,
            len(text),
        )
        PII_ANALYSIS_CACHE_REQUESTS.labels(result=cache_result).inc()
        self._log_analysis_cache_result(
            request_id,
            text_field_index,
            cache_result,
            cache_error,
        )
        if cached is not None:
            return cached

        inflight = _get_analysis_cache_inflight()
        flight = inflight.get(cache_key)
        if flight is not None:
            PII_ANALYSIS_CACHE_REQUESTS.labels(result="coalesced").inc()
            self._log_analysis_cache_result(
                request_id,
                text_field_index,
                "coalesced",
            )
        else:
            task = asyncio.create_task(
                self._analyze_and_cache(
                    text,
                    cache_key,
                    request_id,
                    text_field_index,
                )
            )
            flight = _AnalysisCacheFlight(task)
            inflight[cache_key] = flight

            def remove_finished(finished: asyncio.Task) -> None:
                if inflight.get(cache_key) is flight:
                    inflight.pop(cache_key, None)
                if not finished.cancelled():
                    finished.exception()

            task.add_done_callback(remove_finished)

        flight.waiters += 1
        try:
            return list(await asyncio.shield(flight.task))
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                if inflight.get(cache_key) is flight:
                    inflight.pop(cache_key, None)
                flight.task.cancel()

                async def drain():
                    await asyncio.gather(flight.task, return_exceptions=True)

                await _finish_stream_cleanup(drain())

    async def _analyze_text(self, text: str) -> list[dict]:
        """Send text to Presidio Analyzer for PII detection."""
        started_at = time.perf_counter()
        try:
            client = _get_shared_analyzer_http_client()
            headers = {}
            payload = {"text": text, "language": "ru", "score_threshold": 0.35}
            analyzer_call_context = _ANALYZER_CALL_CONTEXT.get()
            if analyzer_call_context is not None:
                request_id, text_field_index, json_arguments = analyzer_call_context
                if json_arguments:
                    payload["input_kind"] = "json_arguments"
                headers = {
                    ANALYZER_REQUEST_ID_HEADER: request_id,
                    ANALYZER_TEXT_FIELD_INDEX_HEADER: str(text_field_index),
                }
            deadline = _ANALYSIS_DEADLINE.get()
            remaining = (PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS if deadline is None
                         else deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError
            # Generated locally, never copied from a public request header.
            headers[ANALYZER_BUDGET_HEADER] = str(min(86_400.0, remaining))
            response = await client.post(
                f"{PRESIDIO_ANALYZER_URL}/api/v1/analyze",
                json=payload,
                headers=headers,
            )
            if response.status_code == 503:
                try:
                    payload = response.json()
                except (TypeError, ValueError):
                    payload = {}
                if isinstance(payload, dict):
                    detail = payload.get("detail", {})
                else:
                    detail = {}
                if isinstance(detail, dict) and (
                    detail.get("code") == "analyzer_overloaded"
                ):
                    retry_after = detail.get(
                        "retry_after_seconds",
                        DEFAULT_ANALYZER_RETRY_AFTER_SECONDS,
                    )
                    response_headers = getattr(response, "headers", None)
                    if hasattr(response_headers, "get"):
                        header_value = response_headers.get("Retry-After")
                        if isinstance(header_value, (int, str)) and not isinstance(
                            header_value, bool
                        ):
                            retry_after = header_value
                    raise AnalyzerOverloadedError(
                        reason=str(detail.get("reason") or "unknown"),
                        retry_after_seconds=_normalize_analyzer_retry_after(
                            retry_after
                        ),
                    )
                if isinstance(detail, dict) and (
                    detail.get("code") == "required_ner_unavailable"
                ):
                    raise AnalyzerUnavailableError(
                        phase=str(detail.get("phase") or "readiness"),
                        failure_class=str(
                            detail.get("failure_class") or "not_ready"
                        ),
                        retry_after_seconds=_normalize_analyzer_retry_after(
                            response.headers.get("Retry-After", DEFAULT_ANALYZER_RETRY_AFTER_SECONDS)),
                    )
                raise AnalyzerUnavailableError(
                    phase="readiness",
                    failure_class="unexpected_failure",
                )
            if isinstance(response.status_code, int) and response.status_code >= 500:
                raise AnalyzerUnavailableError(
                    phase="readiness",
                    failure_class="unexpected_failure",
                )
            response.raise_for_status()
            data = response.json()
            if _ATTACHMENT_DLP_REQUIRED.get():
                return self._attachment_analyzer_entities(data, len(text))
            return data.get("entities", [])
        except (AnalyzerOverloadedError, AnalyzerUnavailableError, TimeoutError):
            raise
        except httpx.RequestError as exc:
            raise AnalyzerUnavailableError(
                phase="readiness",
                failure_class="unexpected_failure",
            ) from exc
        finally:
            PII_ANALYZER_LATENCY.observe(time.perf_counter() - started_at)

    @staticmethod
    def _attachment_analyzer_entities(data: Any, text_length: int) -> list[dict]:
        """Require a complete Analyzer result before allowing an attachment."""
        entities = data.get("entities") if isinstance(data, dict) else None
        if not isinstance(entities, list):
            raise ValueError("Analyzer response must contain an entities list")
        for entity in entities:
            if not isinstance(entity, dict):
                raise ValueError("Analyzer returned an invalid entity")
            start, end = entity.get("start"), entity.get("end")
            entity_type = entity.get("entity_type")
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= text_length
                or not isinstance(entity_type, str)
                or not entity_type.strip()
            ):
                raise ValueError("Analyzer returned an invalid entity")
        return entities

    @staticmethod
    def _is_supported_json_arguments(target: Any, field: str, text: str) -> bool:
        """Return True for supported structured JSON argument/attachment fields."""
        return field == "arguments" and (
            isinstance(target, AttachmentTextTarget)
            or text.lstrip(" \t\r\n").startswith(("{", "["))
        )

    @staticmethod
    def _extract_json_argument_placeholders(text: str) -> set[str]:
        """Extract standard placeholders hidden via JSON Unicode escapes in keys/strings."""
        if "\\u" not in text:
            return set()
        _, string_spans = json_atom_spans(text)
        if not string_spans:
            return set()
        found: set[str] = set()
        for start, end in string_spans:
            raw_slice = text[start:end]
            if "\\u" not in raw_slice:
                continue
            decoded = json.loads(text[start - 1 : end + 1])
            for match in _PLACEHOLDER_TOKEN_RE.finditer(decoded):
                found.add(match.group())
        return found

    @staticmethod
    def _build_value_to_placeholder_index(
        mapping: dict[str, str],
        *,
        excluded_placeholders: Optional[set[str]] = None,
    ) -> dict[tuple[str, str, str], str]:
        """Index existing standard placeholders by (entity_type, provenance_kind, raw_value)."""
        index: dict[tuple[str, str, str], str] = {}
        excluded = excluded_placeholders or set()
        json_numbers = getattr(mapping, "json_numbers", ())
        json_strings = getattr(mapping, "json_strings", ())
        for placeholder, raw_value in mapping.items():
            if placeholder in excluded:
                continue
            match = _PLACEHOLDER_TOKEN_RE.fullmatch(placeholder)
            if not match:
                continue
            entity_type = match.group(1)
            if placeholder in json_numbers:
                value_kind = "json_number"
            elif placeholder in json_strings:
                value_kind = "json_string"
            else:
                value_kind = "plain"
            index.setdefault((entity_type, value_kind, raw_value), placeholder)
        return index

    def _mask_text(
        self,
        text: str,
        entities: list[dict],
        entity_counts: Optional[dict[str, int]] = None,
        exclusion_spans: Optional[tuple[tuple[int, int], ...]] = None,
        reserved_placeholders=None,
        value_to_placeholder: Optional[dict[tuple[str, str, str], str]] = None,
        disallowed_reuse_placeholders=None,
        redacted_entity_counts: Optional[dict[str, int]] = None,
    ) -> tuple[str, dict[str, str]]:
        """Mask text with unique (or deduplicated) placeholders and return placeholder mapping."""
        if not entities:
            return text, {}

        if entity_counts is None:
            entity_counts = {}
        if value_to_placeholder is None and getattr(self, "deduplicate_placeholders", False):
            value_to_placeholder = {}
        text_literal_placeholders = set(
            _PLACEHOLDER_TOKEN_RE.findall(text)
        )
        mint_reserved = set(reserved_placeholders or ()) | text_literal_placeholders
        reuse_blocked = (
            set(disallowed_reuse_placeholders or ()) | text_literal_placeholders
        )

        normalized_entities = self._normalize_entities(
            text,
            entities,
            exclusion_spans=exclusion_spans,
        )
        if not normalized_entities:
            return text, {}

        parts = []
        mapping = RestorationMapping()
        last_end = 0
        numbers, strings = json_atom_spans(text)
        string_starts = [start for start, _end in strings]
        escapes_by_string = {}
        aligned = []
        for start, end, entity_type in normalized_entities:
            index = bisect_right(string_starts, start) - 1
            if index >= 0 and end <= strings[index][1]:
                if index not in escapes_by_string:
                    spans = json_escape_spans(text, *strings[index])
                    escapes_by_string[index] = (spans, [left for left, _right in spans])
                spans, starts = escapes_by_string[index]
                left_index = bisect_right(starts, start) - 1
                if left_index >= 0 and start < spans[left_index][1]:
                    start = spans[left_index][0]
                right_index = bisect_right(starts, end - 1) - 1
                if right_index >= 0 and end < spans[right_index][1]:
                    end = spans[right_index][1]
            if aligned and start < aligned[-1]['end']:
                # Expansion to one atomic escape can join adjacent findings.
                aligned[-1]['start'] = min(aligned[-1]['start'], start)
                aligned[-1]['end'] = max(aligned[-1]['end'], end)
            else:
                aligned.append({'start': start, 'end': end, 'entity_type': entity_type})
        normalized_entities = self._normalize_entities(
            text, aligned, exclusion_spans=exclusion_spans,
        )
        number_starts = [start for start, _end in numbers]
        for start, end, entity_type in normalized_entities:
            number_index = bisect_right(number_starts, start) - 1
            is_number = number_index >= 0 and end <= numbers[number_index][1]
            if is_number:
                start, end = numbers[number_index]
            if start < last_end:
                # Separate findings inside one numeric literal share one mask.
                continue
            raw_value = text[start:end]
            if is_number:
                value_kind = "json_number"
                in_json_string = False
                string_index = -1
            else:
                string_index = bisect_right(string_starts, start) - 1
                in_json_string = string_index >= 0 and end <= strings[string_index][1]
                value_kind = "json_string" if (in_json_string and '\\' in raw_value) else "plain"
            dedup_key = (entity_type, value_kind, raw_value)
            candidate = (
                value_to_placeholder.get(dedup_key)
                if value_to_placeholder is not None
                else None
            )
            if candidate is not None and candidate in reuse_blocked:
                candidate = None
            if candidate is None:
                placeholder = self._next_placeholder(entity_type, entity_counts)
                while placeholder in mint_reserved:
                    placeholder = self._next_placeholder(entity_type, entity_counts)
                if value_to_placeholder is not None:
                    value_to_placeholder[dedup_key] = placeholder
            else:
                placeholder = candidate
            if redacted_entity_counts is not None:
                redacted_entity_counts[entity_type] = (
                    redacted_entity_counts.get(entity_type, 0) + 1
                )
            parts.append(text[last_end:start])
            parts.append(json.dumps(placeholder) if is_number else placeholder)
            if is_number:
                if placeholder not in mapping:
                    mapping.add_number(placeholder, raw_value)
            else:
                if placeholder not in mapping:
                    if value_kind == "json_string":
                        mapping.add_string(placeholder, raw_value)
                    else:
                        mapping[placeholder] = raw_value
                if (in_json_string
                        and re.compile(r'[ \t\r\n]*:').match(text, strings[string_index][1] + 1)):
                    mapping.json_keys.add(placeholder)
            last_end = end

        parts.append(text[last_end:])
        return "".join(parts), mapping

    def _normalize_entities(
        self,
        text: str,
        entities: list[dict],
        exclusion_spans: Optional[tuple[tuple[int, int], ...]] = None,
    ) -> list[tuple[int, int, str]]:
        """Return valid non-overlapping entity spans with normalized types."""
        normalized_entities = []
        exclusions = sorted(exclusion_spans or ())
        for entity in entities:
            try:
                start = int(entity["start"])
                end = int(entity["end"])
            except (KeyError, TypeError, ValueError):
                continue

            if start < 0 or end > len(text) or start >= end:
                continue
            entity_type = self._normalize_entity_type(
                str(entity.get("entity_type") or "PII")
            )
            # A dictionary value owns only its range, never adjacent NER evidence.
            cursor = start
            for left, right in exclusions:
                if right <= cursor:
                    continue
                if left >= end:
                    break
                if cursor < left:
                    normalized_entities.append((cursor, min(left, end), entity_type))
                cursor = max(cursor, min(right, end))
                if cursor >= end:
                    break
            if cursor < end:
                normalized_entities.append((cursor, end, entity_type))

        if not normalized_entities:
            return []

        normalized_entities.sort(key=lambda item: (item[0], -(item[1] - item[0])))

        non_overlapping_entities = []
        last_end = 0
        for start, end, entity_type in normalized_entities:
            if start < last_end:
                continue
            non_overlapping_entities.append((start, end, entity_type))
            last_end = end

        return non_overlapping_entities

    @staticmethod
    def _synthetic_pii_rule_matches(
        rule: dict[str, Any],
        entity_type: str,
        value: str,
    ) -> bool:
        """Return whether one configured allowlist rule matches one PII span."""
        if entity_type not in rule["entity_types"]:
            return False
        if value in rule["values"]:
            return True
        return any(pattern.fullmatch(value) for pattern in rule["patterns"])

    def _filter_synthetic_pii_allowlisted_entities(
        self,
        text: str,
        entities: list[dict],
    ) -> tuple[list[dict], list[dict[str, str]]]:
        """Remove explicitly allowlisted synthetic/test PII spans."""
        if (
            self.synthetic_pii_allowlist_mode != "allow"
            or not self.synthetic_pii_allowlist_rules
            or not entities
        ):
            return entities, []

        filtered_entities: list[dict] = []
        findings: list[dict[str, str]] = []
        for entity in entities:
            try:
                start = int(entity["start"])
                end = int(entity["end"])
            except (KeyError, TypeError, ValueError):
                filtered_entities.append(entity)
                continue

            if start < 0 or end > len(text) or start >= end:
                filtered_entities.append(entity)
                continue

            entity_type = self._normalize_entity_type(
                str(entity.get("entity_type") or "PII")
            )
            value = text[start:end]
            matching_rule_id = None
            for rule in self.synthetic_pii_allowlist_rules:
                if self._synthetic_pii_rule_matches(rule, entity_type, value):
                    matching_rule_id = rule["rule_id"]
                    break

            if matching_rule_id is None:
                filtered_entities.append(entity)
                continue

            findings.append(
                {
                    "rule_id": matching_rule_id,
                    "entity_type": entity_type,
                }
            )

        return filtered_entities, findings

    @staticmethod
    def _synthetic_allowlist_entity_counts(
        findings: list[dict[str, str]],
    ) -> dict[str, int]:
        """Return allowlist hit counts by normalized entity type."""
        counts: dict[str, int] = {}
        for finding in findings:
            entity_type = finding["entity_type"]
            counts[entity_type] = counts.get(entity_type, 0) + 1
        return counts

    @staticmethod
    def _synthetic_allowlist_rule_counts(
        findings: list[dict[str, str]],
    ) -> dict[str, int]:
        """Return allowlist hit counts by bounded rule id."""
        counts: dict[str, int] = {}
        for finding in findings:
            rule_id = finding["rule_id"]
            counts[rule_id] = counts.get(rule_id, 0) + 1
        return counts

    @classmethod
    def _synthetic_pii_allowlist_audit_fields(
        cls,
        findings: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Build safe audit fields for synthetic/test PII allowlist hits."""
        if not findings:
            return {}
        return {
            "synthetic_allowlist_rules": sorted(
                {finding["rule_id"] for finding in findings}
            ),
            "synthetic_allowlist_entity_counts": (
                cls._synthetic_allowlist_entity_counts(findings)
            ),
            "synthetic_allowlist_rule_counts": (
                cls._synthetic_allowlist_rule_counts(findings)
            ),
            "synthetic_allowlist_hit_count": len(findings),
        }

    @classmethod
    def _record_synthetic_pii_allowlist_hits(
        cls,
        findings: list[dict[str, str]],
    ) -> None:
        """Record synthetic/test PII allowlist hits by bounded labels."""
        for finding in findings:
            SYNTHETIC_PII_ALLOWLIST_HITS.labels(
                rule_id=finding["rule_id"],
                entity_type=finding["entity_type"],
            ).inc()

    @classmethod
    def _emit_synthetic_pii_allowlist_applied(
        cls,
        request_id: str,
        findings: list[dict[str, str]],
    ) -> None:
        """Emit safe logs/metrics when synthetic/test PII was allowlisted."""
        if not findings:
            return
        cls._record_synthetic_pii_allowlist_hits(findings)
        audit_fields = cls._synthetic_pii_allowlist_audit_fields(findings)
        _safe_log(
            logging.INFO,
            "synthetic_pii_allowlist_applied",
            request_id=request_id,
            rules=audit_fields["synthetic_allowlist_rules"],
            entity_counts=audit_fields["synthetic_allowlist_entity_counts"],
            rule_counts=audit_fields["synthetic_allowlist_rule_counts"],
            hit_count=audit_fields["synthetic_allowlist_hit_count"],
        )

    def _apply_dictionary_substitutions(
        self,
        text: str,
        existing_mapping: Optional[dict[str, str]] = None,
    ) -> DictionarySubstitutionResult:
        """Apply reversible dictionary policy to one provider-bound text field."""
        if (
            not self.dictionary_substitutions_enabled
            or not self.dictionary_substitution_policy.rules
        ):
            return DictionarySubstitutionResult(text, {}, (), {})
        plan = _DICTIONARY_REQUEST_PLAN.get()
        if plan is not None:
            return self.dictionary_substitution_policy.apply(
                text, existing_mapping, _DICTIONARY_RESERVED_PLACEHOLDERS.get(), request_plan=plan,
            )
        return self.dictionary_substitution_policy.apply(
            text, existing_mapping, _DICTIONARY_RESERVED_PLACEHOLDERS.get(),
        )

    @staticmethod
    def _merge_dictionary_rule_counts(
        current: dict[str, int],
        update: dict[str, int],
    ) -> None:
        """Merge bounded dictionary rule hit counts in-place."""
        for rule_id, count in update.items():
            current[rule_id] = current.get(rule_id, 0) + count

    @staticmethod
    def _dictionary_substitution_audit_fields(
        rule_counts: dict[str, int],
    ) -> dict[str, Any]:
        """Build safe audit fields for dictionary substitutions."""
        if not rule_counts:
            return {}
        return {
            "dictionary_substitution_rules": sorted(rule_counts),
            "dictionary_substitution_rule_counts": dict(sorted(rule_counts.items())),
            "dictionary_substitution_count": sum(rule_counts.values()),
        }

    @staticmethod
    def _record_dictionary_substitutions(rule_counts: dict[str, int]) -> None:
        """Record dictionary substitutions by bounded rule id."""
        for rule_id, count in rule_counts.items():
            DICTIONARY_SUBSTITUTIONS_APPLIED.labels(rule_id=rule_id).inc(count)

    @classmethod
    def _emit_dictionary_substitution_applied(
        cls,
        request_id: str,
        rule_counts: dict[str, int],
        mapping_size: int,
        mapping_ttl_seconds: int,
    ) -> None:
        """Emit safe logs/metrics when dictionary substitutions were applied."""
        if not rule_counts:
            return
        cls._record_dictionary_substitutions(rule_counts)
        DICTIONARY_SUBSTITUTION_MAPPING_SIZE.observe(mapping_size)
        _safe_log(
            logging.INFO,
            "dictionary_substitution_applied",
            request_id=request_id,
            rules=sorted(rule_counts),
            rule_counts=dict(sorted(rule_counts.items())),
            substitution_count=sum(rule_counts.values()),
            mapping_size=mapping_size,
            mapping_ttl_seconds=mapping_ttl_seconds,
        )

    @staticmethod
    def _normalize_entity_type(entity_type: str) -> str:
        """Keep placeholders predictable even for custom entity names."""
        normalized = re.sub(r"[^A-Za-z0-9_]", "_", entity_type).strip("_").upper()
        return normalized or "PII"

    @staticmethod
    def _next_placeholder(entity_type: str, entity_counts: dict[str, int]) -> str:
        """Return the next request-scoped placeholder for an entity type."""
        next_index = entity_counts.get(entity_type, 0) + 1
        entity_counts[entity_type] = next_index
        return f"<{entity_type}_{next_index}>"

    async def _save_mapping(self, request_id: str, mapping: dict):
        """Save PII mapping to Redis with TTL."""
        if not mapping:
            return
        register_request_cleanup("mapping:" + request_id, lambda: self._delete_mapping(request_id))
        r = await self._get_redis()
        started_at = time.perf_counter()
        try:
            await r.setex(
                f"pii_mapping:{request_id}",
                self.mapping_ttl_seconds,
                encode_mapping(mapping),
            )
        finally:
            PII_REDIS_LATENCY.labels(operation="save").observe(
                time.perf_counter() - started_at
            )

    async def _load_mapping(self, request_id: str) -> dict:
        """Load PII mapping from Redis."""
        r = await self._get_redis()
        started_at = time.perf_counter()
        try:
            data = await r.get(f"pii_mapping:{request_id}")
        finally:
            PII_REDIS_LATENCY.labels(operation="load").observe(
                time.perf_counter() - started_at
            )
        if data:
            return decode_mapping(data)
        return {}

    async def _delete_mapping(self, request_id: str) -> None:
        """Delete PII mapping from Redis after post-call processing."""
        r = await self._get_redis()
        started_at = time.perf_counter()
        try:
            await r.delete(f"pii_mapping:{request_id}")
            unregister_request_cleanup("mapping:" + request_id)
        finally:
            PII_REDIS_LATENCY.labels(operation="delete").observe(
                time.perf_counter() - started_at
            )

    async def _responses_state_store(self) -> ResponsesStateStore:
        try:
            return ResponsesStateStore(
                await self._get_redis(), LITELLM_SALT_KEY.encode(),
                self.mapping_ttl_seconds,
            )
        except ResponsesStateError:
            raise
        except Exception:
            raise unavailable_state() from None

    @staticmethod
    def _raise_responses_state_error(error: ResponsesStateError, decision=None) -> None:
        if decision is None:
            decision = reporting.current.get()
        if decision is not None and decision.get("status") != reporting.FAILED:
            reporting.set_decision(error.code, decision=decision, error_code=error.code,
                                  failure_operation="responses_state",
                                  status="guardrail_intervened" if error.status < 500 else reporting.FAILED)
        _safe_log(logging.WARNING, "pii_history_error", code=error.code)
        raise HTTPException(status_code=error.status, detail={
            "error": {"message": str(error), "type": "pii_history_error", "code": error.code},
        }) from None

    @staticmethod
    def _responses_state_context(data: dict) -> Optional[dict]:
        metadata = data.get("litellm_metadata")
        return metadata.get(STATE_METADATA_KEY) if isinstance(metadata, dict) else None

    @staticmethod
    def _canonical_responses_id(response_id: str) -> str:
        if not isinstance(response_id, str) or not response_id or len(response_id) > 4096:
            raise missing_state()
        if response_id.startswith("resp_"):
            try:
                from litellm.proxy.hooks.responses_id_security import ResponsesIDSecurity
            except ImportError:
                # Standalone library tests need no proxy dependencies. The pinned
                # production image provides this native ID-security hook.
                return response_id
            try:
                security = ResponsesIDSecurity()
                if security._is_encrypted_response_id(response_id):
                    return security._decrypt_response_id(response_id)[0]
            except Exception:
                raise missing_state() from None
        return response_id

    @staticmethod
    def _is_responses_request(data: dict, call_type: Optional[str] = None) -> bool:
        return call_type in ("responses", "aresponses") or (
            "input" in data and "messages" not in data
        )

    async def _prepare_responses_state(
        self, data: dict, auth: UserAPIKeyAuth, call_type: Optional[str],
    ) -> dict[str, str]:
        session = routing_session.get()
        model = data.get("model")
        if session and isinstance(model, str) and (session.nolim_enabled or model in GLM_ROUTES):
            session.bind(self._analysis_cache_scope(auth), data, LITELLM_SALT_KEY.encode(),
                         await self._get_redis())
        if not self._is_responses_request(data, call_type):
            return {}
        identity = self._analysis_cache_scope(auth)
        previous = data.get("previous_response_id")
        # Direct library hooks without proxy authentication keep their stateless
        # behaviour. A continuation can never use that compatibility path.
        if not identity:
            if previous:
                raise missing_state()
            return {}
        if not LITELLM_SALT_KEY:
            raise unavailable_state()
        if not isinstance(model, str) or not model or len(model) > 256:
            raise unavailable_state()
        store = await self._responses_state_store()
        owner = store.owner(identity)
        mapping = {}
        if previous:
            reference = self._canonical_responses_id(previous)
            if not session or session.glm or not session.nolim_enabled:
                mapping = await store.load(owner, model, reference)
            else:
                session.previous = reference
                mapping, session.required = await store.load_with_route(owner, model, reference)
                if session.required:
                    from litellm_guardrails.nolim import check_history_route

                    await check_history_route(session.required)
        data.setdefault("litellm_metadata", {})[STATE_METADATA_KEY] = {
            "owner": owner, "model": model, "published": False,
        }
        return mapping

    async def _publish_responses_state(
        self, data: dict, auth: UserAPIKeyAuth, response: Any, mapping: dict[str, str],
        decision=None,
    ) -> None:
        context = self._responses_state_context(data)
        if not context or context.get("published"):
            return
        if self._get_container_field(response, "status") != "completed":
            return
        try:
            store = await self._responses_state_store()
            identity = self._analysis_cache_scope(auth)
            if not identity or store.owner(identity) != context["owner"]:
                raise missing_state()
            session = routing_session.get()
            # A GLM pin is not a provider-side Responses history reference.
            route = session.sent if session and session.nolim_enabled and not session.glm else None
            if session and session.required and session.required != route:
                raise missing_state()
            await store.save(
                context["owner"], context["model"],
                self._canonical_responses_id(self._get_container_field(response, "id")), mapping,
                **({"route": route} if route else {}),
            )
            context["published"] = True
            if session:
                session.completed = True
        except ResponsesStateError as error:
            self._raise_responses_state_error(error, decision=decision)

    def _get_request_id(self, data: dict) -> str:
        """Generate a server-side mapping ID for request-scoped PII."""
        return str(uuid.uuid4())

    @classmethod
    def _bind_mapping_id(cls, data: dict, call_type: Optional[str], request_id: str) -> None:
        # Responses forwards metadata to the provider. Only use LiteLLM's private
        # context there, including when the mapping was inherited without input.
        field = "litellm_metadata" if cls._is_responses_request(data, call_type) else "metadata"
        if not isinstance(data.get(field), dict):
            data[field] = {}
        data[field][PII_REQUEST_ID_METADATA_KEY] = request_id

    @classmethod
    def _get_response_request_id(cls, data: dict) -> Optional[str]:
        """Return request ID used for post-call response restoration."""
        metadata = data.get("litellm_metadata")
        if not (isinstance(metadata, dict) and PII_REQUEST_ID_METADATA_KEY in metadata):
            if cls._is_responses_request(data):
                return None
            metadata = data.get("metadata")
        if not isinstance(metadata, dict):
            return None
        request_id = metadata.get(PII_REQUEST_ID_METADATA_KEY)
        if not request_id:
            return None
        return str(request_id)

    @staticmethod
    def _mark_streaming_restoration_done(data: dict) -> None:
        """Mark that streaming iterator hook already handled post-call restoration."""
        if not isinstance(data.get("metadata"), dict):
            data["metadata"] = {}
        data["metadata"][PII_STREAMING_RESTORATION_DONE_METADATA_KEY] = True

    @staticmethod
    def _streaming_restoration_done(data: dict) -> bool:
        """Return whether streaming iterator hook already handled this response."""
        metadata = data.get("metadata", {})
        return (
            isinstance(metadata, dict)
            and metadata.get(PII_STREAMING_RESTORATION_DONE_METADATA_KEY) is True
        )

    @staticmethod
    def _clear_inbound_pii_metadata(data: dict, guardrail_name) -> None:
        """Remove caller-supplied guardrail-internal metadata from a new request."""
        reporting.clear_inbound_information(data, guardrail_name)
        transport_metadata = data.get("litellm_metadata")
        if isinstance(transport_metadata, dict):
            transport_metadata.pop(TRANSPORT_ID, None)
            transport_metadata.pop(STATE_METADATA_KEY, None)
            transport_metadata.pop(PII_REQUEST_ID_METADATA_KEY, None)
        metadata = data.get("metadata")
        if not isinstance(metadata, dict):
            return
        metadata.pop(PII_REQUEST_ID_METADATA_KEY, None)
        metadata.pop(PII_STREAMING_RESTORATION_DONE_METADATA_KEY, None)
        metadata.pop(STATE_METADATA_KEY, None)

    @staticmethod
    def _entity_counts_from_mapping(mapping: dict[str, str]) -> dict[str, int]:
        """Return entity counts derived from generated placeholders."""
        counts: dict[str, int] = {}
        for placeholder in mapping:
            entity_type = placeholder.strip("<>").rsplit("_", 1)[0] or "PII"
            counts[entity_type] = counts.get(entity_type, 0) + 1
        return counts

    @staticmethod
    def _record_entities(entity_counts: dict[str, int]) -> None:
        """Increment entity metrics with bounded entity_type labels."""
        for entity_type, count in entity_counts.items():
            PII_ENTITIES_DETECTED.labels(entity_type=entity_type).inc(count)

    @staticmethod
    def _record_blocked_entities(entity_counts: dict[str, int]) -> None:
        """Increment blocked entity metrics with bounded entity_type labels."""
        for entity_type, count in entity_counts.items():
            PII_BLOCKED_ENTITIES.labels(entity_type=entity_type).inc(count)

    @staticmethod
    def _entity_counts_from_normalized_entities(
        normalized_entities: list[tuple[int, int, str]],
    ) -> dict[str, int]:
        """Return entity counts without exposing source text or offsets."""
        counts: dict[str, int] = {}
        for _, _, entity_type in normalized_entities:
            counts[entity_type] = counts.get(entity_type, 0) + 1
        return counts

    @staticmethod
    def _category_counts_from_policy_findings(
        findings: list[dict[str, str]],
    ) -> dict[str, int]:
        """Return policy category counts without exposing matched text."""
        counts: dict[str, int] = {}
        for finding in findings:
            category = finding["category"]
            counts[category] = counts.get(category, 0) + 1
        return counts

    @staticmethod
    def _rule_counts_from_policy_findings(
        findings: list[dict[str, str]],
    ) -> dict[str, int]:
        """Return policy rule counts without exposing matched text."""
        counts: dict[str, int] = {}
        for finding in findings:
            rule_id = finding["rule_id"]
            counts[rule_id] = counts.get(rule_id, 0) + 1
        return counts

    @staticmethod
    def _record_pre_egress_policy_blocks(category_counts: dict[str, int]) -> None:
        """Increment pre-egress policy metrics with bounded category labels."""
        for category in category_counts:
            PRE_EGRESS_POLICY_BLOCKED.labels(category=category).inc()

    @staticmethod
    def _record_regulated_topic_policy_blocks(
        findings: list[dict[str, str]],
    ) -> None:
        """Increment regulated-topic metrics with bounded labels."""
        for finding in findings:
            REGULATED_TOPIC_POLICY_BLOCKED.labels(
                category=finding["category"],
                rule_id=finding["rule_id"],
            ).inc()

    @staticmethod
    def _rule_counts_from_final_leak_findings(
        findings: list[dict[str, str]],
    ) -> dict[str, int]:
        """Return final leak-check rule counts without exposing matched text."""
        counts: dict[str, int] = {}
        for finding in findings:
            rule_id = finding["rule_id"]
            counts[rule_id] = counts.get(rule_id, 0) + 1
        return counts

    @staticmethod
    def _record_final_payload_leak_check_blocks(rule_counts: dict[str, int]) -> None:
        """Increment final leak-check metrics with bounded rule labels."""
        for rule_id, count in rule_counts.items():
            FINAL_PAYLOAD_LEAK_CHECK_BLOCKED.labels(rule_id=rule_id).inc(count)

    def _raise_regulated_topic_policy_blocked(
        self,
        data: dict,
        request_id: str,
        findings: list[dict[str, str]],
        *,
        audit_started_at: Optional[float] = None,
        call_type: Optional[str] = None,
    ) -> None:
        """Raise a safe client error for blocked regulated-topic content."""
        categories = sorted({finding["category"] for finding in findings})
        rules = sorted({finding["rule_id"] for finding in findings})
        actions = sorted({finding["action"] for finding in findings})
        category_counts = self._category_counts_from_policy_findings(findings)
        rule_counts = self._rule_counts_from_policy_findings(findings)
        self._set_logging_decision(
            "regulated_topic_policy_blocked", rules=rules, rule_counts=rule_counts,
        )
        self._record_regulated_topic_policy_blocks(findings)
        PII_PRE_CALLS.labels(result="regulated_topic_policy_blocked").inc()
        _safe_log(
            logging.INFO,
            "regulated_topic_policy_blocked",
            request_id=request_id,
            categories=categories,
            rules=rules,
            actions=actions,
            category_counts=category_counts,
            rule_counts=rule_counts,
            finding_count=len(findings),
        )
        if audit_started_at is not None:
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=audit_started_at,
                status="blocked",
                policy_result="regulated_topic_policy_blocked",
                call_type=call_type,
                block_reason="regulated_topic_policy_violation",
                error_code="regulated_topic_policy_blocked",
                categories=categories,
                rules=rules,
                actions=actions,
                category_counts=category_counts,
                rule_counts=rule_counts,
                finding_count=len(findings),
            )

        error = {
            "message": REGULATED_TOPIC_POLICY_BLOCKED_MESSAGE,
            "type": "regulated_topic_policy_violation",
            "code": "regulated_topic_policy_blocked",
            "details": {
                "categories": categories,
                "rules": rules,
                "actions": actions,
            },
        }
        policy_param = {
            "regulated_topic_policy": {
                "code": error["code"],
                "details": error["details"],
            }
        }
        provider_specific_fields = {
            "error": error,
            "guardrail_name": self.guardrail_name,
            "guardrail_mode": "pre_call",
        }
        exc = ProxyException(
            message=REGULATED_TOPIC_POLICY_BLOCKED_MESSAGE,
            type="regulated_topic_policy_violation",
            param=policy_param,
            code=422,
            provider_specific_fields=provider_specific_fields,
        )
        exc.status_code = 422
        mark_guardrail_http_refusal(request_id, 422)
        raise exc

    def _raise_pre_egress_policy_blocked(
        self,
        data: dict,
        request_id: str,
        findings: list[dict[str, str]],
        *,
        audit_started_at: Optional[float] = None,
        call_type: Optional[str] = None,
    ) -> None:
        """Raise a safe client error for blocked config/log payloads."""
        categories = sorted({finding["category"] for finding in findings})
        rules = sorted({finding["rule_id"] for finding in findings})
        category_counts = self._category_counts_from_policy_findings(findings)
        self._set_logging_decision(
            "pre_egress_policy_blocked", rules=rules,
            rule_counts=self._rule_counts_from_policy_findings(findings),
        )
        self._record_pre_egress_policy_blocks(category_counts)
        PII_PRE_CALLS.labels(result="pre_egress_policy_blocked").inc()
        _safe_log(
            logging.INFO,
            "pre_egress_policy_blocked",
            request_id=request_id,
            categories=categories,
            rules=rules,
            category_counts=category_counts,
            finding_count=len(findings),
        )
        if audit_started_at is not None:
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=audit_started_at,
                status="blocked",
                policy_result="pre_egress_policy_blocked",
                call_type=call_type,
                block_reason="pre_egress_policy_violation",
                error_code="pre_egress_policy_blocked",
                categories=categories,
                rules=rules,
                category_counts=category_counts,
                finding_count=len(findings),
            )

        error = {
            "message": PRE_EGRESS_POLICY_BLOCKED_MESSAGE,
            "type": "pre_egress_policy_violation",
            "code": "pre_egress_policy_blocked",
            "details": {
                "categories": categories,
                "rules": rules,
            },
        }
        policy_param = {
            "pre_egress_policy": {
                "code": error["code"],
                "details": error["details"],
            }
        }
        provider_specific_fields = {
            "error": error,
            "guardrail_name": self.guardrail_name,
            "guardrail_mode": "pre_call",
        }
        exc = ProxyException(
            message=PRE_EGRESS_POLICY_BLOCKED_MESSAGE,
            type="pre_egress_policy_violation",
            param=policy_param,
            code=422,
            provider_specific_fields=provider_specific_fields,
        )
        exc.status_code = 422
        mark_guardrail_http_refusal(request_id, 422)
        raise exc

    def _raise_final_payload_leak_check_blocked(
        self,
        data: dict,
        request_id: str,
        findings: list[dict[str, str]],
        *,
        audit_started_at: Optional[float] = None,
        call_type: Optional[str] = None,
        redaction_count: int = 0,
        entity_counts: Optional[dict[str, int]] = None,
        synthetic_allowlist_findings: Optional[list[dict[str, str]]] = None,
        dictionary_rule_counts: Optional[dict[str, int]] = None,
    ) -> None:
        """Raise a safe client error for confirmed final payload leaks."""
        rules = sorted({finding["rule_id"] for finding in findings})
        rule_counts = self._rule_counts_from_final_leak_findings(findings)
        self._set_logging_decision(
            "final_payload_leak_check_blocked", rules=rules, rule_counts=rule_counts,
        )
        self._record_final_payload_leak_check_blocks(rule_counts)
        PII_PRE_CALLS.labels(result="final_payload_leak_check_blocked").inc()
        _safe_log(
            logging.INFO,
            "final_payload_leak_check_blocked",
            request_id=request_id,
            rules=rules,
            rule_counts=rule_counts,
            finding_count=len(findings),
        )
        if audit_started_at is not None:
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=audit_started_at,
                status="blocked",
                policy_result="final_payload_leak_check_blocked",
                call_type=call_type,
                redaction_count=redaction_count,
                entity_counts=entity_counts,
                block_reason="final_payload_leak_check_violation",
                error_code="final_payload_leak_check_blocked",
                rules=rules,
                rule_counts=rule_counts,
                finding_count=len(findings),
                **self._synthetic_pii_allowlist_audit_fields(
                    synthetic_allowlist_findings or []
                ),
                **self._dictionary_substitution_audit_fields(
                    dictionary_rule_counts or {}
                ),
            )

        body = {
            "error": {
                "message": FINAL_PAYLOAD_LEAK_CHECK_BLOCKED_MESSAGE,
                "type": "final_payload_leak_check_violation",
                "code": "final_payload_leak_check_blocked",
                "details": {
                    "rules": rules,
                },
            }
        }
        response = httpx.Response(
            status_code=422,
            json=body,
            request=httpx.Request(
                "POST",
                "http://ru-llm-proxy.local/final-payload-leak-check",
            ),
        )
        mark_guardrail_http_refusal(request_id, 422)
        raise litellm.UnprocessableEntityError(
            message=FINAL_PAYLOAD_LEAK_CHECK_BLOCKED_MESSAGE,
            model=str(data.get("model") or "unknown"),
            llm_provider="ru-llm-proxy",
            response=response,
        )

    def _raise_blocked_request(
        self,
        data: dict,
        request_id: str,
        entity_counts: dict[str, int],
        *,
        audit_started_at: Optional[float] = None,
        call_type: Optional[str] = None,
        synthetic_allowlist_findings: Optional[list[dict[str, str]]] = None,
        dictionary_rule_counts: Optional[dict[str, int]] = None,
    ) -> None:
        """Raise a LiteLLM-compatible client error without raw PII."""
        entity_types = sorted(entity_counts)
        self._set_logging_decision("pii_blocked")
        self._record_blocked_entities(entity_counts)
        PII_PRE_CALLS.labels(result="blocked").inc()
        _safe_log(
            logging.INFO,
            "pii_guardrail_blocked",
            request_id=request_id,
            entity_types=entity_types,
            entity_counts=entity_counts,
        )
        if audit_started_at is not None:
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=audit_started_at,
                status="blocked",
                policy_result="pii_blocked",
                call_type=call_type,
                entity_counts=entity_counts,
                block_reason="pii_detected",
                error_code="pii_blocked",
                **self._synthetic_pii_allowlist_audit_fields(
                    synthetic_allowlist_findings or []
                ),
                **self._dictionary_substitution_audit_fields(
                    dictionary_rule_counts or {}
                ),
            )

        body = {
            "error": {
                "message": PII_BLOCKED_MESSAGE,
                "type": "pii_detected",
                "code": "pii_blocked",
                "details": {"entities": entity_types},
            }
        }
        response = httpx.Response(
            status_code=422,
            json=body,
            request=httpx.Request("POST", "http://ru-llm-proxy.local/pii-policy"),
        )
        mark_guardrail_http_refusal(request_id, 422)
        raise litellm.UnprocessableEntityError(
            message=PII_BLOCKED_MESSAGE,
            model=str(data.get("model") or "unknown"),
            llm_provider="ru-llm-proxy",
            response=response,
        )

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict,
        call_type: Optional[str] = None,
    ) -> Optional[Union[Exception, str, dict]]:
        """Bound all pre-provider work, not just each individual HTTP read."""
        started_at = time.perf_counter()
        started_wall = time.time()
        decision: reporting.Decision = {}
        decision_token = _STANDARD_LOGGING_DECISION.set(decision)
        report_data = data
        try:
            result = await self._run_pre_call(user_api_key_dict, cache, data, call_type, started_at)
            if isinstance(result, dict):
                report_data = result
            return result
        except Exception as error:
            if "policy_result" not in decision:
                self._set_logging_decision("guardrail_error", failure_operation="preprocessing",
                                           error_type=type(error).__name__)
            raise
        finally:
            _STANDARD_LOGGING_DECISION.reset(decision_token)
            self._write_guardrail_information(report_data, "pre_call", decision, started_wall, started_at)

    async def _run_pre_call(self, user_api_key_dict, cache, data, call_type, started_at):
        self._clear_inbound_pii_metadata(data, self.guardrail_name)
        request_id = self._get_request_id(data)
        bind_guardrail_audit_id(request_id)
        request_targets = self._iter_request_text_targets(data)
        originals = [
            (target, field, target[field]) for target, field in request_targets
        ]
        outcome = "failure"
        attachment_dlp_token = None
        budget_token = _ANALYSIS_DEADLINE.set(time.monotonic() + PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS)
        try:
            with anyio.fail_after(PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS):
                attachments = collect_attachment_targets(data)
                attachment_dlp_token = _ATTACHMENT_DLP_REQUIRED.set(bool(attachments))
                if attachments:
                    _safe_log(
                        logging.INFO, "gateway_attachment_request_shape",
                        request_id=request_id, attachment_count=len(attachments),
                        attachment_bytes=sum(target.byte_count for target in attachments),
                    )
                    if (
                        self.pre_egress_policy_mode != "block"
                        or self.final_payload_leak_check_mode != "block"
                        or not self.dictionary_substitution_policy.rules
                    ):
                        raise AttachmentPolicyError("attachment_dlp_unavailable")
                    for target in attachments:
                        request_targets.append((target, target.field))
                        originals.append((target, target.field, target.original_text))
                result = await until_client_disconnect(
                    lambda: self._pre_call_with_budget(
                        user_api_key_dict, cache, data, call_type, started_at,
                        request_id, request_targets,
                    )
                )
                session = routing_session.get()
                if session and (session.key or session.required):
                    if session.glm:
                        from litellm_guardrails.glm_affinity import reserve_session
                    else:
                        from litellm_guardrails.nolim import reserve_session

                    try:
                        await until_client_disconnect(lambda: reserve_session(session))
                    except (ClientDisconnected, TimeoutError):
                        raise
                    except Exception:
                        await _finish_stream_cleanup(
                            self._abort_preprocessing(data, originals, request_id)
                        )
                        raise
                # Synchronous masking/policy work can overrun without a checkpoint.
                if time.perf_counter() - started_at >= PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS:
                    raise TimeoutError
            outcome = "success"
            return result
        except AttachmentPolicyError as error:
            self._set_logging_decision(
                error.code,
                error_code=error.code, failure_operation="attachment_dlp",
            )
            PII_PRE_CALLS.labels(result="blocked").inc()
            self._log_gateway_audit(
                request_id=request_id, data=data, started_at=started_at, status="blocked",
                policy_result=error.code, call_type=call_type, block_reason=error.code,
                error_code=error.code,
            )
            mark_guardrail_http_refusal(request_id, error.status)
            raise HTTPException(
                status_code=error.status,
                detail={"error": {"message": str(error), "type": error.code, "code": error.code}},
            ) from None
        except TimeoutError:
            self._set_logging_decision(
                "preprocessing_timeout", error_code="pii_preprocessing_timeout",
                failure_operation="preprocessing",
            )
            outcome = "timeout"
            await _finish_stream_cleanup(
                self._abort_preprocessing(data, originals, request_id)
            )
            PII_PRE_CALLS.labels(result="error").inc()
            PII_FAIL_CLOSED.labels(operation="preprocessing_timeout").inc()
            self._log_gateway_audit(
                request_id=request_id, data=data, started_at=started_at,
                status="blocked", policy_result="preprocessing_timeout",
                call_type=call_type, block_reason="preprocessing_timeout",
                error_code="pii_preprocessing_timeout", failure_operation="preprocessing",
            )
            # A larger budget or smaller input is needed; a blind retry cannot fix it.
            exc = ProxyException(
                message="PII preprocessing time budget exceeded. Reduce new input or increase the configured budget.",
                type="pii_preprocessing_timeout", code=503,
                param={"preprocessing": {"code": "pii_preprocessing_timeout",
                                         "details": {"reason": "time_budget_exceeded", "retryable": False}}},
            )
            exc.status_code = 503
            mark_guardrail_http_refusal(request_id, 503)
            raise exc from None
        except ClientDisconnected:
            outcome = "cancelled"
            self._set_logging_decision("client_disconnected", status="guardrail_failed_to_respond")
            await _finish_stream_cleanup(
                self._abort_preprocessing(data, originals, request_id)
            )
            _safe_log(logging.INFO, "pii_guardrail_client_disconnected", request_id=request_id)
            raise HTTPException(status_code=499, detail="Client disconnected the request") from None
        except asyncio.CancelledError:
            outcome = "cancelled"
            self._set_logging_decision("cancelled", status="guardrail_failed_to_respond")
            await _finish_stream_cleanup(
                self._abort_preprocessing(data, originals, request_id)
            )
            raise
        finally:
            if attachment_dlp_token is not None:
                _ATTACHMENT_DLP_REQUIRED.reset(attachment_dlp_token)
            _ANALYSIS_DEADLINE.reset(budget_token)
            PII_PREPROCESSING_LATENCY.labels(outcome=outcome).observe(time.perf_counter() - started_at)

    async def _abort_preprocessing(self, data: dict, originals: list, request_id: str) -> None:
        for target, field, original in originals:
            target[field] = original
        self._clear_inbound_pii_metadata(data, self.guardrail_name)
        try:
            await self._delete_mapping(request_id)
        except Exception as error:
            _safe_log(
                logging.WARNING, "pii_guardrail_cleanup_failed",
                request_id=request_id, error_type=type(error).__name__,
            )

    async def _pre_call_with_budget(
        self, user_api_key_dict: UserAPIKeyAuth, cache: DualCache, data: dict,
        call_type: Optional[str], started_at: float, request_id: str,
        request_targets: list,
    ) -> Optional[Union[Exception, str, dict]]:
        """Apply request-time PII policy before sending to LLM."""
        try:
            inherited_mapping = await self._prepare_responses_state(
                data, user_api_key_dict, call_type,
            )
        except ResponsesStateError as error:
            self._raise_responses_state_error(error)
        stateful = self._responses_state_context(data) is not None
        attachments = [
            target for target, _ in request_targets if isinstance(target, AttachmentTextTarget)
        ]
        if data.get("stream") is True:
            if not isinstance(data.get("litellm_metadata"), dict):
                data["litellm_metadata"] = {}
            data["litellm_metadata"][TRANSPORT_ID] = request_id
            register_request_cleanup(
                "stream:" + request_id,
                lambda: close_request_streams({"litellm_metadata": {TRANSPORT_ID: request_id}}),
            )
        self._log_gateway_request_shape(
            request_id=request_id,
            data=data,
            request_targets=request_targets,
            started_at=started_at,
            call_type=call_type,
        )
        if not request_targets:
            if inherited_mapping:
                try:
                    await self._save_mapping(request_id, inherited_mapping)
                except Exception:
                    self._raise_responses_state_error(unavailable_state())
                self._bind_mapping_id(data, call_type, request_id)
            self._run_final_payload_leak_check(
                data,
                request_targets,
                request_id,
                audit_started_at=started_at,
                call_type=call_type,
            )
            PII_PRE_CALLS.labels(result="skipped").inc()
            self._set_logging_decision("skipped")
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=started_at,
                status="allowed",
                policy_result="skipped",
                call_type=call_type,
            )
            return data

        if self.regulated_topic_policy_mode == "block":
            regulated_topic_findings = self._classify_regulated_topic_policy_targets(
                request_targets
            )
            if regulated_topic_findings:
                self._raise_regulated_topic_policy_blocked(
                    data,
                    request_id,
                    regulated_topic_findings,
                    audit_started_at=started_at,
                    call_type=call_type,
                )

        if self.pre_egress_policy_mode == "block":
            policy_targets = [
                (target, field) for target, field in request_targets
                if not isinstance(target, AttachmentTextTarget)
            ]
            policy_targets.extend(
                ({"text": text}, "text") for attachment in attachments
                for text in attachment.policy_texts
            )
            policy_findings = self._classify_pre_egress_policy_targets(policy_targets)
            if policy_findings:
                self._raise_pre_egress_policy_blocked(
                    data,
                    request_id,
                    policy_findings,
                    audit_started_at=started_at,
                    call_type=call_type,
                )

        full_mapping = RestorationMapping(inherited_mapping)
        pii_mapping = RestorationMapping()
        dictionary_mapping = RestorationMapping()
        dictionary_rule_counts: dict[str, int] = {}
        entity_counts: dict[str, int] = placeholder_counters(inherited_mapping)
        # Reserve literal masks in every field, without parsing attacker-sized
        # integer suffixes. Inherited masks still keep their saved meaning.
        provider_texts = self._iter_provider_bound_final_payload_texts(data)
        provider_texts.extend(
            text for attachment in attachments for text in attachment.policy_texts
        )
        reserved_placeholders = {
            match.group() for text in provider_texts
            for match in _PLACEHOLDER_TOKEN_RE.finditer(text)
        }
        for target, field in request_targets:
            target_text = target[field]
            if isinstance(target_text, str) and self._is_supported_json_arguments(
                target, field, target_text
            ):
                reserved_placeholders.update(
                    self._extract_json_argument_placeholders(target_text)
                )
        value_to_placeholder = (
            self._build_value_to_placeholder_index(
                inherited_mapping,
                excluded_placeholders=reserved_placeholders,
            )
            if self.deduplicate_placeholders
            else None
        )
        applied_redaction_counts: dict[str, int] = {}
        dictionary_preflight_done = False
        dictionary_request_plan = None
        blocked_entity_counts: dict[str, int] = {}
        synthetic_allowlist_findings: list[dict[str, str]] = []
        pending_updates = []

        def queue_update(target, field, original, masked):
            if isinstance(target, AttachmentTextTarget):
                target.validate_update(masked)
            elif field == "arguments":
                verify_unique_argument_keys(masked)
            pending_updates.append((target, field, original, masked))

        analyzer_call_index = 0
        analysis_cache_context: Optional[dict[str, str]] = None
        analysis_cache_context_prepared = False

        for target, field in request_targets:
            content = target[field]
            if not content.strip():
                continue

            try:
                if not dictionary_preflight_done:
                    if self.dictionary_substitutions_enabled:
                        texts = (target[field] for target, field in request_targets)
                        if self.dictionary_collision_resolution == "unique_aliases":
                            dictionary_request_plan = self.dictionary_substitution_policy.plan_request(
                                texts, inherited_mapping, reference_texts=provider_texts,
                            )
                            reserved_placeholders.update(dictionary_request_plan.aliases.values())
                        else:
                            dictionary_request_plan = self.dictionary_substitution_policy.validate_request(
                                texts, inherited_mapping, reference_texts=provider_texts,
                                reserved_placeholders=reserved_placeholders,
                            )
                        reserved_placeholders.update(dictionary_request_plan.irreversible_placeholders())
                        for planned_matches in dictionary_request_plan.matches_by_text.values():
                            for planned_match in planned_matches:
                                if _PLACEHOLDER_TOKEN_RE.fullmatch(planned_match.rule.replacement):
                                    reserved_placeholders.add(planned_match.rule.replacement)
                    dictionary_preflight_done = True
                reserved_token = _DICTIONARY_RESERVED_PLACEHOLDERS.set(reserved_placeholders)
                plan_token = _DICTIONARY_REQUEST_PLAN.set(dictionary_request_plan)
                try:
                    dictionary_result = self._apply_dictionary_substitutions(
                        content, {**full_mapping, **dictionary_mapping, **pii_mapping},
                    )
                finally:
                    _DICTIONARY_REQUEST_PLAN.reset(plan_token)
                    _DICTIONARY_RESERVED_PLACEHOLDERS.reset(reserved_token)
                provider_content = dictionary_result.text
                if dictionary_result.rule_counts:
                    self._merge_dictionary_rule_counts(
                        dictionary_rule_counts,
                        dictionary_result.rule_counts,
                    )
                if dictionary_result.mapping:
                    current_dictionary_mapping = RestorationMapping(dictionary_result.mapping)
                    key_spans = json_key_spans(provider_content)
                    key_starts = [start for start, _end in key_spans]
                    for left, right in dictionary_result.replacement_spans:
                        key_index = bisect_right(key_starts, left) - 1
                        if key_index >= 0 and right <= key_spans[key_index][1]:
                            alias = provider_content[left:right]
                            if alias in current_dictionary_mapping:
                                current_dictionary_mapping.json_keys.add(alias)
                    current_dictionary_mapping.json_keys.update(
                        (dictionary_mapping.json_keys | full_mapping.json_keys)
                        & current_dictionary_mapping.keys()
                    )
                    dictionary_mapping.update(current_dictionary_mapping)
                    if stateful:
                        for entity, index in placeholder_counters(dictionary_mapping).items():
                            entity_counts[entity] = max(entity_counts.get(entity, 0), index)

                analyzer_call_index += 1
                # The Analyzer validates the whole document before using the hint.
                json_arguments = (
                    field == "arguments" and (
                        isinstance(target, AttachmentTextTarget)
                        or provider_content.lstrip(" \t\r\n").startswith(("{", "["))
                    )
                )
                analyzer_context_token = _ANALYZER_CALL_CONTEXT.set(
                    (request_id, analyzer_call_index, json_arguments)
                )
                reporting.note_analysis("partial")
                try:
                    if not analysis_cache_context_prepared:
                        analysis_cache_context = (
                            await self._prepare_analysis_cache_context(
                                user_api_key_dict,
                                data,
                            )
                        )
                        analysis_cache_context_prepared = True
                    entities = await self._analyze_text_with_cache(
                        provider_content,
                        analysis_cache_context,
                        request_id,
                        analyzer_call_index,
                    )
                finally:
                    _ANALYZER_CALL_CONTEXT.reset(analyzer_context_token)
                if not entities:
                    if provider_content != content:
                        queue_update(target, field, content, provider_content)
                    continue

                (
                    entities,
                    current_allowlist_findings,
                ) = self._filter_synthetic_pii_allowlisted_entities(
                    provider_content,
                    entities,
                )
                synthetic_allowlist_findings.extend(current_allowlist_findings)
                if not entities:
                    if provider_content != content:
                        queue_update(target, field, content, provider_content)
                    continue

                if self.pii_mode == "block":
                    normalized_entities = self._normalize_entities(
                        provider_content,
                        entities,
                        exclusion_spans=dictionary_result.replacement_spans,
                    )
                    entity_counts_for_block = (
                        self._entity_counts_from_normalized_entities(
                            normalized_entities
                        )
                    )
                    for entity_type, count in entity_counts_for_block.items():
                        blocked_entity_counts[entity_type] = (
                            blocked_entity_counts.get(entity_type, 0) + count
                        )
                    reporting.note_detections(entity_counts_for_block)
                    if provider_content != content:
                        queue_update(target, field, content, provider_content)
                    continue

                masked_text, mapping = self._mask_text(
                    provider_content,
                    entities,
                    entity_counts,
                    exclusion_spans=dictionary_result.replacement_spans,
                    reserved_placeholders=(reserved_placeholders
                                           | dictionary_mapping.keys() | full_mapping.keys()),
                    value_to_placeholder=value_to_placeholder,
                    disallowed_reuse_placeholders=(
                        reserved_placeholders | dictionary_mapping.keys()
                    ),
                    redacted_entity_counts=applied_redaction_counts,
                )
                if mapping:
                    mapping.json_keys.update(
                        (pii_mapping.json_keys | full_mapping.json_keys)
                        & mapping.keys()
                    )
                    reporting.note_detections(self._entity_counts_from_mapping(mapping))
                    pii_mapping.update(mapping)
                    queue_update(target, field, content, masked_text)
                elif provider_content != content:
                    queue_update(target, field, content, provider_content)

            except DictionaryPolicyAmbiguousRequestError as e:
                if stateful:
                    self._raise_responses_state_error(ResponsesStateError(
                        "pii_history_ambiguous", 409,
                        "Ambiguous dictionary substitution. Start a new request with the full history.",
                    ))
                closed = (bool(attachments) or isinstance(e, DictionaryOutputCollisionError)
                          or self.dictionary_substitutions_failure_mode == "fail_closed")
                self._set_logging_decision(
                    "fail_closed" if closed else "fail_open",
                    error_code="dictionary_substitution_ambiguous",
                    failure_operation="dictionary_substitution",
                    error_type=type(e).__name__,
                )
                PII_PRE_CALLS.labels(result="error").inc()
                self._log_gateway_audit(
                    request_id=request_id,
                    data=data,
                    started_at=started_at,
                    status="blocked" if closed else "allowed",
                    policy_result="fail_closed" if closed else "fail_open",
                    call_type=call_type,
                    block_reason="dictionary_substitution_ambiguous" if closed else None,
                    error_code="dictionary_substitution_ambiguous",
                    failure_operation="dictionary_substitution",
                    error_type=type(e).__name__,
                )
                return self._handle_dictionary_failure(
                    "ambiguous request",
                    e,
                    data,
                    request_id=request_id,
                    force_closed=bool(attachments),
                )
            except AnalyzerOverloadedError as e:
                self._set_logging_decision(
                    "analyzer_overloaded", failure_operation="analyzer",
                    error_code="analyzer_overloaded", error_type=type(e).__name__,
                )
                PII_PRE_CALLS.labels(result="error").inc()
                self._log_gateway_audit(
                    request_id=request_id,
                    data=data,
                    started_at=started_at,
                    status="blocked",
                    policy_result="analyzer_overloaded",
                    call_type=call_type,
                    block_reason="analyzer_overloaded",
                    error_code="analyzer_overloaded",
                    failure_operation="analyzer",
                    error_type=type(e).__name__,
                )
                self._raise_analyzer_overloaded(e, request_id)
            except AnalyzerUnavailableError as e:
                self._set_logging_decision(
                    "analyzer_unavailable", failure_operation="analyzer",
                    error_code="required_ner_unavailable", error_type=type(e).__name__,
                )
                PII_PRE_CALLS.labels(result="error").inc()
                self._log_gateway_audit(
                    request_id=request_id,
                    data=data,
                    started_at=started_at,
                    status="blocked",
                    policy_result="analyzer_unavailable",
                    call_type=call_type,
                    block_reason="analyzer_unavailable",
                    error_code="required_ner_unavailable",
                    failure_operation="analyzer",
                    error_type=type(e).__name__,
                )
                self._raise_analyzer_unavailable(e, request_id)
            except AttachmentPolicyError:
                raise
            except Exception as e:
                if attachments:
                    raise AttachmentPolicyError("attachment_dlp_unavailable") from None
                if stateful:
                    self._raise_responses_state_error(ResponsesStateError(
                        "pii_history_processing_failed", 503,
                        "Sensitive history processing failed. Retry later.",
                    ))
                if self.pii_mode == "block" and blocked_entity_counts:
                    self._raise_blocked_request(
                        data,
                        request_id,
                        blocked_entity_counts,
                        audit_started_at=started_at,
                        call_type=call_type,
                        synthetic_allowlist_findings=synthetic_allowlist_findings,
                        dictionary_rule_counts=dictionary_rule_counts,
                    )
                self._run_final_payload_leak_check(
                    data,
                    request_targets,
                    request_id,
                    audit_started_at=started_at,
                    call_type=call_type,
                    synthetic_allowlist_findings=synthetic_allowlist_findings,
                    dictionary_rule_counts=dictionary_rule_counts,
                )
                PII_PRE_CALLS.labels(result="error").inc()
                self._set_logging_decision(
                    self.failure_mode, failure_operation="masking",
                    error_code=f"guardrail_{self.failure_mode}", error_type=type(e).__name__,
                )
                self._log_gateway_audit(
                    request_id=request_id,
                    data=data,
                    started_at=started_at,
                    status="allowed"
                    if self.failure_mode == "fail_open"
                    else "blocked",
                    policy_result=self.failure_mode,
                    call_type=call_type,
                    block_reason="guardrail_failure"
                    if self.failure_mode == "fail_closed"
                    else None,
                    error_code=f"guardrail_{self.failure_mode}",
                    failure_operation="masking",
                    error_type=type(e).__name__,
                    **self._dictionary_substitution_audit_fields(
                        dictionary_rule_counts
                    ),
                    **self._synthetic_pii_allowlist_audit_fields(
                        synthetic_allowlist_findings
                    ),
                )
                return self._handle_failure("masking", e, data)

        if analyzer_call_index:
            reporting.note_analysis("complete")
        full_mapping.update(dictionary_mapping)
        full_mapping.update(pii_mapping)
        if stateful:
            try:
                ResponsesStateStore.serialize(full_mapping)
            except ResponsesStateError as error:
                self._raise_responses_state_error(error)

        if synthetic_allowlist_findings:
            self._emit_synthetic_pii_allowlist_applied(
                request_id,
                synthetic_allowlist_findings,
            )

        if blocked_entity_counts:
            self._raise_blocked_request(
                data,
                request_id,
                blocked_entity_counts,
                audit_started_at=started_at,
                call_type=call_type,
                synthetic_allowlist_findings=synthetic_allowlist_findings,
                dictionary_rule_counts=dictionary_rule_counts,
            )

        for target, field, _, masked_text in pending_updates:
            target[field] = masked_text

        entity_counts_for_audit = dict(applied_redaction_counts)
        redaction_count = sum(entity_counts_for_audit.values())
        try:
            self._run_final_payload_leak_check(
                data,
                request_targets,
                request_id,
                audit_started_at=started_at,
                call_type=call_type,
                redaction_count=redaction_count,
                entity_counts=entity_counts_for_audit,
                synthetic_allowlist_findings=synthetic_allowlist_findings,
                dictionary_rule_counts=dictionary_rule_counts,
            )
        except litellm.UnprocessableEntityError:
            for target, field, original_text, _ in pending_updates:
                target[field] = original_text
            raise

        # Save mapping for post-call unmasking
        if full_mapping:
            try:
                await self._save_mapping(request_id, full_mapping)
            except Exception as e:
                for target, field, original_text, _ in pending_updates:
                    target[field] = original_text
                if attachments:
                    await _finish_stream_cleanup(self._abort_preprocessing(data, [], request_id))
                    raise AttachmentPolicyError("attachment_dlp_unavailable") from None
                if stateful:
                    self._raise_responses_state_error(unavailable_state())
                self._run_final_payload_leak_check(
                    data,
                    request_targets,
                    request_id,
                    audit_started_at=started_at,
                    call_type=call_type,
                    synthetic_allowlist_findings=synthetic_allowlist_findings,
                    dictionary_rule_counts=dictionary_rule_counts,
                )
                PII_PRE_CALLS.labels(result="error").inc()
                pii_fail_closed = bool(
                    pii_mapping and self.failure_mode == "fail_closed"
                )
                dictionary_applied = bool(dictionary_mapping or dictionary_rule_counts)
                dict_fail_closed = bool(
                    dictionary_applied
                    and self.dictionary_substitutions_failure_mode == "fail_closed"
                )
                mapping_failure_mode = (
                    "fail_closed"
                    if (pii_fail_closed or dict_fail_closed)
                    else "fail_open"
                )
                self._set_logging_decision(
                    mapping_failure_mode, failure_operation="mapping_save",
                    error_code=f"guardrail_{mapping_failure_mode}",
                    error_type=type(e).__name__,
                )
                self._log_gateway_audit(
                    request_id=request_id,
                    data=data,
                    started_at=started_at,
                    status="allowed"
                    if mapping_failure_mode == "fail_open"
                    else "blocked",
                    policy_result=mapping_failure_mode,
                    call_type=call_type,
                    redaction_count=redaction_count,
                    entity_counts=entity_counts_for_audit,
                    block_reason="guardrail_failure"
                    if mapping_failure_mode == "fail_closed"
                    else None,
                    error_code=f"guardrail_{mapping_failure_mode}",
                    failure_operation="mapping_save",
                    error_type=type(e).__name__,
                    **self._dictionary_substitution_audit_fields(
                        dictionary_rule_counts
                    ),
                    **self._synthetic_pii_allowlist_audit_fields(
                        synthetic_allowlist_findings
                    ),
                )
                if pii_fail_closed:
                    return self._handle_failure("mapping save", e, data, request_id=request_id)
                if dict_fail_closed:
                    return self._handle_dictionary_failure("mapping save", e, data, request_id=request_id)
                if dictionary_applied and not pii_mapping:
                    return self._handle_dictionary_failure("mapping save", e, data, request_id=request_id)
                return self._handle_failure("mapping save", e, data, request_id=request_id)

            self._bind_mapping_id(data, call_type, request_id)
            entity_counts_for_log = entity_counts_for_audit
            if pii_mapping:
                self._record_entities(entity_counts_for_log)
                PII_MAPPING_SIZE.observe(len(pii_mapping))
                _safe_log(
                    logging.INFO,
                    "pii_guardrail_masked",
                    request_id=request_id,
                    masked_count=redaction_count,
                    entity_counts=entity_counts_for_log,
                    mapping_ttl_seconds=self.mapping_ttl_seconds,
                )
            if dictionary_rule_counts:
                self._emit_dictionary_substitution_applied(
                    request_id,
                    dictionary_rule_counts,
                    len(dictionary_mapping),
                    self.mapping_ttl_seconds,
                )
            policy_result = (
                "masked_and_dictionary_substituted"
                if pii_mapping and dictionary_mapping
                else "masked"
                if pii_mapping
                else "dictionary_substituted"
                if dictionary_mapping
                else "history_inherited"
            )
            card_result = policy_result
            if dictionary_rule_counts and not dictionary_mapping:
                card_result = "masked_and_dictionary_substituted" if pii_mapping else "dictionary_substituted"
            self._set_logging_decision(
                card_result, entity_counts=entity_counts_for_log,
                dictionary_substitution_count=sum(dictionary_rule_counts.values()),
            )
            PII_PRE_CALLS.labels(result=policy_result).inc()
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=started_at,
                status="allowed",
                policy_result=policy_result,
                call_type=call_type,
                redaction_count=redaction_count,
                entity_counts=entity_counts_for_log,
                **self._dictionary_substitution_audit_fields(
                    dictionary_rule_counts
                ),
                **self._synthetic_pii_allowlist_audit_fields(
                    synthetic_allowlist_findings
                ),
            )
        else:
            PII_PRE_CALLS.labels(result="clean").inc()
            self._set_logging_decision(
                "dictionary_substituted" if dictionary_rule_counts else "clean",
                dictionary_substitution_count=sum(dictionary_rule_counts.values()),
            )
            self._log_gateway_audit(
                request_id=request_id,
                data=data,
                started_at=started_at,
                status="allowed",
                policy_result="clean",
                call_type=call_type,
                **self._dictionary_substitution_audit_fields(
                    dictionary_rule_counts
                ),
                **self._synthetic_pii_allowlist_audit_fields(
                    synthetic_allowlist_findings
                ),
            )

        return data

    async def async_post_call_success_deployment_hook(self, request_data, response, call_type):
        """Normalize native SDK output before the Messages bridge consumes it."""
        if self.event_hook in (None, "post_call"):
            normalize_messages_bridge_output(request_data, response, call_type)
        # In-place normalization keeps all other deployment callbacks running.
        return None

    async def async_post_call_success_hook(
        self, data: dict, user_api_key_dict: UserAPIKeyAuth, response: Any,
    ) -> None:
        """Record the result of a completed non-streaming post-call execution."""
        if data.get("stream") is True and (
            self._streaming_restoration_done(data)
            or not (
                isinstance(response, litellm.ModelResponse)
                or self._is_responses_api_response(response)
                or is_anthropic_message(response)
            )
        ):
            PII_POST_CALLS.labels(result="skipped").inc()
            return
        started_perf, started_wall = time.perf_counter(), time.time()
        decision: reporting.Decision = {}
        token = _STANDARD_LOGGING_DECISION.set(decision)
        try:
            await self._post_call_success_with_logging(data, user_api_key_dict, response)
            session = routing_session.get()
            if session and session.pool:
                session.pool.usage(self._get_container_field(response, "usage"))
            if session and not data.get("stream") and not self._responses_state_context(data):
                session.completed = True
        except BaseException as error:
            if decision.get("status") not in {reporting.FAILED, "guardrail_intervened"}:
                self._set_logging_decision(
                    "post_call_failure", error_type=type(error).__name__, failure_operation="response_restoration",
                )
            raise
        finally:
            try:
                self._write_guardrail_information(data, "post_call", decision, started_wall, started_perf)
            finally:
                _STANDARD_LOGGING_DECISION.reset(token)

    async def _post_call_success_with_logging(
        self,
        data: dict,
        user_api_key_dict: UserAPIKeyAuth,
        response: Any,
    ) -> None:
        """Unmask PII in response after receiving from LLM."""
        request_id = self._get_response_request_id(data)
        if not request_id:
            await self._publish_responses_state(data, user_api_key_dict, response, {})
            PII_POST_CALLS.labels(result="skipped").inc()
            self._set_logging_decision("skipped")
            return

        # Load mapping
        load_started_at = time.perf_counter()
        try:
            mapping = await self._load_mapping(request_id)
        except Exception as e:
            self._handle_mapping_load_failure(data, request_id, load_started_at, e, stream=False)
            return

        if not mapping:
            if self._responses_state_context(data):
                self._raise_responses_state_error(unavailable_state())
            PII_POST_CALLS.labels(result="no_mapping").inc()
            self._set_logging_decision("no_mapping")
            _safe_log(
                logging.INFO,
                "pii_guardrail_no_mapping",
                request_id=request_id,
            )
            return

        restored_fields = 0
        cleanup_error_type = None
        try:
            if isinstance(response, litellm.ModelResponse):
                targets: list[tuple[Any, str]] = []
                for choice in response.choices:
                    message = getattr(choice, "message", None)
                    targets.extend(self._iter_response_text_targets(message))
            elif self._is_responses_api_response(response):
                targets = self._iter_responses_api_text_targets(response)
            elif is_anthropic_message(response):
                targets = anthropic_message_targets(response)
            elif isinstance(response, ImageResponse):
                # Never substitute placeholders in a URL or encoded image.
                targets = [(image, "revised_prompt") for image in response.data or ()
                           if isinstance(self._get_container_field(image, "revised_prompt"), str)]
            else:
                PII_POST_CALLS.labels(result="unsupported_response").inc()
                self._set_logging_decision("unsupported_response")
                _safe_log(
                    logging.WARNING,
                    "pii_guardrail_unsupported_response",
                    request_id=request_id,
                    response_type=type(response).__name__,
                    mapping_size=len(mapping),
                )
                return

            for target, field in targets:
                original_value = self._get_container_field(target, field)
                replace = (
                    restore_tool_input
                    if field == "input" and isinstance(original_value, dict)
                    else restore_arguments
                    if field == "arguments"
                    else self._replace_placeholders
                )
                try:
                    restored_value = replace(original_value, mapping)
                except RestorationKeyCollision:
                    error = ProxyException(
                        message="Restoring tool arguments would produce duplicate JSON keys.",
                        type="invalid_provider_response", param=None, code=502,
                    )
                    error.status_code = 502
                    raise error from None
                if restored_value != original_value:
                    restored_fields += 1
                    self._set_container_field(target, field, restored_value)
            await self._publish_responses_state(data, user_api_key_dict, response, mapping)
        finally:
            try:
                await self._delete_mapping(request_id)
            except Exception as e:
                cleanup_error_type = type(e).__name__
                PII_FAIL_OPEN.labels(operation="mapping_delete").inc()
                _safe_log(
                    logging.WARNING,
                    "pii_guardrail_cleanup_failed",
                    request_id=request_id,
                    error_type=type(e).__name__,
                )

        PII_POST_CALLS.labels(
            result="restored" if restored_fields else "no_placeholders"
        ).inc()
        self._set_logging_decision("restored" if restored_fields else "no_placeholders")
        if cleanup_error_type is not None:
            self._set_logging_decision(
                "fail_open", status="guardrail_failed_to_respond",
                failure_operation="mapping_delete", error_type=cleanup_error_type,
            )
        _safe_log(
            logging.INFO,
            "pii_guardrail_restored",
            request_id=request_id,
            mapping_size=len(mapping),
            restored_fields=restored_fields,
        )

    async def async_post_call_failure_hook(
        self,
        request_data: dict,
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: Optional[str] = None,
    ) -> None:
        """Delete request-scoped mappings when the provider call fails.

        LiteLLM registers the pre-call and post-call guardrail instances as
        callbacks. The pre-call instance owns mapping creation, so it also owns
        failure cleanup; limiting cleanup to it avoids duplicate Redis work.
        With general_settings.cancel_on_disconnect, LiteLLM 1.98.0 converts
        a non-streaming HTTP disconnect to 499 before invoking this hook.
        """
        if self.event_hook not in (None, "pre_call"):
            return None

        await _finish_stream_cleanup(close_request_streams(request_data))

        request_id = self._get_response_request_id(request_data)
        if not request_id:
            return None

        try:
            await self._delete_mapping(request_id)
        except Exception as e:
            PII_FAIL_OPEN.labels(operation="mapping_delete").inc()
            _safe_log(
                logging.WARNING,
                "pii_guardrail_failure_cleanup_failed",
                request_id=request_id,
                provider_error_type=type(original_exception).__name__,
                error_type=type(e).__name__,
            )
            return None

        PII_POST_CALLS.labels(result="provider_failure_cleanup").inc()
        _safe_log(
            logging.INFO,
            "pii_guardrail_failure_cleanup",
            request_id=request_id,
            provider_error_type=type(original_exception).__name__,
        )
        return None

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict: UserAPIKeyAuth, response: Any, request_data: dict,
    ):
        """Record one post-call result when the stream actually finishes or closes."""
        started_perf, started_wall = time.perf_counter(), time.time()
        decision: reporting.Decision = {}
        iterator = self._stream_response_with_logging(user_api_key_dict, response, request_data, decision)
        try:
            async for item in iterator:
                yield item
            self._mark_streaming_restoration_done(request_data)
        except (GeneratorExit, asyncio.CancelledError):
            reporting.stream_failure(decision, "cancelled", "stream_consumption")
            raise
        except Exception as error:
            reporting.stream_failure(decision, "post_call_failure", "stream_restoration", error)
            raise
        finally:
            try:
                await iterator.aclose()
            finally:
                self._write_guardrail_information(
                    request_data, "post_call", decision, started_wall, started_perf,
                )

    async def _stream_response_with_logging(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        response: Any,
        request_data: dict,
        decision: dict,
    ):
        """Unmask placeholders in streaming response chunks."""
        request_id = self._get_response_request_id(request_data)
        iterator = response.__aiter__()
        restorer = None
        anthropic = None
        wire = None
        normalizer = ResponsesStreamNormalizer()
        mapping = {}
        cleanup_mapping = bool(request_id)
        messages_route = is_messages_route(request_data)
        messages_error = None
        try:
            if not request_id:
                PII_POST_CALLS.labels(result="skipped").inc()
                self._set_logging_decision("skipped", decision=decision)
            else:
                load_started_at = time.perf_counter()
                try:
                    mapping = await self._load_mapping(request_id)
                except Exception as e:
                    self._handle_mapping_load_failure(
                        request_data, request_id, load_started_at, e, stream=True, decision=decision,
                    )
                else:
                    if mapping:
                        restorer = StreamingResponseRestorer(mapping)
                    else:
                        if self._responses_state_context(request_data):
                            self._raise_responses_state_error(unavailable_state(), decision=decision)
                        cleanup_mapping = False
                        PII_POST_CALLS.labels(result="no_mapping").inc()
                        self._set_logging_decision("no_mapping", decision=decision)
                        _safe_log(
                            logging.INFO,
                            "pii_guardrail_no_mapping",
                            request_id=request_id,
                        )
                        self._mark_streaming_restoration_done(request_data)
            # Validate the native tool protocol even when this request contains
            # no PII. Otherwise malformed JSON could become an empty tool call.
            anthropic = AnthropicStreamRestorer(mapping)
            def process_event(event):
                kind = self._get_container_field(event, "type")
                session = routing_session.get()
                if session and session.pool:
                    source = self._get_container_field(event, "response") if kind == "response.completed" else event
                    session.pool.usage(self._get_container_field(source, "usage"))
                if session and session.glm and kind == "message_stop":
                    session.completed = True
                if session and not kind:
                    choices = self._get_container_field(event, "choices") or ()
                    if any(self._get_container_field(c, "finish_reason") for c in choices):
                        session.completed = True
                if kind == "error" or (kind in {"response.failed", "response.incomplete"}
                                       and (restorer is None or not mapping)):
                    payload = self._get_container_field(event, "error")
                    error_type = (self._get_container_field(payload, "type")
                                  or self._get_container_field(payload, "code")
                                  or self._get_container_field(event, "code"))
                    reporting.stream_failure(decision, "upstream_failure", "upstream_protocol",
                                             error_type=reporting.upstream_error_type(error_type))
                event = normalizer.prepare(event)
                if anthropic.accepts(event, expected=messages_route):
                    return anthropic.process(event)
                return restorer.process(event) if restorer else [event]
            wire = SSEEventRestorer(process_event)
            while True:
                try:
                    item = await anext(iterator)
                except StopAsyncIteration:
                    break
                except IncompleteUpstreamStream:
                    raise  # classified by the protocol handler below
                except Exception as error:
                    reporting.stream_failure(decision, "upstream_failure", "upstream_read", error)
                    raise
                assert_request_stream_valid(request_data)
                restored_items = wire.feed(item) if isinstance(item, (bytes, bytearray, str)) else process_event(item)
                for restored_item in restored_items:
                    normalizer.stamp(restored_item)
                    if self._get_container_field(restored_item, "type") == "response.completed":
                        completed = self._get_container_field(restored_item, "response")
                        if self._responses_state_context(request_data) and self._get_container_field(completed, "status") != "completed":
                            self._raise_responses_state_error(ResponsesStateError(
                                "pii_history_processing_failed", 503,
                                "Response completion could not be confirmed.",
                            ), decision=decision)
                        await self._publish_responses_state(
                            request_data, user_api_key_dict,
                            completed, mapping, decision=decision,
                        )
                    yield restored_item
            assert_request_stream_valid(request_data)
            if wire:
                for item in wire.finish():
                    yield item
            anthropic.verify_completion(expected=messages_route)
            if restorer:
                for item in restorer.finish():
                    yield item
                # Diagnose a bare EOF before cleanup can report a secondary
                # close/delete error. Transport adapters may already have
                # raised IncompleteUpstreamStream; this covers plain iterators.
                if not (restorer.terminated or anthropic.terminated):
                    reporting.stream_failure(decision, "incomplete", "upstream_protocol")
        except IncompleteUpstreamStream as error:
            reporting.stream_failure(decision, "incomplete", "upstream_protocol", error)
            if not messages_route:
                raise
            PII_POST_CALLS.labels(result="error").inc()
            _safe_log(
                logging.WARNING, "pii_guardrail_messages_stream_incomplete",
                request_id=request_id, stream_failure=error.reason,
            )
            messages_error = messages_stream_error()
        except RestorationKeyCollision as collision:
            reporting.stream_failure(decision, "post_call_failure", "stream_restoration", collision)
            error = ProxyException(
                message="Restoring tool arguments would produce duplicate JSON keys.",
                type="invalid_provider_response", param=None, code=502,
            )
            error.status_code = 502
            raise error from None
        except (GeneratorExit, asyncio.CancelledError):
            reporting.stream_failure(decision, "cancelled", "stream_consumption")
            raise
        except Exception as error:
            reporting.stream_failure(decision, "post_call_failure", "stream_restoration", error)
            raise
        finally:
            if anthropic:
                anthropic.finish()
            if restorer:
                restorer.finish()
                self._mark_streaming_restoration_done(request_data)
            async def cleanup():
                try:
                    await close_request_streams(request_data)
                finally:
                    await self._cleanup_stream(iterator, request_id, cleanup_mapping, decision)
            await _finish_stream_cleanup(cleanup())

        if messages_error is not None:
            yield messages_error
            return

        if restorer is None:
            return

        terminated = restorer.terminated or anthropic.terminated
        restored_fields = restorer.restored_fields + anthropic.restored_fields
        result = (
            "incomplete" if not terminated
            else "restored" if restored_fields else "no_placeholders"
        )
        if decision.get("status") != "guardrail_failed_to_respond":
            self._set_logging_decision(
                result, status="guardrail_failed_to_respond" if result == "incomplete" else "success",
                decision=decision,
            )
        PII_POST_CALLS.labels(result=result).inc()
        _safe_log(
            logging.INFO,
            "pii_guardrail_stream_restored" if terminated
            else "pii_guardrail_stream_incomplete",
            request_id=request_id,
            mapping_size=len(restorer.mapping),
            restored_fields=restored_fields,
        )

    async def _cleanup_stream(self, iterator, request_id, cleanup_mapping, decision=None):
        try:
            close = getattr(iterator, "aclose", None)
            if not callable(close):
                # Native LiteLLM Responses iterators expose the HTTP response.
                http_response = getattr(iterator, "response", None)
                if isinstance(http_response, httpx.Response):
                    close = http_response.aclose
            if callable(close):
                with anyio.fail_after(2, shield=True):
                    result = close()
                    if inspect.isawaitable(result):
                        await result
        except Exception as e:
            reporting.stream_failure(decision, "fail_open", "stream_close", e)
            _safe_log(
                logging.WARNING, "pii_guardrail_stream_close_failed",
                request_id=request_id, error_type=type(e).__name__,
            )
        finally:
            if cleanup_mapping:
                try:
                    with anyio.fail_after(2, shield=True):
                        await self._delete_mapping(request_id)
                except Exception as e:
                    reporting.stream_failure(decision, "fail_open", "mapping_delete", e)
                    PII_FAIL_OPEN.labels(operation="mapping_delete").inc()
                    _safe_log(
                        logging.WARNING, "pii_guardrail_cleanup_failed",
                        request_id=request_id, error_type=type(e).__name__,
                    )

    @staticmethod
    def _replace_placeholders(text: str, mapping: dict[str, str]) -> str:
        """Restore known keys once without rewriting an inserted original value."""
        return restore_text(text, mapping)
