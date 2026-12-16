"""Presidio Analyzer REST server for ru-llm-proxy."""

import asyncio
import hashlib
import importlib.metadata
import json
import logging
import math
import os
import threading
import time
import uuid
from bisect import bisect_left
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Literal
from ru_llm_logging import emit, request_id as current_request_id

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from presidio_analyzer import AnalyzerEngine, RecognizerResult
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_analyzer.predefined_recognizers import SpacyRecognizer

from capacity import CapacityRejected, build_limiter_from_env
from entity_types import NER_ENTITY_TYPES
from recognizers import ALL_RECOGNIZERS
from recognizers.base64_data import Base64DataRecognizer
from recognizers.json_strings import JsonArgumentView, JsonStringRecognizer, MAX_JSON_CHARS
from result_merging import (
    MergeDecision, merge_results, is_boundary_container, boundary_coverage_preserved,
    NER_PERSON_CONTROL_KEY, span_coverage_preserved,
)
from ner.boundary_values import (
    BoundaryContext,
    BoundaryValues,
    PersonWindowBudget,
    VALUE_ROLE_JSON_KEY,
    VALUE_ROLE_JSON_VALUE,
    VALUE_ROLE_TEXT,
)
from recognizers.organization_fields import add_organization_field_coverage
from recognizers.numbered_name_fields import add_numbered_name_field_coverage
from ner.source_layout import project_numbered_person_layout
from onnx_artifact import EXPORT_MANIFEST_PATH
from text_chunking import TextChunk, plan_text_chunks
from ner import (
    ACTIVE_PROFILE,
    MODEL_ID,
    MODEL_REVISION,
    TritonNERRecognizer,
    NERBackendError,
    NERInferenceCancelled,
    NERInferenceTelemetry,
    NERProcessingError,
)
from ner.triton_recognizer import NERBatchItem
from ner.work_budget import (
    BUDGET_HEADER, CURRENT_BUDGET, check_work, parse_budget, remaining_seconds, work_scope,
)

ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS = 128
ANALYZER_JSON_SCALAR_CHUNK_MAX_CHARS = 32_768


logger = logging.getLogger(__name__)

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )
except Exception:  # pragma: no cover - dependency is present in the Docker image.
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"
    Counter = None
    Gauge = None
    Histogram = None
    generate_latest = None


class _NoopMetric:
    """Fallback metric used when prometheus_client is unavailable."""

    def labels(self, *args, **kwargs):
        return self

    def inc(self, amount: float = 1):
        return None

    def observe(self, amount: float):
        return None

    def set(self, amount: float):
        return None

    def set_function(self, callback):
        return None


def _build_metric(factory, *args, **kwargs):
    """Create a Prometheus metric or a no-op replacement."""
    if factory is None:
        return _NoopMetric()
    try:
        return factory(*args, **kwargs)
    except ValueError:
        logger.warning(
            "Prometheus metric already registered, using no-op for %s",
            args[0],
        )
        return _NoopMetric()


ANALYZER_REQUESTS = _build_metric(
    Counter,
    "ru_presidio_analyzer_requests",
    "Presidio Analyzer requests by safe outcome.",
    ["outcome"],
)
ANALYZER_LATENCY = _build_metric(
    Histogram,
    "ru_presidio_analyzer_latency_seconds",
    "Presidio Analyzer request latency by safe outcome.",
    ["outcome"],
    buckets=(
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
        10,
        30,
        60,
        120,
        300,
        600,
        1200,
    ),
)
ANALYZER_ENTITIES_DETECTED = _build_metric(
    Counter,
    "ru_presidio_analyzer_entities_detected",
    "Presidio Analyzer detected entities by entity type.",
    ["entity_type"],
)
ANALYZER_CAPACITY_REJECTIONS = _build_metric(
    Counter,
    "ru_presidio_analyzer_capacity_rejections",
    "Presidio Analyzer capacity rejections by bounded reason.",
    ["reason"],
)
ANALYZER_CAPACITY_ACTIVE = _build_metric(
    Gauge,
    "ru_presidio_analyzer_capacity_active",
    "Currently active Analyzer requests in this process.",
)
ANALYZER_CAPACITY_WAITING = _build_metric(
    Gauge,
    "ru_presidio_analyzer_capacity_waiting",
    "Currently queued Analyzer requests in this process.",
)
ANALYZER_FAILURES = _build_metric(
    Counter,
    "ru_presidio_analyzer_failures",
    "Presidio Analyzer failures by bounded reason.",
    ["reason"],
)
ANALYZER_NER_FAILURES = _build_metric(
    Counter,
    "ru_presidio_analyzer_ner_failures",
    "Required NER backend failures by bounded phase and class.",
    ["phase", "failure_class"],
)
ANALYZER_NER_INFERENCE = _build_metric(
    Counter,
    "ru_presidio_analyzer_ner_inference",
    "Required NER inference attempts by bounded outcome.",
    ["outcome"],
)
ANALYZER_NER_INFERENCE_LATENCY = _build_metric(
    Histogram,
    "ru_presidio_analyzer_ner_inference_duration_seconds",
    "Required NER inference duration by bounded outcome.",
    ["outcome"],
    buckets=(
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
        10,
        30,
        60,
        120,
        300,
        600,
        1200,
    ),
)
ANALYZER_NER_WINDOWS = _build_metric(
    Histogram,
    "ru_presidio_analyzer_ner_windows_processed",
    "Fully processed NER token windows by bounded outcome.",
    ["outcome"],
    buckets=(0, 1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096),
)
ANALYZER_NER_INPUT_TOKENS = _build_metric(
    Histogram,
    "ru_presidio_analyzer_ner_input_tokens",
    "NER input tokens by bounded outcome.",
    ["outcome"],
    buckets=(0, 128, 384, 1024, 4096, 8192, 50000, 128000, 256000, 512000, 1000000),
)
ANALYZER_QUEUE_WAIT = _build_metric(
    Histogram,
    "ru_presidio_analyzer_queue_wait_seconds",
    "Time waiting for local Analyzer capacity by bounded outcome.",
    ["outcome"],
    buckets=(0, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
ANALYZER_PHASE_LATENCY = _build_metric(
    Histogram,
    "ru_presidio_analyzer_phase_duration_seconds",
    "Analyzer computation phase duration by bounded phase and outcome.",
    ["phase", "outcome"],
    buckets=(
        0.001,
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
        10,
        30,
        60,
        120,
        300,
        600,
        1200,
    ),
)
ANALYZER_INPUT_CHARACTERS = _build_metric(
    Histogram,
    "ru_presidio_analyzer_input_characters",
    "Analyzer input size in characters.",
    buckets=(0, 1024, 8192, 50000, 128000, 256000, 512000, 1000000, 2000000, 4000000),
)
ANALYZER_MERGE_DECISIONS = _build_metric(
    Counter,
    "ru_presidio_analyzer_merge_decisions",
    "Presidio Analyzer overlap decisions by bounded reason and source.",
    ["reason", "winner_source", "loser_source"],
)
ANALYZER_TEXT_CHUNKS = _build_metric(
    Histogram,
    "ru_presidio_analyzer_text_chunks",
    "Outer text chunks planned for one Analyzer request.",
    buckets=(1, 2, 4, 8, 16, 32, 64, 128),
)
ANALYZER_TEXT_CHUNK_CHARACTERS = _build_metric(
    Histogram,
    "ru_presidio_analyzer_text_chunk_characters",
    "Characters in one bounded outer Analyzer text chunk.",
    buckets=(1024, 8192, 32000, 64000, 96000, 128000),
)
ANALYZER_RUNTIME_INFO = _build_metric(
    Gauge,
    "ru_presidio_analyzer_runtime_info",
    "Static Analyzer NER runtime information.",
    ["profile", "precision", "backend"],
)

ANALYZER_REQUEST_ID_HEADER = "X-Ru-LLM-Request-ID"
ANALYZER_TEXT_FIELD_INDEX_HEADER = "X-Ru-LLM-Text-Field-Index"
ANALYSIS_SIGNATURE_SCHEMA = "ru-llm-proxy-analyzer-v1"
ANALYSIS_SIGNATURE_ENV_NAMES = (
    "PRESIDIO_ANALYZER_NER_BATCH_SIZE",
    "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING",
    "PRESIDIO_ANALYZER_DETECT_BARE_INN_BY_CHECKSUM",
    "PRESIDIO_ANALYZER_DETECT_PUBLIC_IPS",
    "PRESIDIO_ANALYZER_INTERNAL_DOMAIN_SUFFIXES",
    "PRESIDIO_ANALYZER_BASE64_POLICY",
)
ANALYSIS_SIGNATURE_DISTRIBUTIONS = (
    "presidio-analyzer",
    "pymorphy3",
    "pymorphy3-dicts-ru",
    "ru-core-news-sm",
    "spacy",
    "tokenizers",
    "numpy",
    "tree-sitter",
    "tree-sitter-javascript",
    "tree-sitter-typescript",
)
_ANALYZER_CORRELATION_CONTEXT: ContextVar[dict[str, str | int]] = ContextVar(
    "ru_llm_proxy_analyzer_correlation",
    default={},
)
_ANALYZER_CANCELLATION_CONTEXT: ContextVar[threading.Event | None] = ContextVar(
    "ru_llm_proxy_analyzer_cancellation",
    default=None,
)


class AnalyzerWorkCancelled(RuntimeError):
    """Raised inside the worker after cooperative request cancellation."""


class AnalyzerClientDisconnected(RuntimeError):
    """Raised after an abandoned HTTP request has stopped its worker."""


def _analysis_source_files() -> tuple[Path, ...]:
    """Return source files whose behavior affects Analyzer findings."""
    root = Path(__file__).resolve().parent
    files = [
        root / "analyzer_server.py",
        root / "entity_types.py",
        root / "model_profiles.py",
        root / "result_merging.py",
        root / "string_spans.py",
        root / "text_chunking.py",
        root / "model_contract.py",
        root / "onnx_artifact.py",
    ]
    for directory in (root / "ner", root / "recognizers"):
        files.extend(sorted(directory.glob("*.py")))
    return tuple(path for path in files if path.is_file())


def _distribution_version(name: str) -> str:
    """Return a stable installed distribution version for the signature."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


def _build_analysis_signature() -> str:
    """Hash the complete non-secret Analyzer behavior contract."""
    root = Path(__file__).resolve().parent
    sources = {}
    for path in _analysis_source_files():
        relative_path = path.relative_to(root).as_posix()
        sources[relative_path] = hashlib.sha256(path.read_bytes()).hexdigest()

    payload = {
        "schema": ANALYSIS_SIGNATURE_SCHEMA,
        "model": {"id": MODEL_ID, "revision": MODEL_REVISION},
        "trusted_export_sha256": (
            hashlib.sha256(EXPORT_MANIFEST_PATH.read_bytes()).hexdigest()
            if EXPORT_MANIFEST_PATH.is_file() else "not-installed"
        ),
        "distributions": {
            name: _distribution_version(name)
            for name in ANALYSIS_SIGNATURE_DISTRIBUTIONS
        },
        "environment": {
            name: (
                ("1" if os.getenv(name, "0").strip() == "1" else "0")
                if name == "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING"
                else os.getenv(name, "")
            )
            for name in ANALYSIS_SIGNATURE_ENV_NAMES
        },
        "sources": sources,
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


ANALYSIS_SIGNATURE = _build_analysis_signature()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Load NER model on startup."""
    _safe_log(
        logging.INFO,
        "presidio_ner_startup_begin",
        model=MODEL_ID,
        revision=MODEL_REVISION,
    )
    try:
        ner_recognizer.load_model()
        runtime = ner_recognizer.runtime_info()
        ANALYZER_RUNTIME_INFO.labels(
            profile=runtime["profile"],
            precision=runtime["precision"],
            backend=runtime["backend"],
        ).set(1)
        _safe_log(
            logging.INFO,
            "presidio_ner_startup_ready",
            model=MODEL_ID,
            revision=MODEL_REVISION,
            state=ner_recognizer.state(),
            warmed_up=ner_recognizer.is_warmed_up(),
            device_profile=runtime["profile"],
            device=runtime["device"],
            precision=runtime["precision"],
            inference_batch_size=runtime["inference_batch_size"],
            model_profile=runtime.get("model_profile", "unknown"),
            o_logit_bias=runtime.get("o_logit_bias", 0.0),
            span_postprocessing=runtime.get("span_postprocessing", "none"),
        )
    except Exception as exc:
        phase = ner_recognizer.failure_phase() or "startup"
        failure_class = ner_recognizer.failure_class() or "startup_failed"
        ANALYZER_FAILURES.labels(reason="ner_startup_failed").inc()
        ANALYZER_NER_FAILURES.labels(
            phase=phase,
            failure_class=failure_class,
        ).inc()
        _safe_log(
            logging.CRITICAL,
            "presidio_ner_startup_failed",
            phase=phase,
            failure_class=failure_class,
            model=MODEL_ID,
            revision=MODEL_REVISION,
            **ner_recognizer.startup_failure_details(exc),
        )
        raise RuntimeError(
            "CPU Triton NER is required but failed to load. "
            "Refusing to start Presidio Analyzer."
        ) from None
    try:
        yield
    finally:
        await asyncio.to_thread(ner_recognizer.close)


app = FastAPI(title="Presidio Analyzer (ru-llm-proxy)", lifespan=lifespan)
# Configure NLP engine with Russian spaCy model
nlp_engine_provider = NlpEngineProvider(
    nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "ru", "model_name": "ru_core_news_sm"}],
    }
)
nlp_engine = nlp_engine_provider.create_engine()
# A profile fine-tuned to replace spaCy NER keeps only the spaCy components
# that context words need; a missing component fails startup explicitly.
for spacy_pipe in ACTIVE_PROFILE.spacy_disabled_pipes:
    if spacy_pipe not in nlp_engine.nlp["ru"].pipe_names:
        raise RuntimeError(f"spaCy component {spacy_pipe!r} is not in the ru model")
    nlp_engine.nlp["ru"].disable_pipe(spacy_pipe)
if ACTIVE_PROFILE.spacy_sentencizer:
    nlp_engine.nlp["ru"].add_pipe("sentencizer", first=True)
analyzer = AnalyzerEngine(nlp_engine=nlp_engine)

# The specialized BERT owns these types: generic spaCy predictions otherwise
# mistake instructions for names and override BERT as structural findings.
for recognizer in analyzer.registry.recognizers:
    if isinstance(recognizer, SpacyRecognizer):
        recognizer.supported_entities = [
            entity
            for entity in recognizer.supported_entities
            if entity not in {"PERSON", "ORGANIZATION"}
        ]

# Register custom Russian regex recognizers
for recognizer_cls in ALL_RECOGNIZERS:
    recognizer = recognizer_cls()
    analyzer.registry.add_recognizer(recognizer)
    logger.info(f"Registered recognizer: {recognizer.name}")

# Initialize the required CPU Triton recognizer.
ner_recognizer = TritonNERRecognizer()
capacity_limiter = build_limiter_from_env()
_HEALTH_PROBE_LOCK = asyncio.Lock()
ANALYZER_CAPACITY_ACTIVE.set_function(
    lambda: capacity_limiter.snapshot()["active"]
)
ANALYZER_CAPACITY_WAITING.set_function(
    lambda: capacity_limiter.snapshot()["waiting"]
)
ANALYZER_TRITON_INFLIGHT = _build_metric(
    Gauge, "ru_presidio_triton_local_inflight",
    "Active local inference calls; does not include unknown remote work after connection loss.",
)
ANALYZER_TRITON_INFLIGHT.set_function(lambda: ner_recognizer.transport_snapshot()["local_inflight"])
ANALYZER_NER_READY = _build_metric(
    Gauge, "ru_presidio_ner_ready", "Cached mandatory NER readiness; collection performs no network I/O.",
)
ANALYZER_NER_READY.set_function(lambda: int(ner_recognizer.state() == "ready"))
ANALYZER_TRITON_UNCONFIRMED = _build_metric(
    Gauge, "ru_presidio_triton_unconfirmed_completions",
    "Inference calls with unknown remote completion observed since start, not current remote concurrency.",
)
ANALYZER_TRITON_UNCONFIRMED.set_function(
    lambda: ner_recognizer.transport_snapshot()["inference_completion_unconfirmed_total"]
)


class AnalyzeRequest(BaseModel):
    text: str
    language: str = "ru"
    entities: list[str] | None = None
    score_threshold: float = 0.35
    input_kind: Literal["text", "json_arguments"] = "text"


class AnalyzeResponse(BaseModel):
    text: str
    entities: list[dict]


def _validate_analyzer_correlation(
    request_id: object,
    text_field_index: object,
) -> dict[str, str | int]:
    """Return only canonical bounded internal correlation values."""
    if not isinstance(request_id, str) or not isinstance(text_field_index, str):
        return {}
    try:
        canonical_request_id = str(uuid.UUID(request_id))
    except (ValueError, AttributeError, TypeError):
        return {}
    if request_id.lower() != canonical_request_id:
        return {}
    if len(text_field_index) > 7 or not text_field_index.isascii() or not text_field_index.isdecimal():
        return {}
    field_index = int(text_field_index)
    if not 1 <= field_index <= 1_000_000:
        return {}
    return {
        "request_id": canonical_request_id,
        "text_field_index": field_index,
    }


class AnalyzerAccess:
    """Cover validation failures as well as work performed inside analyze()."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.monotonic_ns()
        headers = Request(scope).headers
        fields = _validate_analyzer_correlation(
            headers.get(ANALYZER_REQUEST_ID_HEADER), headers.get(ANALYZER_TEXT_FIELD_INDEX_HEADER)
        )
        token = current_request_id.set(str(fields.get("request_id") or uuid.uuid4()))
        status = None

        async def respond(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, respond)
        except Exception:
            status = status or 500
            raise
        finally:
            emit(logger, logging.INFO, "http_access", method=scope["method"], status_code=status,
                 duration_ms=(time.monotonic_ns() - started) / 1_000_000, **fields)
            current_request_id.reset(token)


app.add_middleware(AnalyzerAccess)


def _correlation_log_fields() -> dict[str, str | int]:
    """Return a copy of validated request correlation for safe logs."""
    return dict(_ANALYZER_CORRELATION_CONTEXT.get())


@app.get("/api/v1/health")
async def health():
    runtime = ner_recognizer.runtime_info()
    if runtime.get('backend') == 'triton':
        # Probe remote readiness before serving a healthy cache signature. Keep
        # blocking HTTP off the API event loop, including on the first outage.
        if not _HEALTH_PROBE_LOCK.locked():
            async with _HEALTH_PROBE_LOCK:
                await asyncio.to_thread(ner_recognizer.is_ready)
    ner_status = "loaded" if ner_recognizer.is_loaded() else "not_loaded"
    ner_warmed_up = ner_recognizer.is_warmed_up()
    ner_state = ner_recognizer.state()
    payload = {
        "status": "ok" if ner_state == "ready" else "unhealthy",
        "ner": ner_status,
        "ner_state": ner_state,
        "ner_warmed_up": ner_warmed_up,
        "ner_required": True,
        "ner_backend": "triton_onnxruntime",
        "ner_model": MODEL_ID,
        "ner_revision": MODEL_REVISION,
        "ner_onnx_sha256": runtime.get("onnx_sha256"),
        "ner_device_profile": runtime["profile"],
        "ner_device": runtime["device"],
        "ner_precision": runtime["precision"],
        "ner_inference_batch_size": runtime["inference_batch_size"],
        "ner_dynamic_padding": bool(runtime.get("dynamic_padding", False)),
        "analysis_signature": ANALYSIS_SIGNATURE,
        "capacity": capacity_limiter.snapshot(),
        "triton_transport": ner_recognizer.transport_snapshot(),
    }
    if ner_recognizer.failure_phase() is not None:
        payload["ner_failure_phase"] = ner_recognizer.failure_phase()
    if ner_recognizer.failure_class() is not None:
        payload["ner_failure_class"] = ner_recognizer.failure_class()
    if ner_state != "ready":
        return JSONResponse(status_code=503, content=payload, headers={"Retry-After": "5"})
    return payload


@app.get("/metrics")
async def metrics():
    if generate_latest is None:
        return Response(status_code=503, content="prometheus_client unavailable\n")
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/api/v1/analyze", response_model=AnalyzeResponse)
async def analyze(
    request: AnalyzeRequest,
    request_id_header: str | None = Header(
        default=None,
        alias=ANALYZER_REQUEST_ID_HEADER,
    ),
    text_field_index_header: str | None = Header(
        default=None,
        alias=ANALYZER_TEXT_FIELD_INDEX_HEADER,
    ),
    http_request: Request = None,
    analysis_budget_header: str | None = Header(default=None, alias=BUDGET_HEADER),
):
    """Analyze one text field with optional validated internal correlation."""
    correlation = _validate_analyzer_correlation(
        request_id_header,
        text_field_index_header,
    )
    context_token = _ANALYZER_CORRELATION_CONTEXT.set(correlation)
    log_token = current_request_id.set(str(correlation.get("request_id") or current_request_id.get() or uuid.uuid4()))
    try:
        try:
            seconds = parse_budget(analysis_budget_header if isinstance(analysis_budget_header, str)
                                   else os.getenv("PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS", "240"))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="invalid analysis time budget") from None
        with work_scope(seconds=seconds):
            if http_request is None:
                return await _analyze_with_capacity(request)
            try:
                return await _analyze_until_disconnect(
                    request,
                    http_request.is_disconnected,
                )
            except AnalyzerClientDisconnected:
                return Response(status_code=499)
    finally:
        _ANALYZER_CORRELATION_CONTEXT.reset(context_token)
        current_request_id.reset(log_token)


async def _analyze_until_disconnect(
    request: AnalyzeRequest,
    is_disconnected: Callable[[], Awaitable[bool]],
) -> AnalyzeResponse:
    """Stop bounded Analyzer work after its HTTP client disconnects."""
    analysis_task = asyncio.create_task(_analyze_with_capacity(request))
    try:
        while True:
            try:
                return await asyncio.wait_for(
                    asyncio.shield(analysis_task),
                    timeout=0.25,
                )
            except TimeoutError:
                if not await is_disconnected():
                    continue
                analysis_task.cancel()
                with suppress(asyncio.CancelledError):
                    await analysis_task
                raise AnalyzerClientDisconnected from None
    except asyncio.CancelledError:
        analysis_task.cancel()
        with suppress(asyncio.CancelledError):
            await analysis_task
        raise


async def _analyze_with_capacity(request: AnalyzeRequest) -> AnalyzeResponse:
    started_at = time.perf_counter()
    seconds = None if CURRENT_BUDGET.get() is not None else parse_budget(
        os.getenv("PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS", "240"))
    try:
        with work_scope(seconds=seconds):
            return await _analyze_with_capacity_budgeted(request)
    except NERBackendError as error:
        _emit_analyzer_telemetry(request=request, started_at=started_at,
            outcome="analyzer_error", failure_reason="required_ner_unavailable",
            ner_failure_phase=error.phase, ner_failure_class=error.failure_class)
        raise HTTPException(status_code=503, detail={"code": "required_ner_unavailable",
            "phase": error.phase, "failure_class": error.failure_class,
            "retryable": False}) from None


async def _analyze_with_capacity_budgeted(request: AnalyzeRequest) -> AnalyzeResponse:
    """Apply bounded queueing and execute one Analyzer request."""
    started_at = time.perf_counter()
    queue_started_at = time.perf_counter()
    try:
        check_work()
        slot = await capacity_limiter.acquire(timeout_seconds=remaining_seconds())
    except CapacityRejected as e:
        check_work()
        queue_wait_seconds = time.perf_counter() - queue_started_at
        _record_queue_wait(e.reason, queue_wait_seconds)
        _emit_analyzer_telemetry(
            request=request,
            started_at=started_at,
            outcome="overload",
            failure_reason=e.reason,
            queue_wait_seconds=queue_wait_seconds,
        )
        raise HTTPException(
            status_code=e.status_code,
            detail={
                "code": "analyzer_overloaded",
                "reason": e.reason,
                "message": str(e),
                "retry_after_seconds": e.retry_after_seconds,
            },
            headers={"Retry-After": str(e.retry_after_seconds)},
        ) from e

    queue_wait_seconds = time.perf_counter() - queue_started_at
    _record_queue_wait("acquired", queue_wait_seconds)
    try:
        async with slot:
            check_work()
            response = await _run_blocking_analyze(request)
            check_work()
    except asyncio.CancelledError:
        _emit_analyzer_telemetry(
            request=request,
            started_at=started_at,
            outcome="timeout_or_cancelled",
            failure_reason="cancelled",
            queue_wait_seconds=queue_wait_seconds,
        )
        raise
    except NERBackendError as e:
        _emit_analyzer_telemetry(
            request=request,
            started_at=started_at,
            outcome="analyzer_error",
            failure_reason="required_ner_unavailable",
            ner_failure_phase=e.phase,
            ner_failure_class=e.failure_class,
            queue_wait_seconds=queue_wait_seconds,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "required_ner_unavailable",
                "phase": e.phase,
                "failure_class": e.failure_class,
                **({"retryable": False} if e.failure_class in {
                    "analysis_deadline_exceeded", "triton_contract_invalid", "window_boundary_unresolved"} else {}),
            },
            headers=({"Retry-After": "5"} if e.failure_class == "triton_unavailable" else
                     {"Retry-After": str(capacity_limiter.retry_after_seconds)}
                     if e.failure_class == "triton_overloaded" else None),
        ) from None
    except Exception as e:
        _emit_analyzer_telemetry(
            request=request,
            started_at=started_at,
            outcome="analyzer_error",
            failure_reason="internal_error",
            queue_wait_seconds=queue_wait_seconds,
        )
        raise

    entity_counts = _entity_counts_from_response(response)
    _emit_analyzer_telemetry(
        request=request,
        started_at=started_at,
        outcome="success" if entity_counts else "no_entities",
        entity_counts=entity_counts,
        queue_wait_seconds=queue_wait_seconds,
    )
    return response


async def _run_blocking_analyze(request: AnalyzeRequest) -> AnalyzeResponse:
    """Run blocking analyzer work without releasing capacity on cancellation."""
    cancellation_event = threading.Event()
    context_token = _ANALYZER_CANCELLATION_CONTEXT.set(cancellation_event)
    try:
        with work_scope(cancellation=cancellation_event):
            task = asyncio.create_task(asyncio.to_thread(_analyze_sync, request))
    finally:
        _ANALYZER_CANCELLATION_CONTEXT.reset(context_token)
    cancelled = False

    while True:
        try:
            response = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            cancellation_event.set()
            if task.done():
                break
            continue
        except (AnalyzerWorkCancelled, NERInferenceCancelled):
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        except Exception as e:
            if cancelled:
                logger.error(
                    "Analyzer work failed after request cancellation: error_type=%s",
                    type(e).__name__,
                )
                raise asyncio.CancelledError from None
            raise

        if cancelled:
            raise asyncio.CancelledError
        return response

    if task.done():
        try:
            task.result()
        except (AnalyzerWorkCancelled, NERInferenceCancelled):
            pass
        except Exception as e:
            logger.error(
                "Analyzer work failed after request cancellation: error_type=%s",
                type(e).__name__,
            )
    raise asyncio.CancelledError


def _analyze_sync(request: AnalyzeRequest) -> AnalyzeResponse:
    ner_telemetries: list[NERInferenceTelemetry] = []
    ner_telemetry: NERInferenceTelemetry | None = None
    ner_telemetry_recorded = False
    readiness_started_at = time.perf_counter()
    cancellation_event = _ANALYZER_CANCELLATION_CONTEXT.get()

    def capture_ner_telemetry(telemetry: NERInferenceTelemetry) -> None:
        ner_telemetries.append(telemetry)

    # The required model is a service-wide readiness dependency. Never serve a
    # deterministic-only degraded mode after NER has failed.
    try:
        ner_recognizer.require_ready()

        def check():
            _raise_if_cancelled(cancellation_event)

        source_text = request.text
        argument_view = (
            JsonArgumentView.parse(source_text, check)
            if request.input_kind == "json_arguments" else None
        )
        if argument_view is not None:
            request = request.model_copy(update={"text": argument_view.text})

        presidio_entities = request.entities
        if (
            request.entities
            and request.language in nlp_engine.get_supported_languages()
        ):
            # BERT-only categories are outside Presidio's registry. Keep unknown
            # categories in its filter so invalid requests still fail explicitly.
            bert_only_entities = NER_ENTITY_TYPES - set(
                analyzer.get_supported_entities(language=request.language)
            )
            presidio_entities = [
                entity
                for entity in request.entities
                if entity not in bert_only_entities
            ]

        chunks = plan_text_chunks(request.text)
        _record_text_chunk_metrics(chunks)
        results: list[RecognizerResult] = []
        presidio_duration = 0.0
        declared_starts: list[int] = []
        declared_ends: list[int] = []
        if len(chunks) > 1 or _document_base64_cascade_enabled():
            # A declared container can be longer than a chunk or its overlap.
            # Resolve its complete source span before processing local findings.
            # The logistic cascade always runs here, once per document.
            declared_started_at = time.perf_counter()
            try:
                _raise_if_cancelled(cancellation_event)
                results = _analyze_document_base64(request)
                _raise_if_cancelled(cancellation_event)
            except Exception:
                _record_analyzer_phase(
                    "presidio", "failure", time.perf_counter() - declared_started_at,
                )
                raise
            presidio_duration = time.perf_counter() - declared_started_at
            for start, end in sorted(
                (r.start, r.end) for r in results
                if (r.recognition_metadata or {}).get("encoded_container") is True
            ):
                declared_starts.append(start)
                declared_ends.append(max(end, declared_ends[-1] if declared_ends else 0))
            results = [r for r in results if r.score >= request.score_threshold]
        sentence_starts: set[int] = set()
        name_context_needed = not request.entities or bool(
            {"PERSON", "ORGANIZATION"}.intersection(request.entities)
        )
        ner_entities = request.entities
        requested_entities = frozenset(request.entities) if request.entities else None
        boundary_values = BoundaryValues(request.text)
        person_window = (
            PersonWindowBudget() if request.input_kind == "text"
            and (not request.entities or "PERSON" in request.entities) else None
        )
        recheck_enabled = getattr(ner_recognizer, "boundary_recheck_enabled", False) is True
        if request.entities and name_context_needed:
            ner_entities = list(
                dict.fromkeys([*request.entities, "PERSON", "ORGANIZATION"])
            )

        def analyze_ner_chunk(
            chunk_text,
            chunk,
            source_length,
            boundaries,
            protected,
            *,
            field_name=None,
            value_role=VALUE_ROLE_TEXT,
        ):
            check()
            ner_kwargs = dict(
                score_threshold=request.score_threshold,
                entities=ner_entities,
                telemetry_callback=capture_ner_telemetry,
                cancellation_event=cancellation_event,
                boundary_context=BoundaryContext(
                    boundaries, chunk.start, person_window,
                    requested_entities=requested_entities,
                    field_name=field_name,
                    value_role=value_role,
                ),
            )
            if recheck_enabled:
                ner_kwargs["protected_spans"] = protected
            ner_results = ner_recognizer.analyze(chunk_text, **ner_kwargs)
            check()
            return (
                _shift_recognizer_result(result, chunk.start)
                for result in ner_results
                if _is_complete_chunk_result(result, chunk, source_length)
            )

        for chunk in chunks:
            _raise_if_cancelled(cancellation_event)
            chunk_text = request.text[chunk.start : chunk.end]
            presidio_started_at = time.perf_counter()
            try:
                nlp_artifacts = None
                if (
                    name_context_needed
                    and request.language in nlp_engine.get_supported_languages()
                ):
                    nlp_artifacts = nlp_engine.process_text(
                        chunk_text, request.language
                    )
                    sentence_starts.update(
                        chunk.start + token.idx
                        for token in nlp_artifacts.tokens
                        if token.is_sent_start
                    )
                chunk_results = []
                if not request.entities or presidio_entities:
                    chunk_results = analyzer.analyze(
                        text=chunk_text,
                        language=request.language,
                        entities=presidio_entities,
                        score_threshold=request.score_threshold,
                        nlp_artifacts=nlp_artifacts,
                    )
            except Exception:
                presidio_duration += time.perf_counter() - presidio_started_at
                _record_analyzer_phase("presidio", "failure", presidio_duration)
                raise
            presidio_duration += time.perf_counter() - presidio_started_at
            results.extend(
                _shift_recognizer_result(result, chunk.start)
                for result in chunk_results
                if _is_complete_chunk_result(result, chunk, len(request.text))
                and not _is_document_base64_fragment(
                    result, chunk.start, declared_starts, declared_ends,
                )
            )

            if argument_view is None:
                results.extend(analyze_ner_chunk(
                    chunk_text, chunk, len(request.text), boundary_values,
                    tuple((result.start, result.end) for result in chunk_results) if recheck_enabled else (),
                ))

        if argument_view is not None and len(request.text) > MAX_JSON_CHARS:
            # The legacy recognizer only projects small standalone JSON documents.
            started_at = time.perf_counter()
            try:
                for recognizer in getattr(getattr(analyzer, "registry", None), "recognizers", ()):
                    if isinstance(recognizer, JsonStringRecognizer) and recognizer.supported_language == request.language:
                        results.extend(recognizer.analyze_arguments(argument_view, request.entities, check))
            except Exception:
                _record_analyzer_phase("presidio", "failure", presidio_duration + time.perf_counter() - started_at)
                raise
            presidio_duration += time.perf_counter() - started_at

        _record_analyzer_phase(
            "presidio",
            "success",
            presidio_duration,
        )

        if argument_view is not None:
            protected = None
            if recheck_enabled:
                protected = sorted((r.start, r.end) for r in results)
            use_batch = (
                hasattr(ner_recognizer, "analyze_batch")
                and "analyze" not in getattr(ner_recognizer, "__dict__", {})
            )
            pass_window_cache = (
                use_batch
                and isinstance(ner_recognizer, TritonNERRecognizer)
                and "analyze_batch" not in getattr(ner_recognizer, "__dict__", {})
            )
            batch_window_cache: dict[tuple[int, ...], tuple[tuple[str, float], ...]] = {}
            scalar_jobs = []
            scalar_chunk_chars = 0

            def flush_scalar_jobs() -> None:
                nonlocal scalar_chunk_chars
                if not scalar_jobs:
                    return
                check()
                if use_batch:
                    batch_items = [
                        NERBatchItem(
                            text=value[chunk.start:chunk.end],
                            protected_spans=chunk_spans if recheck_enabled else None,
                            boundary_context=BoundaryContext(
                                boundaries,
                                chunk.start,
                                person_window,
                                requested_entities=requested_entities,
                                field_name=scalar_field_name,
                                value_role=scalar_value_role,
                            ),
                        )
                        for _offsets, value, chunk, boundaries, chunk_spans, scalar_field_name, scalar_value_role in scalar_jobs
                    ]
                    batch_kwargs = dict(
                        score_threshold=request.score_threshold,
                        entities=ner_entities,
                        telemetry_callback=capture_ner_telemetry,
                        cancellation_event=cancellation_event,
                    )
                    if pass_window_cache:
                        batch_kwargs["window_cache"] = batch_window_cache
                    batch_results = ner_recognizer.analyze_batch(batch_items, **batch_kwargs)
                    check()
                    if (
                        not isinstance(batch_results, (list, tuple))
                        or len(batch_results) != len(batch_items)
                    ):
                        raise NERProcessingError(
                            phase="postprocessing",
                            failure_class="span_postprocessing_failed",
                        )
                    for (_offsets, value, chunk, _boundaries, _chunk_spans, _field_name, _value_role), item_results in zip(
                        scalar_jobs, batch_results
                    ):
                        check()
                        if not isinstance(item_results, (list, tuple)):
                            raise NERProcessingError(
                                phase="postprocessing",
                                failure_class="span_postprocessing_failed",
                            )
                        chunk_len = chunk.end - chunk.start
                        value_len = len(value)
                        for raw_result in item_results:
                            check()
                            if (
                                not isinstance(raw_result, RecognizerResult)
                                or not isinstance(raw_result.entity_type, str)
                                or not raw_result.entity_type
                                or type(raw_result.start) is not int
                                or type(raw_result.end) is not int
                                or type(raw_result.score) not in (int, float)
                                or not math.isfinite(raw_result.score)
                                or not 0.0 <= raw_result.score <= 1.0
                                or (
                                    raw_result.recognition_metadata is not None
                                    and not isinstance(raw_result.recognition_metadata, dict)
                                )
                            ):
                                raise NERProcessingError(
                                    phase="postprocessing",
                                    failure_class="span_postprocessing_failed",
                                )
                            coords_valid = (
                                0 <= chunk.start + raw_result.start < chunk.start + raw_result.end <= value_len
                                if is_boundary_container(raw_result)
                                else 0 <= raw_result.start < raw_result.end <= chunk_len
                            )
                            if not coords_valid:
                                raise NERProcessingError(
                                    phase="postprocessing",
                                    failure_class="span_postprocessing_failed",
                                )
                    for (offsets, value, chunk, _boundaries, _chunk_spans, _field_name, _value_role), ner_results in zip(
                        scalar_jobs, batch_results
                    ):
                        check()
                        for raw_result in ner_results:
                            check()
                            if not _is_complete_chunk_result(raw_result, chunk, len(value)):
                                continue
                            result = _shift_recognizer_result(raw_result, chunk.start)
                            if not 0 <= result.start < result.end <= len(value):
                                raise NERProcessingError(
                                    phase="postprocessing",
                                    failure_class="span_postprocessing_failed",
                                )
                            result.start, result.end = offsets[result.start], offsets[result.end]
                            results.append(result)
                else:
                    for offsets, value, chunk, boundaries, chunk_spans, scalar_field_name, scalar_value_role in scalar_jobs:
                        check()
                        for result in analyze_ner_chunk(
                            value[chunk.start:chunk.end], chunk, len(value), boundaries, chunk_spans,
                            field_name=scalar_field_name,
                            value_role=scalar_value_role,
                        ):
                            check()
                            if not 0 <= result.start < result.end <= len(value):
                                raise NERProcessingError(
                                    phase="postprocessing",
                                    failure_class="span_postprocessing_failed",
                                )
                            result.start, result.end = offsets[result.start], offsets[result.end]
                            results.append(result)
                scalar_jobs.clear()
                scalar_chunk_chars = 0

            try:
                for scalar in argument_view.scalars:
                    check()
                    offsets = scalar.compact_offsets
                    value = scalar.decoded
                    if value is None and scalar.is_number:
                        value = request.text[offsets[0]:offsets[-1]]
                    if not value or not value.strip():
                        continue
                    boundaries = BoundaryValues(value, confirmed_value=True)
                    scalar_value_role = (
                        VALUE_ROLE_JSON_KEY if scalar.is_key else VALUE_ROLE_JSON_VALUE
                    )
                    scalar_field_name = scalar.key if not scalar.is_key else None
                    for chunk in plan_text_chunks(value):
                        check()
                        chunk_spans = () if protected is None else tuple(
                            (bisect_left(offsets, left) - chunk.start,
                             bisect_left(offsets, right) - chunk.start)
                            for left, right in protected
                            if offsets[chunk.start] <= left < right <= offsets[chunk.end]
                        )
                        chunk_len = chunk.end - chunk.start
                        if scalar_jobs and (
                            len(scalar_jobs) >= ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS
                            or scalar_chunk_chars + chunk_len > ANALYZER_JSON_SCALAR_CHUNK_MAX_CHARS
                        ):
                            flush_scalar_jobs()
                        scalar_jobs.append(
                            (offsets, value, chunk, boundaries, chunk_spans, scalar_field_name, scalar_value_role)
                        )
                        scalar_chunk_chars += chunk_len
                flush_scalar_jobs()
            finally:
                scalar_jobs.clear()
                batch_window_cache.clear()

        check()
        # Record one aggregate NER event even when large input used many chunks.
        ner_telemetry = _aggregate_ner_telemetry(ner_telemetries)
        if ner_telemetry is not None:
            _record_ner_inference(ner_telemetry)
            ner_telemetry_recorded = True

        # A concurrent inference may have latched the shared backend as failed.
        ner_recognizer.require_ready()

        # 3. Merge overlaps using source-specific confidence contracts.
        merge_started_at = time.perf_counter()
        merge_kwargs = dict(requested_entities=request.entities,
                            score_threshold=request.score_threshold, sentence_starts=sentence_starts)
        if argument_view is not None:
            merge_kwargs["argument_view"] = argument_view
        try:
            merge_outcome = merge_results(request.text, results, **merge_kwargs)
            if person_window is not None and person_window.used:
                control = [r for r in results
                           if (r.recognition_metadata or {}).get(NER_PERSON_CONTROL_KEY)]
                if control:
                    prior = merge_results(request.text, [r for r in results if r not in control],
                                          **merge_kwargs).results
                    if not span_coverage_preserved([*prior, *control], merge_outcome.results):
                        raise NERProcessingError(phase="postprocessing",
                                                 failure_class="span_postprocessing_failed")
        except Exception:
            _record_analyzer_phase(
                "merge",
                "failure",
                time.perf_counter() - merge_started_at,
            )
            raise
        _record_analyzer_phase(
            "merge",
            "success",
            time.perf_counter() - merge_started_at,
        )
        _record_merge_metrics(merge_outcome.decisions)
        if not boundary_coverage_preserved(
            results, merge_outcome.results, requested_entities=request.entities,
            score_threshold=request.score_threshold,
        ):
            raise NERProcessingError(phase="postprocessing",
                                     failure_class="span_postprocessing_failed")
        source_evidence = results
        results = merge_outcome.results
        # Independent structural evidence is additive and runs only after every
        # required backend/boundary check succeeded. It cannot hide a NER error.
        results, organization_decisions = add_organization_field_coverage(
            request.text, results, requested_entities=request.entities,
            score_threshold=request.score_threshold, check=check,
        )
        _record_merge_metrics(organization_decisions)
        results, numbered_decisions = add_numbered_name_field_coverage(
            request.text, results, requested_entities=request.entities,
            score_threshold=request.score_threshold, check=check,
        )
        _record_merge_metrics(numbered_decisions)
        # Required positive-evidence checks above use the original ranges.
        # Raw numbered-source records have display syntax outside their values,
        # analogous to JSON syntax removed by argument_view.project below.
        if argument_view is None:
            results, _layout_proof = project_numbered_person_layout(
                request.text, results, source_evidence=source_evidence, check=check,
            )

        projected = []
        for result in results:
            check()
            try:
                spans = (
                    tuple(argument_view.project(result.start, result.end))
                    if argument_view is not None else ((result.start, result.end),)
                )
                if not spans:
                    raise ValueError("JSON finding has no scalar coverage")
            except ValueError as error:
                raise NERProcessingError(phase="postprocessing", failure_class="span_postprocessing_failed") from error
            for start, end in spans:
                projected.append((start, end, result))
        if argument_view is not None:
            # Distinct compact fragments can touch the same source escape.
            # Keep their union so the guardrail cannot drop an uncovered tail.
            aligned = []
            for start, end, result in sorted(projected, key=lambda item: (item[0], -item[1])):
                check()
                if aligned and start < aligned[-1][1]:
                    left, right, winner = aligned[-1]
                    aligned[-1] = (left, max(right, end), winner)
                else:
                    aligned.append((start, end, result))
            projected = aligned
        entities = [
            {"entity_type": result.entity_type, "start": start, "end": end,
             "score": result.score, "text": source_text[start:end]}
            for start, end, result in projected
        ]
        return AnalyzeResponse(text=source_text, entities=entities)
    except NERBackendError as error:
        ner_telemetry = _aggregate_ner_telemetry(ner_telemetries)
        if ner_telemetry is None or ner_telemetry.outcome in {"success", "skipped"}:
            ner_telemetry = NERInferenceTelemetry(
                outcome=(
                    "failure"
                    if isinstance(error, NERProcessingError)
                    else "unavailable"
                ),
                duration_seconds=(
                    ner_telemetry.duration_seconds
                    if ner_telemetry is not None
                    else max(0.0, time.perf_counter() - readiness_started_at)
                ),
                windows_processed=max(
                    error.windows_processed,
                    ner_telemetry.windows_processed
                    if ner_telemetry is not None
                    else 0,
                ),
                input_tokens=(
                    ner_telemetry.input_tokens
                    if ner_telemetry is not None
                    else 0
                ),
                failure_phase=error.phase,
                failure_class=error.failure_class,
            )
        raise
    finally:
        if ner_telemetry is not None and not ner_telemetry_recorded:
            _record_ner_inference(ner_telemetry)


def _raise_if_cancelled(cancellation_event: threading.Event | None) -> None:
    check_work()
    """Stop bounded worker work at the next safe chunk or batch boundary."""
    if cancellation_event is not None and cancellation_event.is_set():
        raise AnalyzerWorkCancelled("Analyzer request was cancelled")


def _analyze_document_base64(request: AnalyzeRequest) -> list[RecognizerResult]:
    """Resolve complete Base64 spans through the configured language registry."""
    results = []
    registry = getattr(analyzer, "registry", None)
    for recognizer in getattr(registry, "recognizers", ()):
        if (
            isinstance(recognizer, Base64DataRecognizer)
            and recognizer.supported_language == request.language
            and (not request.entities or set(request.entities).intersection(recognizer.supported_entities))
        ):
            # Keep excluded typed spans until merge applies the request filter;
            # their fragments must not be reinterpreted as untyped Base64.
            results.extend(recognizer.analyze_document(request.text, recognizer.supported_entities))
    return results


def _document_base64_cascade_enabled() -> bool:
    registry = getattr(analyzer, "registry", None)
    return any(
        isinstance(recognizer, Base64DataRecognizer) and recognizer.policy == "logistic"
        for recognizer in getattr(registry, "recognizers", ())
    )


def _is_document_base64_fragment(
    result: RecognizerResult,
    offset: int,
    declared_starts: list[int],
    declared_ends: list[int],
) -> bool:
    """Suppress local Base64 interpretations overlapping a declared container."""
    if not declared_starts:
        return False
    metadata = result.recognition_metadata or {}
    if metadata.get(RecognizerResult.RECOGNIZER_NAME_KEY) != "Base64DataRecognizer":
        return False
    index = bisect_left(declared_starts, offset + result.end) - 1
    return index >= 0 and declared_ends[index] > offset + result.start


def _shift_recognizer_result(
    result: RecognizerResult,
    offset: int,
) -> RecognizerResult:
    """Translate one chunk-local Presidio result to source-text offsets."""
    if offset == 0:
        return result
    return RecognizerResult(
        entity_type=result.entity_type,
        start=result.start + offset,
        end=result.end + offset,
        score=result.score,
        analysis_explanation=result.analysis_explanation,
        recognition_metadata=dict(result.recognition_metadata or {}),
    )


def _is_complete_chunk_result(
    result: RecognizerResult,
    chunk: TextChunk,
    source_length: int,
) -> bool:
    """Reject candidates truncated by an artificial outer chunk boundary."""
    if is_boundary_container(result):
        return 0 <= chunk.start + result.start < chunk.start + result.end <= source_length
    if chunk.start > 0 and result.start <= 0:
        return False
    if chunk.end < source_length and result.end >= chunk.length:
        return False
    return True


def _aggregate_ner_telemetry(
    telemetry_items: list[NERInferenceTelemetry],
) -> NERInferenceTelemetry | None:
    """Combine per-chunk NER measurements into one request-scoped event."""
    if not telemetry_items:
        return None
    failure = next(
        (
            item
            for item in reversed(telemetry_items)
            if item.outcome in {"failure", "unavailable"}
        ),
        None,
    )
    outcomes = {item.outcome for item in telemetry_items}
    outcome = failure.outcome if failure is not None else (
        "skipped" if outcomes == {"skipped"} else "success"
    )
    return NERInferenceTelemetry(
        outcome=outcome,
        duration_seconds=sum(item.duration_seconds for item in telemetry_items),
        windows_processed=sum(item.windows_processed for item in telemetry_items),
        input_tokens=sum(item.input_tokens for item in telemetry_items),
        failure_phase=failure.failure_phase if failure is not None else None,
        failure_class=failure.failure_class if failure is not None else None,
    )


def _record_text_chunk_metrics(chunks: tuple[TextChunk, ...]) -> None:
    """Record bounded outer chunk dimensions without request-derived labels."""
    try:
        ANALYZER_TEXT_CHUNKS.observe(len(chunks))
        for chunk in chunks:
            ANALYZER_TEXT_CHUNK_CHARACTERS.observe(chunk.length)
    except Exception as exc:
        logger.warning(
            "Analyzer text chunk metric recording failed: error_type=%s",
            type(exc).__name__,
        )


def _record_merge_metrics(decisions: tuple[MergeDecision, ...]) -> None:
    """Record bounded merge diagnostics without entity values or offsets."""
    for decision in decisions:
        ANALYZER_MERGE_DECISIONS.labels(
            reason=decision.reason,
            winner_source=decision.winner_source,
            loser_source=decision.loser_source,
        ).inc()


def _record_queue_wait(outcome: str, duration_seconds: float) -> None:
    """Record bounded queue timing without request-derived labels."""
    try:
        ANALYZER_QUEUE_WAIT.labels(outcome=outcome).observe(duration_seconds)
    except Exception as exc:
        logger.warning(
            "Analyzer queue metric recording failed: error_type=%s",
            type(exc).__name__,
        )


def _record_analyzer_phase(
    phase: str,
    outcome: str,
    duration_seconds: float,
) -> None:
    """Record and log one bounded Analyzer computation phase."""
    try:
        ANALYZER_PHASE_LATENCY.labels(
            phase=phase,
            outcome=outcome,
        ).observe(duration_seconds)
    except Exception as exc:
        logger.warning(
            "Analyzer phase metric recording failed: error_type=%s",
            type(exc).__name__,
        )
    _safe_log(
        logging.INFO,
        "presidio_analyzer_phase",
        phase=phase,
        outcome=outcome,
        duration_ms=round(duration_seconds * 1000, 3),
        **_correlation_log_fields(),
    )


def _record_ner_inference(telemetry: NERInferenceTelemetry) -> None:
    """Record bounded NER telemetry without request-derived fields."""
    try:
        ANALYZER_NER_INFERENCE.labels(outcome=telemetry.outcome).inc()
        ANALYZER_NER_INFERENCE_LATENCY.labels(
            outcome=telemetry.outcome,
        ).observe(telemetry.duration_seconds)
        ANALYZER_NER_WINDOWS.labels(outcome=telemetry.outcome).observe(
            telemetry.windows_processed
        )
        ANALYZER_NER_INPUT_TOKENS.labels(outcome=telemetry.outcome).observe(
            telemetry.input_tokens
        )
        if telemetry.outcome in {"failure", "unavailable"}:
            ANALYZER_NER_FAILURES.labels(
                phase=telemetry.failure_phase or "readiness",
                failure_class=telemetry.failure_class or "unexpected_failure",
            ).inc()
    except Exception as exc:
        logger.warning(
            "NER metric recording failed: error_type=%s",
            type(exc).__name__,
        )

    _record_analyzer_phase(
        "ner",
        telemetry.outcome,
        telemetry.duration_seconds,
    )
    fields = {
        "outcome": telemetry.outcome,
        "duration_ms": round(telemetry.duration_seconds * 1000, 3),
        "windows_processed": telemetry.windows_processed,
        "input_tokens": telemetry.input_tokens,
        **_correlation_log_fields(),
    }
    if telemetry.failure_phase is not None:
        fields["failure_phase"] = telemetry.failure_phase
    if telemetry.failure_class is not None:
        fields["failure_class"] = telemetry.failure_class
    _safe_log(logging.INFO, "presidio_ner_inference", **fields)


def _safe_log(level: int, event: str, **fields) -> None:
    """Write structured Analyzer logs without request text or raw entity values."""
    emit(logger, level, event, **fields)


def _entity_counts_from_response(response: AnalyzeResponse) -> dict[str, int]:
    """Return safe entity type counts without values or offsets."""
    counts: dict[str, int] = {}
    for entity in response.entities:
        entity_type = str(entity.get("entity_type") or "UNKNOWN")
        counts[entity_type] = counts.get(entity_type, 0) + 1
    return counts


def _record_analyzer_metrics(
    *,
    outcome: str,
    latency_seconds: float,
    input_characters: int,
    entity_counts: dict[str, int],
    failure_reason: str | None = None,
) -> None:
    """Update low-cardinality Analyzer metrics."""
    ANALYZER_REQUESTS.labels(outcome=outcome).inc()
    ANALYZER_LATENCY.labels(outcome=outcome).observe(latency_seconds)
    ANALYZER_INPUT_CHARACTERS.observe(input_characters)
    for entity_type, count in entity_counts.items():
        ANALYZER_ENTITIES_DETECTED.labels(entity_type=entity_type).inc(count)
    if outcome == "overload":
        ANALYZER_CAPACITY_REJECTIONS.labels(
            reason=failure_reason or "unknown",
        ).inc()
    if outcome in {"timeout_or_cancelled", "analyzer_error"}:
        ANALYZER_FAILURES.labels(reason=failure_reason or "unknown").inc()


def _emit_analyzer_telemetry(
    *,
    request: AnalyzeRequest,
    started_at: float,
    outcome: str,
    entity_counts: dict[str, int] | None = None,
    failure_reason: str | None = None,
    ner_failure_phase: str | None = None,
    ner_failure_class: str | None = None,
    queue_wait_seconds: float = 0.0,
) -> None:
    """Emit one safe telemetry event for an Analyzer request."""
    entity_counts = entity_counts or {}
    latency_seconds = time.perf_counter() - started_at
    _record_analyzer_metrics(
        outcome=outcome,
        latency_seconds=latency_seconds,
        input_characters=len(request.text),
        entity_counts=entity_counts,
        failure_reason=failure_reason,
    )

    fields = {
        "event_id": str(uuid.uuid4()),
        "outcome": outcome,
        "latency_ms": round(latency_seconds * 1000, 3),
        "queue_wait_ms": round(queue_wait_seconds * 1000, 3),
        "input_character_count": len(request.text),
        "text_chunk_count": len(plan_text_chunks(request.text)),
        "entity_count": sum(entity_counts.values()),
        "entity_counts": entity_counts,
        "language": request.language,
        "score_threshold": request.score_threshold,
        "ner": "loaded" if ner_recognizer.is_loaded() else "not_loaded",
        "ner_state": ner_recognizer.state(),
        "capacity": capacity_limiter.snapshot(),
        **_correlation_log_fields(),
    }
    if failure_reason is not None:
        fields["failure_reason"] = failure_reason
    if ner_failure_phase is not None:
        fields["ner_failure_phase"] = ner_failure_phase
    if ner_failure_class is not None:
        fields["ner_failure_class"] = ner_failure_class
    _safe_log(logging.INFO, "presidio_analyzer_request", **fields)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PRESIDIO_ANALYZER_PORT", "5001"))
    workers = int(os.getenv("PRESIDIO_ANALYZER_WORKERS", "1"))
    uvicorn.run("analyzer_server:app", host="0.0.0.0", port=port, workers=workers)
