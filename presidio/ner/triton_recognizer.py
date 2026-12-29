"""Presidio token classification through the verified CPU Triton service."""

from __future__ import annotations

import logging
from ru_llm_logging import emit
import json
import os
import re
import threading
import time

import numpy as np
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from presidio_analyzer import RecognizerResult

from result_merging import (
    DETECTION_SOURCE_METADATA_KEY,
    NER_MODEL_METADATA_KEY,
    SOURCE_NER,
    NER_BOUNDARY_CONTAINER_KEY,
    NER_BOUNDARY_FALLBACK_KEY,
    NER_PERSON_CONTROL_KEY,
    name_context_evidence,
)

try:
    from entity_types import NER_ENTITY_TYPES
except ImportError:
    from presidio.entity_types import NER_ENTITY_TYPES

from .decoding import classify_logits
from .span_postprocessing import expand_value_spans_with_evidence, postprocess_spans
from .boundary_recheck import (
    RECHECK_SHELL_PROMPT, confirmed_prompt_edges, prediction_key, resolve_recheck,
)
from .backend_settings import resolve_backend
from .work_budget import check_work, remaining_seconds, work_scope
from .text_processing import TokenWindow, complete_word_edges, normalize_for_ner, plan_token_windows
from .boundary_values import BoundaryContext, BoundaryValues, VALUE_ROLE_TEXT

try:
    from model_artifact import (
        ModelManifest,
        load_and_verify_runtime_artifact,
    )
except ImportError:
    from presidio.model_artifact import (
        ModelManifest,
        load_and_verify_runtime_artifact,
    )

try:
    from model_contract import (
        DYNAMIC_PADDING_ENV,
        bucket_sequence_length,
        parse_dynamic_padding,
    )
except ImportError:
    from presidio.model_contract import (
        DYNAMIC_PADDING_ENV,
        bucket_sequence_length,
        parse_dynamic_padding,
    )

try:
    from model_profiles import (
        NERModelProfile,
        parse_o_logit_bias,
        parse_span_postprocessing,
        resolve_profile,
    )
except ImportError:
    from presidio.model_profiles import (
        NERModelProfile,
        parse_o_logit_bias,
        parse_span_postprocessing,
        resolve_profile,
    )


logger = logging.getLogger(__name__)

# One pinned artifact; runtime selection settings are removed in the next stage.
ACTIVE_PROFILE: NERModelProfile = resolve_profile()
MODEL_ID = ACTIVE_PROFILE.model_id
MODEL_REVISION = ACTIVE_PROFILE.revision
MODEL_ARCHITECTURE = "BertForTokenClassification"
O_LABEL_ID = 0
MAX_CONTENT_TOKENS = 512
WINDOW_OVERLAP_TOKENS = 64
WINDOW_BOUNDARY_SEARCH_TOKENS = 64
PERSON_CONTROL_WINDOW_TOKENS = 320
PERSON_CONTROL_MARGIN_TOKENS = 64
PERSON_CONTROL_MIN_BUDGET_SECONDS = 0.05
DEFAULT_INFERENCE_BATCH_SIZE = 4
INFERENCE_BATCH_SIZE_ENV = "PRESIDIO_ANALYZER_NER_BATCH_SIZE"

EXPECTED_ID2LABEL = {
    0: "O",
    1: "B-PERSON",
    2: "I-PERSON",
    3: "B-LOCATION",
    4: "I-LOCATION",
    5: "B-ORGANIZATION",
    6: "I-ORGANIZATION",
    7: "B-LOGIN",
    8: "I-LOGIN",
    9: "B-PASSWORD",
    10: "I-PASSWORD",
    11: "B-AUTH_TOKEN",
    12: "I-AUTH_TOKEN",
    13: "B-SECRET_KEY",
    14: "I-SECRET_KEY",
    15: "B-CONTRACT_NUMBER",
    16: "I-CONTRACT_NUMBER",
}


DEFAULT_BATCH_MAX_LOGICAL_WINDOWS = 128
DEFAULT_BATCH_MAX_TOKENS = 16_384
DEFAULT_BATCH_WINDOW_CACHE_MAX_ENTRIES = 128
DEFAULT_BATCH_WINDOW_CACHE_MAX_TOKENS = 64


@dataclass(frozen=True)
class NERBatchItem:
    """One text fragment submitted to TritonNERRecognizer.analyze_batch."""

    text: str
    protected_spans: tuple[tuple[int, int], ...] | None = None
    boundary_context: BoundaryContext | None = None


class NERConfigurationError(RuntimeError):
    """Raised when the local model does not match the fixed NER contract."""


class NERInferenceCancelled(RuntimeError):
    """Raised when an in-flight request stops between bounded model batches."""


class NERBackendError(RuntimeError):
    """Safe, bounded failure raised by the required NER backend."""

    def __init__(
        self,
        *,
        phase: str,
        failure_class: str,
        windows_processed: int = 0,
    ):
        super().__init__("required NER backend is unavailable")
        self.phase = phase if phase in NER_FAILURE_PHASES else "readiness"
        self.failure_class = (
            failure_class
            if failure_class in NER_FAILURE_CLASSES
            else "unexpected_failure"
        )
        self.windows_processed = max(0, int(windows_processed))


class NERProcessingError(NERBackendError):
    """Raised when a runtime NER processing stage fails."""


class NERUnavailableError(NERBackendError):
    """Raised after the required NER backend entered a failed state."""


NER_STATE_NOT_LOADED = "not_loaded"
NER_STATE_LOADING = "loading"
NER_STATE_WARMING_UP = "warming_up"
NER_STATE_READY = "ready"
NER_STATE_FAILED = "failed"
NER_FAILURE_PHASES = frozenset(
    {
        "artifact_verification",
        "model_validation",
        "model_loading",
        "device_initialization",
        "warmup",
        "readiness",
        "normalization",
        "tokenization",
        "windowing",
        "inference",
        "decoding",
        "offset_mapping",
        "postprocessing",
        "startup",
        "triton_loading",
        "triton_readiness",
    }
)
NER_FAILURE_CLASSES = frozenset(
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
        "span_postprocessing_failed",
        "unexpected_failure",
        "startup_failed",
        "triton_load_failed",
        "triton_unavailable",
        "triton_inference_failed",
        "triton_contract_invalid",
        "triton_overloaded",
        "analysis_deadline_exceeded",
    }
)
NER_INFERENCE_OUTCOMES = frozenset(
    {"success", "skipped", "failure", "unavailable"}
)
NER_REQUEST_SCOPED_FAILURE_CLASSES = frozenset(
    {
        "normalization_failed",
        "tokenizer_failed",
        "window_planning_failed",
        "window_boundary_unresolved",
        "bio_decoding_failed",
        "offset_mapping_failed",
        "span_postprocessing_failed",
        "triton_overloaded",
        "analysis_deadline_exceeded",
    }
)


@dataclass(frozen=True)
class NERInferenceTelemetry:
    outcome: str
    duration_seconds: float
    windows_processed: int
    input_tokens: int = 0
    failure_phase: str | None = None
    failure_class: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in NER_INFERENCE_OUTCOMES:
            raise ValueError("unsupported NER inference outcome")
        if self.duration_seconds < 0:
            raise ValueError("NER inference duration must not be negative")
        if self.windows_processed < 0:
            raise ValueError("NER processed-window count must not be negative")
        if self.input_tokens < 0:
            raise ValueError("NER input-token count must not be negative")
        if (
            self.failure_phase is not None
            and self.failure_phase not in NER_FAILURE_PHASES
        ):
            raise ValueError("unsupported NER failure phase")
        if (
            self.failure_class is not None
            and self.failure_class not in NER_FAILURE_CLASSES
        ):
            raise ValueError("unsupported NER failure class")
        if self.outcome in {"success", "skipped"} and (
            self.failure_phase is not None or self.failure_class is not None
        ):
            raise ValueError("successful NER telemetry cannot contain failure details")


@dataclass(frozen=True)
class TokenPrediction:
    label: str
    start: int
    end: int
    score: float


@dataclass(frozen=True)
class EntityPrediction:
    entity_type: str
    start: int
    end: int
    score: float


@dataclass(frozen=True)
class WindowEntityPrediction:
    entity: EntityPrediction
    window_index: int
    touches_left_boundary: bool
    touches_right_boundary: bool

    @property
    def touches_internal_boundary(self) -> bool:
        return self.touches_left_boundary or self.touches_right_boundary


@dataclass(frozen=True)
class CutWindowCluster:
    """Overlapping predictions whose union lacks a confirmed boundary."""

    envelope: EntityPrediction
    predictions: tuple[WindowEntityPrediction, ...]


@dataclass(frozen=True)
class WindowMerge:
    complete: list[EntityPrediction]
    cut: tuple[CutWindowCluster, ...]


@dataclass(frozen=True)
class NERWindowAnalysis:
    """Window predictions plus bounded workload dimensions."""

    predictions: list[WindowEntityPrediction]
    windows_processed: int
    input_tokens: int
    window_input: tuple[list[int], list[tuple[int, int]], tuple[TokenWindow, ...]] | None = None

    def __iter__(self):
        # Preserve the historical two-value private helper contract in tests.
        yield self.predictions
        yield self.windows_processed


def _normalize_requested_entities(
    entities: Optional[list[str]],
) -> Optional[set[str]]:
    if not entities:
        return None
    return {str(entity).upper() for entity in entities}


def should_run_ner(
    requested_entities: Optional[list[str]],
    score_threshold: float,
) -> bool:
    """Return whether the fixed NER model can contribute to this request."""
    del score_threshold
    normalized = _normalize_requested_entities(requested_entities)
    return normalized is None or bool(normalized & NER_ENTITY_TYPES)


def _split_bio_label(label: str) -> tuple[str, str | None]:
    if label == "O":
        return "O", None
    if "-" not in label:
        return "O", None
    prefix, entity_type = label.split("-", 1)
    if prefix not in {"B", "I"} or entity_type not in NER_ENTITY_TYPES:
        return "O", None
    return prefix, entity_type


def decode_bio_predictions(
    predictions: list[TokenPrediction],
) -> list[EntityPrediction]:
    """Decode token predictions, treating malformed I-tags as new spans."""
    entities: list[EntityPrediction] = []
    current_type: str | None = None
    current_start = 0
    current_end = 0
    current_scores: list[float] = []

    def close_current() -> None:
        nonlocal current_type, current_start, current_end, current_scores
        if current_type is not None:
            entities.append(
                EntityPrediction(
                    entity_type=current_type,
                    start=current_start,
                    end=current_end,
                    score=min(current_scores),
                )
            )
        current_type = None
        current_start = 0
        current_end = 0
        current_scores = []

    for prediction in predictions:
        prefix, entity_type = _split_bio_label(prediction.label)
        if prefix == "O" or prediction.end <= prediction.start:
            close_current()
            continue

        starts_new = prefix == "B" or current_type != entity_type
        if starts_new:
            close_current()
            current_type = entity_type
            current_start = prediction.start
            current_end = prediction.end
            current_scores = [prediction.score]
            continue

        current_end = max(current_end, prediction.end)
        current_scores.append(prediction.score)

    close_current()
    return entities


def _filter_window_predictions(
    predictions: list[WindowEntityPrediction],
    *,
    score_threshold: float,
    requested_entities: Optional[set[str]],
    supporting_name_spans: tuple[tuple[int, int], ...] = (),
    supporting_org_location_spans: tuple[tuple[int, int], ...] = (),
) -> list[WindowEntityPrediction]:
    return [
        prediction
        for prediction in predictions
        if prediction.entity.score >= score_threshold
        and (
            requested_entities is None
            or prediction.entity.entity_type in requested_entities
            or (
                prediction.entity.entity_type == "LOGIN"
                and not prediction.touches_internal_boundary
                and any(
                    start <= prediction.entity.start < prediction.entity.end <= end
                    for start, end in supporting_name_spans
                )
            )
            or (
                prediction.entity.entity_type == "LOCATION"
                and not prediction.touches_internal_boundary
                and any(
                    start <= prediction.entity.start < prediction.entity.end <= end
                    for start, end in supporting_org_location_spans
                )
            )
        )
    ]


def merge_window_predictions(
    predictions: list[WindowEntityPrediction],
) -> WindowMerge:
    """Union same-type evidence and retain clusters that need boundary recovery."""
    grouped: dict[str, list[WindowEntityPrediction]] = {}
    for prediction in predictions:
        grouped.setdefault(prediction.entity.entity_type, []).append(prediction)

    merged: list[EntityPrediction] = []
    cut: list[CutWindowCluster] = []
    for entity_type in sorted(grouped):
        ordered = sorted(
            grouped[entity_type],
            key=lambda item: (
                item.entity.start,
                item.entity.end,
                item.window_index,
                item.touches_left_boundary,
                item.touches_right_boundary,
                item.entity.score,
            ),
        )
        clusters: list[list[WindowEntityPrediction]] = []
        cluster_end = 0
        for prediction in ordered:
            if not clusters or prediction.entity.start >= cluster_end:
                clusters.append([prediction])
                cluster_end = prediction.entity.end
            else:
                clusters[-1].append(prediction)
                cluster_end = max(cluster_end, prediction.entity.end)

        for cluster in clusters:
            start = cluster[0].entity.start
            end = max(item.entity.end for item in cluster)
            score = min(item.entity.score for item in cluster)
            left_confirmed = any(item.entity.start == start and not item.touches_left_boundary
                                 for item in cluster)
            right_confirmed = any(item.entity.end == end and not item.touches_right_boundary
                                  for item in cluster)
            if (not any(not item.touches_internal_boundary for item in cluster)
                    or not left_confirmed or not right_confirmed):
                cut.append(
                    CutWindowCluster(EntityPrediction(entity_type, start, end, score), tuple(cluster))
                )
            else:
                complete = [item.entity for item in cluster
                            if not item.touches_internal_boundary
                            and item.entity.start == start and item.entity.end == end]
                merged.append(EntityPrediction(entity_type, start, end,
                    max(item.score for item in complete) if complete else score))

    return WindowMerge(
        sorted(merged, key=lambda entity: (entity.start, entity.end, entity.entity_type)),
        tuple(cut),
    )


_ORGANIZATION_QUOTES_RE = re.compile(
    r'«[^«»"„“”\r\n]{1,256}»|'
    r'"[^«»"„“”\r\n]{1,256}"|'
    r'„[^«»"„“”\r\n]{1,256}“|'
    r'“[^«»"„“”\r\n]{1,256}”'
)
_LEGAL_FORMS = frozenset({"ООО", "АО", "ПАО", "ОАО", "ЗАО"})


def refine_organization_quotes(
    text: str,
    predictions: list[EntityPrediction],
    *,
    conflicting_predictions: tuple[EntityPrediction, ...] = (),
) -> list[EntityPrediction]:
    """Complete paired quotes, never adding undetected name characters."""
    ordered = sorted(
        list(enumerate(predictions)) + [(-1, entity) for entity in conflicting_predictions],
        key=lambda item: (item[1].start, item[1].end),
    )
    active: list[tuple[int, EntityPrediction]] = []
    consumed: set[int] = set()
    replacements: list[EntityPrediction] = []
    cursor = 0
    for quote in _ORGANIZATION_QUOTES_RE.finditer(text):
        active = [
            (index, entity) for index, entity in active
            if entity.end > quote.start()
        ]
        while cursor < len(ordered) and ordered[cursor][1].start < quote.end():
            index, entity = ordered[cursor]
            if entity.end > quote.start():
                active.append((index, entity))
            cursor += 1
        if not active or any(
            entity.entity_type != "ORGANIZATION" for _, entity in active
        ):
            continue
        start = min(entity.start for _, entity in active)
        end = max(entity.end for _, entity in active)
        if end > quote.end() or (
            start < quote.start()
            and text[start:quote.start()].strip().upper() not in _LEGAL_FORMS
        ):
            continue
        inner_start, inner_end = quote.start() + 1, quote.end() - 1
        if not any(character.isalpha() for character in text[inner_start:inner_end]):
            continue
        covered_end = inner_start
        for _, entity in active:
            gap_end = min(entity.start, inner_end)
            if gap_end > covered_end and text[covered_end:gap_end].strip():
                break
            covered_end = max(covered_end, entity.end)
        else:
            if covered_end < inner_end and text[covered_end:inner_end].strip():
                continue
            consumed.update(index for index, _ in active)
            replacements.append(
                EntityPrediction(
                    "ORGANIZATION",
                    min(start, quote.start()),
                    quote.end(),
                    min(entity.score for _, entity in active),
                )
            )
    return sorted(
        [entity for index, entity in enumerate(predictions) if index not in consumed]
        + replacements,
        key=lambda entity: (entity.start, entity.end, entity.entity_type),
    )


class TritonNERRecognizer:
    """Presidio recognition with a verified tokenizer and CPU Triton execution."""

    def __init__(
        self, *, model_directory: Path | None = None,
        tokenizer: Any | None = None, model: Any | None = None,
        inference_batch_size: int | None = None,
        dynamic_padding: bool | None = None,
        profile: NERModelProfile | None = None,
        o_logit_bias: float | None = None,
        span_postprocessing: str | None = None,
    ):
        if (tokenizer is None) != (model is None):
            raise ValueError("tokenizer and model must be supplied together")
        if inference_batch_size is None:
            try:
                inference_batch_size = int(os.getenv(
                    INFERENCE_BATCH_SIZE_ENV, str(DEFAULT_INFERENCE_BATCH_SIZE)
                ))
            except (TypeError, ValueError) as exc:
                raise ValueError("inference_batch_size must be an integer") from exc
        if not 1 <= inference_batch_size <= 32:
            raise ValueError("inference_batch_size must be between 1 and 32")
        self._dynamic_padding = parse_dynamic_padding(dynamic_padding)
        self._profile = profile if profile is not None else ACTIVE_PROFILE
        self._boundary_recheck = resolve_recheck(self._profile.name)
        self._backend_settings = resolve_backend()
        self._o_logit_bias = parse_o_logit_bias(
            self._profile.o_logit_bias if o_logit_bias is None else o_logit_bias
        )
        self._span_postprocessing = parse_span_postprocessing(
            self._profile.span_postprocessing
            if span_postprocessing is None else span_postprocessing
        )
        self.model_directory = Path(
            model_directory if model_directory is not None else self._profile.directory
        )
        self._tokenizer, self._model = tokenizer, model
        self._manifest: ModelManifest | None = None
        self._inference_batch_size = inference_batch_size
        self._warmed_up = False
        self._state = NER_STATE_NOT_LOADED
        self._failure_phase: str | None = None
        self._failure_class: str | None = None
        self._startup_step: str | None = None
        self._state_lock = threading.RLock()
        self._probe_lock = threading.Lock()
        self._next_probe_at = 0.0
        self._generation = 0
        if self.is_loaded():
            self._validate_runtime_components(tokenizer, model)
            self._warmed_up = True
            self._state = NER_STATE_READY

    def runtime_info(self) -> dict[str, Any]:
        """Return bounded, non-sensitive runtime information."""
        return {
            "profile": "cpu", "device": "cpu", "precision": "fp32",
            "inference_batch_size": self._inference_batch_size,
            "dynamic_padding": self._dynamic_padding,
            "model_profile": self._profile.name, "o_logit_bias": self._o_logit_bias,
            "span_postprocessing": self._span_postprocessing,
            "backend": "triton", "boundary_recheck": self._boundary_recheck,
            "onnx_sha256": getattr(self._model, "graph_digest", None),
        }

    def is_loaded(self) -> bool:
        return self._tokenizer is not None and self._model is not None

    def is_warmed_up(self) -> bool:
        return self._warmed_up

    def is_ready(self) -> bool:
        from .triton_model import CONTROL_SECONDS
        with self._state_lock:
            ready = self._state == NER_STATE_READY and self.is_loaded() and self.is_warmed_up()
            recoverable = self._state == NER_STATE_FAILED and self._failure_class == "triton_unavailable"
            if (not (ready or recoverable) or time.monotonic() < self._next_probe_at
                    or not self._probe_lock.acquire(blocking=False)):
                return ready
            generation = self._generation
        try:
            with work_scope(seconds=CONTROL_SECONDS):
                if hasattr(self._model, "check_contract"):
                    self._model.check_contract()
                elif not self._model.ready():
                    raise NERUnavailableError(phase="triton_readiness", failure_class="triton_unavailable")
                if recoverable:
                    # Synthetic control input only; never repeat a user POST.
                    self._predict_window_entities(normalize_for_ner("Проверка готовности NER.").text)
            with self._state_lock:
                if self._generation == generation:
                    self._state = NER_STATE_READY
                    self._warmed_up = True
                    self._clear_failure()
        except NERInferenceCancelled:
            raise
        except NERBackendError as error:
            if error.failure_class == "analysis_deadline_exceeded":
                # Distinguish a caller's expired budget from an unresponsive
                # service that exhausted the independent control budget.
                check_work()
                self._mark_failed(phase="triton_readiness", failure_class="triton_unavailable", clear_components=False)
            if error.failure_class not in NER_REQUEST_SCOPED_FAILURE_CLASSES:
                self._mark_failed_if_service_wide(error)
            elif recoverable:
                # /ready uses 503 for model-not-ready as well as overload.
                # An unsuccessful control check must not publish ready.
                pass
        except NERConfigurationError:
            self._mark_failed(phase="triton_readiness", failure_class="triton_contract_invalid", clear_components=False)
        except Exception:
            self._mark_failed(phase="triton_readiness", failure_class="unexpected_failure", clear_components=False)
        finally:
            with self._state_lock:
                self._next_probe_at = time.monotonic() + (2.0 if self._state == NER_STATE_READY else 5.0)
            self._probe_lock.release()
        with self._state_lock:
            return self._state == NER_STATE_READY and self.is_loaded() and self.is_warmed_up()

    def state(self) -> str:
        return self._state

    def failure_phase(self) -> str | None:
        return self._failure_phase

    def failure_class(self) -> str | None:
        return self._failure_class

    def require_ready(self) -> None:
        if self.is_ready():
            return
        raise NERUnavailableError(
            phase=self._failure_phase or "readiness",
            failure_class=self._failure_class or "not_ready",
        )

    def _mark_failed(
        self,
        *,
        phase: str,
        failure_class: str,
        clear_components: bool,
    ) -> None:
        with self._state_lock:
            # A concurrent transient failure must not erase a critical latch.
            if (self._state == NER_STATE_FAILED and self._failure_class != "triton_unavailable"
                    and failure_class == "triton_unavailable"):
                return
            if clear_components:
                self._tokenizer = None
                self._model = None
                self._manifest = None
            self._warmed_up = False
            self._state = NER_STATE_FAILED
            self._failure_phase = phase
            self._failure_class = failure_class
            self._generation += 1
            self._next_probe_at = time.monotonic() + 5.0
        emit(logger, logging.ERROR, "presidio_ner_unavailable", phase=phase, failure_class=failure_class)

    def close(self) -> None:
        # ASGI lifespan shutdown runs after active request workers have drained.
        with self._probe_lock:
            model = self._model
            if model is not None and hasattr(model, "close"):
                model.close()

    def transport_snapshot(self) -> dict[str, int]:
        model = self._model
        return model.transport_snapshot() if hasattr(model, "transport_snapshot") else {
            "local_inflight": 0, "inference_completion_unconfirmed_total": 0,
        }

    def _clear_failure(self) -> None:
        self._failure_phase = None
        self._failure_class = None

    def _mark_failed_if_service_wide(self, error: NERBackendError) -> None:
        if error.failure_class in NER_REQUEST_SCOPED_FAILURE_CLASSES:
            return
        self._mark_failed(
            phase=error.phase,
            failure_class=error.failure_class,
            clear_components=False,
        )

    def _set_startup_step(self, step: str) -> None:
        self._startup_step = step

    def startup_failure_details(self, error: Exception) -> dict[str, str]:
        """Preserve the broad failure latch while reporting the failing startup operation."""
        if self._startup_step is None:
            return {}
        if isinstance(error, NERUnavailableError) and error.failure_class == "triton_load_failed":
            error = error.__cause__ or error
        if isinstance(error, NERBackendError):
            cause = error.failure_class
        elif isinstance(error, NERConfigurationError):
            cause = "configuration"
        elif isinstance(error, OSError):
            cause = "io_error"
        elif isinstance(error, ValueError):
            cause = "invalid_value"
        elif isinstance(error, ImportError):
            cause = "dependency_import_failed"
        else:
            cause = "unknown"
        return {"startup_step": self._startup_step, "startup_cause": cause}

    def load_model(self) -> None:
        if self.is_ready():
            return
        if self._state == NER_STATE_FAILED:
            self.require_ready()
        self._state = NER_STATE_LOADING
        self._clear_failure()
        self._startup_step = "artifact"
        try:
            manifest = load_and_verify_runtime_artifact(self.model_directory)
        except Exception:
            self._mark_failed(phase="artifact_verification", failure_class="artifact_invalid",
                              clear_components=True)
            raise
        self._startup_step = "manifest"
        try:
            self._validate_manifest(manifest)
        except Exception:
            self._mark_failed(phase="model_validation", failure_class="manifest_contract_invalid",
                              clear_components=True)
            raise
        self._load_triton(manifest)

    def _postprocess_entities(
        self,
        text: str,
        entities: list[EntityPrediction],
        *,
        field_name: str | None = None,
        value_role: str = VALUE_ROLE_TEXT,
        document_edges: tuple[bool, bool] = (True, True),
    ) -> list[EntityPrediction]:
        """Repair fragmented or partial spans according to the active profile."""
        pp_kwargs: dict[str, Any] = {}
        if field_name is not None:
            pp_kwargs["field_name"] = field_name
        if value_role != VALUE_ROLE_TEXT:
            pp_kwargs["value_role"] = value_role
        if document_edges != (True, True):
            pp_kwargs["document_edges"] = document_edges
        repaired = postprocess_spans(
            text,
            [
                (entity.start, entity.end, entity.entity_type, entity.score)
                for entity in entities
            ],
            self._span_postprocessing,
            **pp_kwargs,
        )
        return [
            EntityPrediction(entity_type=label, start=start, end=end, score=score)
            for start, end, label, score in repaired
        ]

    def _load_triton(self, manifest: ModelManifest) -> None:
        self._startup_step = "imports"
        from .tokenization import ContentTokenizer
        from .triton_model import TritonModel
        model = None
        try:
            self._startup_step = "tokenizer"
            tokenizer = ContentTokenizer(self.model_directory)
            self._startup_step = "local_config"
            config = json.loads((self.model_directory / "config.json").read_text())
            self._startup_step = "triton_client"
            model = TritonModel(
                self._backend_settings,
                manifest,
                config,
                dynamic_padding=self._dynamic_padding,
                startup_step=self._set_startup_step,
            )
            self._startup_step = "runtime_contract"
            self._validate_runtime_components(tokenizer, model)
            if len(tokenizer) != config["vocab_size"]:
                raise NERConfigurationError("Tokenizer vocabulary does not match model config")
            if self._inference_batch_size > model.max_batch_size:
                raise NERConfigurationError("NER batch exceeds Triton maximum batch size")
            self._tokenizer, self._model, self._manifest = tokenizer, model, manifest
            self._state = NER_STATE_WARMING_UP
            self._startup_step = "warmup"
            self._warm_up()
            self._startup_step = None
            self._state = NER_STATE_READY
            logger.info("NER backend=triton model_profile=%s graph_sha256=%s",
                        self._profile.name, model.graph_digest)
        except Exception as exc:
            if model is not None:
                model.close()
            self._mark_failed(phase="triton_loading", failure_class="triton_load_failed",
                              clear_components=True)
            raise NERUnavailableError(phase="triton_loading", failure_class="triton_load_failed") from exc


    def _warm_up(self) -> None:
        if not self.is_loaded():
            raise RuntimeError("cannot warm up an unloaded NER model")
        self._state = NER_STATE_WARMING_UP
        self._warmed_up = False
        self._predict_window_entities(
            normalize_for_ner("Проверка готовности NER.").text
        )
        self._warmed_up = True

    def _validate_manifest(self, manifest: ModelManifest) -> None:
        if (
            manifest.model_id != self._profile.model_id
            or manifest.revision != self._profile.revision
        ):
            raise NERConfigurationError("local NER model identity does not match code")
        if manifest.architecture != MODEL_ARCHITECTURE:
            raise NERConfigurationError("local NER model architecture is unsupported")

    @staticmethod
    def _validate_runtime_components(tokenizer: Any, model: Any) -> None:
        if not getattr(tokenizer, "is_fast", False):
            raise NERConfigurationError("NER requires a fast tokenizer")

        config = getattr(model, "config", None)
        architectures = set(getattr(config, "architectures", None) or [])
        if MODEL_ARCHITECTURE not in architectures:
            raise NERConfigurationError("NER model architecture does not match contract")
        raw_id2label = getattr(config, "id2label", None)
        if not isinstance(raw_id2label, dict):
            raise NERConfigurationError("NER model does not expose id2label")
        try:
            id2label = {int(index): str(label) for index, label in raw_id2label.items()}
        except (TypeError, ValueError) as exc:
            raise NERConfigurationError("NER model id2label is invalid") from exc
        if id2label != EXPECTED_ID2LABEL:
            raise NERConfigurationError("NER model labels do not match contract")

    def analyze(
        self,
        text: str,
        score_threshold: float = 0.35,
        entities: Optional[list[str]] = None,
        telemetry_callback: Callable[[NERInferenceTelemetry], None] | None = None,
        cancellation_event: threading.Event | None = None,
        protected_spans: tuple[tuple[int, int], ...] | None = None,
        boundary_context: BoundaryContext | None = None,
    ) -> list[RecognizerResult]:
        started_at = time.perf_counter()
        if not should_run_ner(entities, score_threshold):
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome="skipped",
                started_at=started_at,
                windows_processed=0,
            )
            return []

        try:
            with work_scope(cancellation=cancellation_event):
                results, windows_processed, input_tokens = self._analyze_required(
                    text,
                    score_threshold=score_threshold,
                    entities=entities,
                    cancellation_event=cancellation_event,
                    protected_spans=protected_spans,
                    boundary_context=boundary_context,
                )
        except NERInferenceCancelled:
            raise
        except NERBackendError as error:
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome=(
                    "failure"
                    if isinstance(error, NERProcessingError)
                    else "unavailable"
                ),
                started_at=started_at,
                windows_processed=error.windows_processed,
                input_tokens=0,
                failure_phase=error.phase,
                failure_class=error.failure_class,
            )
            raise
        except Exception:
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome="failure",
                started_at=started_at,
                windows_processed=0,
                input_tokens=0,
                failure_phase=self.failure_phase() or "readiness",
                failure_class=self.failure_class() or "unexpected_failure",
            )
            raise

        self._emit_inference_telemetry(
            telemetry_callback,
            outcome="success",
            started_at=started_at,
            windows_processed=windows_processed,
            input_tokens=input_tokens,
        )
        return results

    def analyze_batch(
        self,
        items: Sequence[NERBatchItem],
        *,
        score_threshold: float = 0.35,
        entities: Optional[list[str]] = None,
        telemetry_callback: Callable[[NERInferenceTelemetry], None] | None = None,
        cancellation_event: threading.Event | None = None,
        window_cache: dict[tuple[int, ...], tuple[tuple[str, float], ...]] | None = None,
    ) -> list[list[RecognizerResult]]:
        """Analyze multiple independent text items with bounded chunked window batches."""
        started_at = time.perf_counter()
        if not items:
            return []
        if not should_run_ner(entities, score_threshold):
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome="skipped",
                started_at=started_at,
                windows_processed=0,
            )
            return [[] for _ in items]

        try:
            with work_scope(cancellation=cancellation_event):
                results, windows_processed, input_tokens = self._analyze_batch_required(
                    items,
                    score_threshold=score_threshold,
                    entities=entities,
                    cancellation_event=cancellation_event,
                    window_cache=window_cache,
                )
        except NERInferenceCancelled:
            raise
        except NERBackendError as error:
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome=(
                    "failure"
                    if isinstance(error, NERProcessingError)
                    else "unavailable"
                ),
                started_at=started_at,
                windows_processed=error.windows_processed,
                input_tokens=0,
                failure_phase=error.phase,
                failure_class=error.failure_class,
            )
            raise
        except Exception:
            self._emit_inference_telemetry(
                telemetry_callback,
                outcome="failure",
                started_at=started_at,
                windows_processed=0,
                input_tokens=0,
                failure_phase=self.failure_phase() or "readiness",
                failure_class=self.failure_class() or "unexpected_failure",
            )
            raise

        self._emit_inference_telemetry(
            telemetry_callback,
            outcome="success",
            started_at=started_at,
            windows_processed=windows_processed,
            input_tokens=input_tokens,
        )
        return results

    @property
    def boundary_recheck_enabled(self) -> bool:
        return self._boundary_recheck == RECHECK_SHELL_PROMPT

    @staticmethod
    def _emit_inference_telemetry(
        callback: Callable[[NERInferenceTelemetry], None] | None,
        *,
        outcome: str,
        started_at: float,
        windows_processed: int,
        input_tokens: int = 0,
        failure_phase: str | None = None,
        failure_class: str | None = None,
    ) -> None:
        if callback is None:
            return
        telemetry = NERInferenceTelemetry(
            outcome=outcome,
            duration_seconds=max(0.0, time.perf_counter() - started_at),
            windows_processed=max(0, windows_processed),
            input_tokens=max(0, input_tokens),
            failure_phase=failure_phase,
            failure_class=failure_class,
        )
        try:
            callback(telemetry)
        except Exception as exc:
            logger.warning(
                "NER telemetry callback failed: error_type=%s",
                type(exc).__name__,
            )

    def _analyze_required(
        self,
        text: str,
        *,
        score_threshold: float,
        entities: Optional[list[str]],
        cancellation_event: threading.Event | None,
        protected_spans: tuple[tuple[int, int], ...] | None = None,
        boundary_context: BoundaryContext | None = None,
    ) -> tuple[list[RecognizerResult], int, int]:
        _raise_if_cancelled(cancellation_event)
        if self._state == NER_STATE_FAILED:
            self.require_ready()
        if not self.is_ready():
            self.load_model()

        try:
            normalized = normalize_for_ner(text)
        except Exception as exc:
            error = NERProcessingError(
                phase="normalization",
                failure_class="normalization_failed",
                windows_processed=0,
            )
            raise error from exc
        context = boundary_context or BoundaryContext(BoundaryValues(text))
        document_edges = (
            context.offset == 0,
            context.offset + len(text) == len(context.values.text),
        )
        try:
            window_analysis = self._predict_window_entities(
                normalized.text,
                cancellation_event=cancellation_event,
                document_edges=document_edges,
            )
            window_predictions, windows_processed = window_analysis
            input_tokens = getattr(window_analysis, "input_tokens", 0)
        except NERInferenceCancelled:
            raise
        except NERBackendError as error:
            self._mark_failed_if_service_wide(error)
            raise
        except Exception as exc:
            error = NERProcessingError(
                phase="inference",
                failure_class="unexpected_failure",
                windows_processed=0,
            )
            self._mark_failed(
                phase=error.phase,
                failure_class=error.failure_class,
                clear_components=False,
            )
            raise error from exc
        requested_entities = _normalize_requested_entities(entities)
        results, windows_processed = self._finalize_item_predictions(
            normalized,
            window_predictions=window_predictions,
            window_input=getattr(window_analysis, "window_input", None),
            windows_processed=windows_processed,
            score_threshold=score_threshold,
            requested_entities=requested_entities,
            cancellation_event=cancellation_event,
            protected_spans=protected_spans,
            context=context,
            document_edges=document_edges,
        )
        try:
            self.require_ready()
        except NERUnavailableError as error:
            raise NERUnavailableError(
                phase=error.phase,
                failure_class=error.failure_class,
                windows_processed=windows_processed,
            ) from None
        return results, windows_processed, input_tokens

    def _analyze_batch_required(
        self,
        items: Sequence[NERBatchItem],
        *,
        score_threshold: float,
        entities: Optional[list[str]],
        cancellation_event: threading.Event | None,
        window_cache: dict[tuple[int, ...], tuple[tuple[str, float], ...]] | None = None,
    ) -> tuple[list[list[RecognizerResult]], int, int]:
        _raise_if_cancelled(cancellation_event)
        if self._state == NER_STATE_FAILED:
            self.require_ready()
        if not self.is_ready():
            self.load_model()

        max_logical_windows = max(
            1,
            int(getattr(self, "_batch_max_logical_windows", DEFAULT_BATCH_MAX_LOGICAL_WINDOWS)),
        )
        max_tokens = max(
            1,
            int(getattr(self, "_batch_max_tokens", DEFAULT_BATCH_MAX_TOKENS)),
        )
        cache_max_entries = max(
            0,
            int(getattr(self, "_batch_window_cache_max_entries", DEFAULT_BATCH_WINDOW_CACHE_MAX_ENTRIES)),
        )
        cache_max_tokens = max(
            0,
            int(getattr(self, "_batch_window_cache_max_tokens", DEFAULT_BATCH_WINDOW_CACHE_MAX_TOKENS)),
        )
        shared_cache = window_cache if window_cache is not None else {}
        requested_entities = _normalize_requested_entities(entities)

        all_results: list[list[RecognizerResult]] = []
        windows_processed = 0
        input_tokens = 0

        chunk_prepared: list[
            tuple[
                Any,
                BoundaryContext,
                tuple[bool, bool],
                list[int],
                list[tuple[int, int]],
                tuple[TokenWindow, ...],
                tuple[tuple[int, int], ...] | None,
            ]
        ] = []
        chunk_refs: list[list[tuple[TokenWindow, tuple[int, ...]]]] = []
        chunk_unique_windows: dict[tuple[int, ...], tuple[list[int], list[tuple[int, int]]]] = {}
        chunk_unique_keys: list[tuple[int, ...]] = []
        chunk_logical_windows = 0
        chunk_tokens = 0

        def flush_chunk() -> None:
            nonlocal windows_processed, chunk_logical_windows, chunk_tokens
            if not chunk_prepared:
                return
            _raise_if_cancelled(cancellation_event)
            missing_keys = sorted(
                (key for key in chunk_unique_keys if key not in shared_cache),
                key=len,
            )
            chunk_predictions: dict[tuple[int, ...], tuple[tuple[str, float], ...]] = {}
            for batch_start in range(0, len(missing_keys), self._inference_batch_size):
                _raise_if_cancelled(cancellation_event)
                batch_keys = missing_keys[batch_start : batch_start + self._inference_batch_size]
                try:
                    batch_predictions = self._infer_window_batch(
                        [chunk_unique_windows[key][0] for key in batch_keys],
                        [chunk_unique_windows[key][1] for key in batch_keys],
                    )
                except NERBackendError as error:
                    error.windows_processed += windows_processed
                    self._mark_failed_if_service_wide(error)
                    raise
                except NERInferenceCancelled:
                    raise
                except Exception as exc:
                    error = NERProcessingError(
                        phase="inference",
                        failure_class="forward_pass_failed",
                        windows_processed=windows_processed,
                    )
                    self._mark_failed_if_service_wide(error)
                    raise error from exc
                if not isinstance(batch_predictions, (list, tuple)) or len(batch_predictions) != len(batch_keys):
                    error = NERUnavailableError(
                        phase="inference",
                        failure_class="triton_contract_invalid",
                        windows_processed=windows_processed,
                    )
                    self._mark_failed_if_service_wide(error)
                    raise error
                for key, token_predictions in zip(batch_keys, batch_predictions):
                    if not isinstance(token_predictions, (list, tuple)) or len(token_predictions) != len(key):
                        error = NERUnavailableError(
                            phase="inference",
                            failure_class="triton_contract_invalid",
                            windows_processed=windows_processed,
                        )
                        self._mark_failed_if_service_wide(error)
                        raise error
                    # Store only offset-free (label, score) templates so shared windows
                    # can never leak another scalar's character offsets.
                    compact = tuple((pred.label, pred.score) for pred in token_predictions)
                    chunk_predictions[key] = compact
                    if (
                        cache_max_entries > 0
                        and len(shared_cache) < cache_max_entries
                        and len(key) <= cache_max_tokens
                    ):
                        shared_cache[key] = compact
                    windows_processed += 1
                _raise_if_cancelled(cancellation_event)

            chunk_unique_windows.clear()
            chunk_unique_keys.clear()

            for (
                normalized,
                context,
                document_edges,
                item_input_ids,
                item_offsets,
                item_windows,
                protected_spans,
            ), refs in zip(chunk_prepared, chunk_refs):
                _raise_if_cancelled(cancellation_event)
                token_count = len(item_input_ids)
                window_predictions: list[WindowEntityPrediction] = []
                for window, key in refs:
                    _raise_if_cancelled(cancellation_event)
                    template = chunk_predictions.get(key)
                    if template is None:
                        template = shared_cache[key]
                    window_offsets = item_offsets[window.start_token : window.end_token]
                    token_predictions = [
                        TokenPrediction(
                            label=label,
                            start=start,
                            end=end,
                            score=score,
                        )
                        for (label, score), (start, end) in zip(template, window_offsets)
                    ]
                    first_start = item_offsets[window.start_token][0]
                    last_end = item_offsets[window.end_token - 1][1]
                    try:
                        decoded_entities = decode_bio_predictions(token_predictions)
                    except Exception as exc:
                        raise NERProcessingError(
                            phase="decoding",
                            failure_class="bio_decoding_failed",
                            windows_processed=windows_processed,
                        ) from exc
                    for entity in decoded_entities:
                        window_predictions.append(
                            WindowEntityPrediction(
                                entity=entity,
                                window_index=window.index,
                                touches_left_boundary=(
                                    (window.start_token > 0 or not document_edges[0])
                                    and entity.start <= first_start
                                ),
                                touches_right_boundary=(
                                    (window.end_token < token_count or not document_edges[1])
                                    and entity.end >= last_end
                                ),
                            )
                        )
                    _raise_if_cancelled(cancellation_event)
                _raise_if_cancelled(cancellation_event)
                item_results, windows_processed = self._finalize_item_predictions(
                    normalized,
                    window_predictions=window_predictions,
                    window_input=(item_input_ids, item_offsets, item_windows),
                    windows_processed=windows_processed,
                    score_threshold=score_threshold,
                    requested_entities=requested_entities,
                    cancellation_event=cancellation_event,
                    protected_spans=protected_spans,
                    context=context,
                    document_edges=document_edges,
                )
                all_results.append(item_results)

            chunk_prepared.clear()
            chunk_refs.clear()
            chunk_predictions.clear()
            chunk_logical_windows = 0
            chunk_tokens = 0

        for item in items:
            _raise_if_cancelled(cancellation_event)
            try:
                normalized = normalize_for_ner(item.text)
            except Exception as exc:
                raise NERProcessingError(
                    phase="normalization",
                    failure_class="normalization_failed",
                    windows_processed=windows_processed,
                ) from exc
            context = item.boundary_context or BoundaryContext(BoundaryValues(item.text))
            document_edges = (
                context.offset == 0,
                context.offset + len(item.text) == len(context.values.text),
            )
            try:
                item_input_ids, item_offsets, item_windows = self._prepare_window_input(normalized.text)
            except NERInferenceCancelled:
                raise
            except NERBackendError as error:
                error.windows_processed += windows_processed
                self._mark_failed_if_service_wide(error)
                raise
            except Exception as exc:
                error = NERProcessingError(
                    phase="inference",
                    failure_class="unexpected_failure",
                    windows_processed=windows_processed,
                )
                self._mark_failed(
                    phase=error.phase,
                    failure_class=error.failure_class,
                    clear_components=False,
                )
                raise error from exc

            item_window_count = len(item_windows)
            item_token_count = len(item_input_ids)
            input_tokens += item_token_count

            # Oversized single scalar: flush preceding work to preserve order, then reuse
            # the already prepared tokens/offsets/windows through standard bounded inference.
            if item_window_count > max_logical_windows or item_token_count > max_tokens:
                flush_chunk()
                try:
                    window_predictions, item_windows_processed = self._predict_windows(
                        item_input_ids,
                        item_offsets,
                        item_windows,
                        cancellation_event=cancellation_event,
                        document_edges=document_edges,
                    )
                except NERInferenceCancelled:
                    raise
                except NERBackendError as error:
                    error.windows_processed += windows_processed
                    self._mark_failed_if_service_wide(error)
                    raise
                except Exception as exc:
                    error = NERProcessingError(
                        phase="inference",
                        failure_class="unexpected_failure",
                        windows_processed=windows_processed,
                    )
                    self._mark_failed(
                        phase=error.phase,
                        failure_class=error.failure_class,
                        clear_components=False,
                    )
                    raise error from exc
                windows_processed += item_windows_processed
                _raise_if_cancelled(cancellation_event)
                item_results, windows_processed = self._finalize_item_predictions(
                    normalized,
                    window_predictions=window_predictions,
                    window_input=(item_input_ids, item_offsets, item_windows),
                    windows_processed=windows_processed,
                    score_threshold=score_threshold,
                    requested_entities=requested_entities,
                    cancellation_event=cancellation_event,
                    protected_spans=item.protected_spans,
                    context=context,
                    document_edges=document_edges,
                )
                del item_input_ids, item_offsets, item_windows, window_predictions
                all_results.append(item_results)
                continue

            if chunk_prepared and (
                chunk_logical_windows + item_window_count > max_logical_windows
                or chunk_tokens + item_token_count > max_tokens
            ):
                flush_chunk()

            refs: list[tuple[TokenWindow, tuple[int, ...]]] = []
            for window in item_windows:
                window_ids = item_input_ids[window.start_token : window.end_token]
                key = tuple(window_ids)
                if key not in chunk_unique_windows and key not in shared_cache:
                    chunk_unique_windows[key] = (
                        window_ids,
                        item_offsets[window.start_token : window.end_token],
                    )
                    chunk_unique_keys.append(key)
                refs.append((window, key))
            chunk_prepared.append(
                (
                    normalized,
                    context,
                    document_edges,
                    item_input_ids,
                    item_offsets,
                    item_windows,
                    item.protected_spans,
                )
            )
            chunk_refs.append(refs)
            chunk_logical_windows += item_window_count
            chunk_tokens += item_token_count

        flush_chunk()
        if window_cache is None:
            shared_cache.clear()

        if len(all_results) != len(items):
            raise NERProcessingError(
                phase="postprocessing",
                failure_class="span_postprocessing_failed",
                windows_processed=windows_processed,
            )

        try:
            self.require_ready()
        except NERUnavailableError as error:
            raise NERUnavailableError(
                phase=error.phase,
                failure_class=error.failure_class,
                windows_processed=windows_processed,
            ) from None
        return all_results, windows_processed, input_tokens

    def _finalize_item_predictions(
        self,
        normalized: Any,
        *,
        window_predictions: list[WindowEntityPrediction],
        window_input: Any,
        windows_processed: int,
        score_threshold: float,
        requested_entities: set[str] | None,
        cancellation_event: threading.Event | None,
        protected_spans: tuple[tuple[int, int], ...] | None,
        context: BoundaryContext,
        document_edges: tuple[bool, bool],
    ) -> tuple[list[RecognizerResult], int]:
        _raise_if_cancelled(cancellation_event)
        name_contexts = (
            name_context_evidence(normalized.text)
            if requested_entities and requested_entities & {"PERSON", "ORGANIZATION"}
            else ()
        )
        supporting_name_spans = tuple((ctx.start, ctx.end) for ctx in name_contexts)
        supporting_org_location_spans = (
            tuple(
                (ctx.start, ctx.end)
                for ctx in name_contexts
                if ctx.explicit_organization_field
            )
            if requested_entities and "ORGANIZATION" in requested_entities
            else ()
        )
        filtered_predictions = _filter_window_predictions(
            window_predictions,
            score_threshold=score_threshold,
            requested_entities=requested_entities,
            supporting_name_spans=supporting_name_spans,
            supporting_org_location_spans=supporting_org_location_spans,
        )
        boundary_results = []
        try:
            window_merge = merge_window_predictions(filtered_predictions)
        except Exception as exc:
            raise NERProcessingError(
                phase="postprocessing", failure_class="span_postprocessing_failed",
                windows_processed=windows_processed,
            ) from exc
        if window_merge.cut:
            try:
                recovery, extra_windows = self._recover_window_boundaries(
                    normalized.text, window_merge.cut, window_input=window_input,
                    cancellation_event=cancellation_event, document_edges=document_edges,
                )
            except NERBackendError as error:
                error.windows_processed += windows_processed
                self._mark_failed_if_service_wide(error)
                raise
            except NERInferenceCancelled:
                raise
            except Exception as exc:
                error = NERProcessingError(
                    phase="inference", failure_class="unexpected_failure",
                    windows_processed=windows_processed,
                )
                self._mark_failed_if_service_wide(error)
                raise error from exc
            windows_processed += extra_windows
            filtered_recovery = _filter_window_predictions(
                recovery,
                score_threshold=score_threshold,
                requested_entities=requested_entities,
                supporting_name_spans=supporting_name_spans,
                supporting_org_location_spans=supporting_org_location_spans,
            )
            try:
                def crosses_json_boolean(left, right):
                    start, end = normalized.to_original_span(left, right)
                    return isinstance(context.values, BoundaryValues) and context.values.json_boolean_overlaps(
                        context.offset + start, context.offset + end,
                        lambda: _raise_if_cancelled(cancellation_event),
                    )

                if self.boundary_recheck_enabled:
                    input_ids, offsets = (
                        window_input[:2] if window_input else self._tokenize_content(normalized.text)
                    )
                    withdrawn, extra_windows = confirmed_prompt_edges(
                        normalized, input_ids, offsets, window_merge.cut,
                        recovery, protected_spans, self._infer_window_batch,
                        lambda: _raise_if_cancelled(cancellation_event),
                    )
                    windows_processed += extra_windows
                    filtered_predictions = [
                        p for p in filtered_predictions if prediction_key(p) not in withdrawn
                    ]
                window_merge = self._merge_rechecked_window_predictions(
                    normalized.text, filtered_predictions + filtered_recovery,
                    cancellation_event=cancellation_event, document_edges=document_edges,
                    crosses_json_boolean=crosses_json_boolean,
                    field_name=context.field_name,
                    value_role=context.value_role,
                )
                boundary_results, remaining = self._resolve_boundary_values(
                    normalized, window_merge.cut, context,
                    cancellation_event=cancellation_event,
                )
                if len(remaining) == 1:
                    cluster, _ = remaining[0]
                    try:
                        confirmed, extra_windows = self._confirm_boundary_person(
                            normalized, cluster.envelope, context, window_input,
                            score_threshold, cancellation_event,
                        )
                    except NERBackendError as error:
                        self._mark_failed_if_service_wide(error)
                        raise
                    windows_processed += extra_windows
                    if confirmed is not None:
                        boundary_results.append(confirmed)
                        remaining.clear()
                if remaining:
                    typed, remaining = self._resolve_boundary_values(
                        normalized, [cluster for cluster, _ in remaining], context,
                        cancellation_event=cancellation_event, allow_typed_fields=True,
                        requested_entities=requested_entities,
                    )
                    boundary_results.extend(typed)
                for cluster, (start, end) in remaining:
                    _raise_if_cancelled(cancellation_event)
                    for left, right in context.values.fallback_ranges(
                        start, end, lambda: _raise_if_cancelled(cancellation_event),
                    ):
                        boundary_results.append(self._boundary_result(
                            cluster.envelope, left - context.offset, right - context.offset,
                            additive=True,
                        ))
                if remaining:
                    emit(logger, logging.INFO, "presidio_ner_boundary_fallback", cluster_count=len(remaining))
            except NERInferenceCancelled:
                raise
            except NERBackendError as error:
                error.windows_processed += windows_processed
                raise
            except Exception as exc:
                raise NERProcessingError(
                    phase="postprocessing", failure_class="span_postprocessing_failed",
                    windows_processed=windows_processed,
                ) from exc

        entity_predictions = window_merge.complete

        # Window completeness and thresholds are checked before adding punctuation.
        try:
            entity_predictions = refine_organization_quotes(
                normalized.text,
                entity_predictions,
                conflicting_predictions=tuple(
                    prediction.entity
                    for prediction in window_predictions
                    if prediction.entity.entity_type != "ORGANIZATION"
                    and prediction.entity.score >= score_threshold
                ),
            )
        except Exception as exc:
            raise NERProcessingError(
                phase="decoding",
                failure_class="bio_decoding_failed",
                windows_processed=windows_processed,
            ) from exc
        try:
            entity_predictions = self._postprocess_entities(
                normalized.text,
                entity_predictions,
                field_name=context.field_name,
                value_role=context.value_role,
                document_edges=document_edges,
            )
        except Exception as exc:
            error = NERProcessingError(
                phase="postprocessing",
                failure_class="span_postprocessing_failed",
                windows_processed=windows_processed,
            )
            raise error from exc

        results: list[RecognizerResult] = list(boundary_results)
        for entity in entity_predictions:
            try:
                start, end = normalized.to_original_span(entity.start, entity.end)
            except Exception as exc:
                error = NERProcessingError(
                    phase="offset_mapping",
                    failure_class="offset_mapping_failed",
                    windows_processed=windows_processed,
                )
                raise error from exc
            results.append(
                RecognizerResult(
                    entity_type=entity.entity_type,
                    start=start,
                    end=end,
                    score=entity.score,
                    analysis_explanation=None,
                    recognition_metadata={
                        DETECTION_SOURCE_METADATA_KEY: SOURCE_NER,
                        NER_MODEL_METADATA_KEY: self._profile.model_id,
                    },
                )
            )
        results.sort(key=lambda r: (r.start, r.end, r.entity_type))
        return results, windows_processed

    def _boundary_result(self, entity, start, end, *, entity_type=None, additive=False):
        metadata = {
            DETECTION_SOURCE_METADATA_KEY: SOURCE_NER,
            NER_MODEL_METADATA_KEY: self._profile.model_id,
            NER_BOUNDARY_CONTAINER_KEY: True,
        }
        if additive:
            metadata[NER_BOUNDARY_FALLBACK_KEY] = True
        return RecognizerResult(entity_type or entity.entity_type, start, end, entity.score,
                                recognition_metadata=metadata)

    def _resolve_boundary_values(self, normalized, clusters, context, *,
                                 cancellation_event, allow_typed_fields=False,
                                 requested_entities=None):
        results, remaining = [], []
        original = normalized.original
        if clusters and context.values.text[context.offset:context.offset + len(original)] != original:
            raise NERProcessingError(phase="offset_mapping", failure_class="offset_mapping_failed")
        for cluster in clusters:
            _raise_if_cancelled(cancellation_event)
            entity = cluster.envelope
            left, right = normalized.to_original_span(entity.start, entity.end)
            start, end = context.offset + left, context.offset + right
            check = lambda: _raise_if_cancelled(cancellation_event)
            if isinstance(context.values, BoundaryValues) and context.values.json_boolean_overlaps(start, end, check):
                results.extend(
                    self._boundary_result(entity, left - context.offset, right - context.offset, additive=True)
                    for left, right in context.values.fallback_ranges(start, end, check)
                )
                continue
            if allow_typed_fields and isinstance(context.values, BoundaryValues):
                bounds = context.values.resolve(start, end, entity_type=entity.entity_type,
                                                allow_typed_fields=True)
            else:
                bounds = context.values.resolve(start, end, entity_type=entity.entity_type)
            _raise_if_cancelled(cancellation_event)
            if bounds is None or not (0 <= bounds[0] <= start < end <= bounds[1]
                                      <= len(context.values.text)):
                remaining.append((cluster, (start, end)))
                continue
            entity_type = getattr(bounds, "entity_type", entity.entity_type)
            output_entities = context.requested_entities or requested_entities
            if output_entities and entity_type not in output_entities:
                entity_type = entity.entity_type
            results.append(self._boundary_result(
                entity, bounds[0] - context.offset, bounds[1] - context.offset,
                entity_type=entity_type,
            ))
        return results, remaining

    def _confirm_boundary_person(self, normalized, envelope, context, window_input,
                                 score_threshold, cancellation_event):
        budget = context.person_window
        if budget is None or budget.used or window_input is None or envelope.entity_type != "PERSON":
            return None, 0
        start, end = envelope.start, envelope.end
        left, right = normalized.to_original_span(start, end)
        if not context.values.is_plain_text_span(context.offset + left, context.offset + right):
            return None, 0

        _raise_if_cancelled(cancellation_event)
        ids, offsets, windows = window_input
        width = PERSON_CONTROL_WINDOW_TOKENS
        relevant = [i for i, (a, b) in enumerate(offsets) if a < end and start < b]
        if len(ids) < width or not relevant:
            return None, 0
        first, last = relevant[0], relevant[-1]
        lo = min(max(0, (first + last) // 2 - width // 2), len(ids) - width)
        hi = lo + width
        margin = PERSON_CONTROL_MARGIN_TOKENS
        if (first - lo < margin or hi - 1 - last < margin
                or any((w.start_token, w.end_token) == (lo, hi) for w in windows)):
            return None, 0
        view = offsets[lo:hi]
        if (any(not 0 <= a < b <= len(normalized.text) for a, b in view)
                or any(a < x or b < y for (x, y), (a, b) in zip(view, view[1:]))):
            return None, 0
        cursor = start
        for a, b in offsets[first:last + 1]:
            if a > cursor and not normalized.text[cursor:a].isspace():
                return None, 0
            cursor = max(cursor, b)
        if cursor < end and not normalized.text[cursor:end].isspace():
            return None, 0

        _raise_if_cancelled(cancellation_event)
        remaining = remaining_seconds()
        if remaining is not None and remaining < PERSON_CONTROL_MIN_BUDGET_SECONDS:
            return None, 0
        budget.used = True
        try:
            batch = self._infer_window_batch([ids[lo:hi]], [view])
        except NERInferenceCancelled:
            raise
        except NERBackendError:
            _raise_if_cancelled(cancellation_event)
            raise
        except Exception as exc:
            _raise_if_cancelled(cancellation_event)
            raise NERProcessingError(phase="inference", failure_class="forward_pass_failed") from exc
        _raise_if_cancelled(cancellation_event)
        if len(batch) != 1 or [(p.start, p.end) for p in batch[0]] != view:
            raise NERUnavailableError(phase="inference", failure_class="triton_contract_invalid")
        try:
            decoded = decode_bio_predictions(batch[0])
        except Exception as exc:
            raise NERProcessingError(phase="decoding", failure_class="bio_decoding_failed") from exc
        overlap = [e for e in decoded if e.start < end and start < e.end]
        if len(overlap) != 1:
            return None, 1
        entity, = overlap
        if (entity.entity_type != "PERSON" or not score_threshold <= entity.score <= 1
                or not view[0][0] < entity.start <= start < end <= entity.end < view[-1][1]):
            return None, 1
        left, right = normalized.to_original_span(entity.start, entity.end)
        complete = complete_word_edges(
            normalized.original, left, right,
            *normalized.to_original_span(view[0][0], view[-1][1]),
        )
        if complete is None:
            return None, 1
        left, right = complete
        if not context.values.is_plain_text_span(context.offset + left, context.offset + right):
            return None, 1
        return RecognizerResult(
            entity_type="PERSON", start=left, end=right, score=entity.score,
            recognition_metadata={
                DETECTION_SOURCE_METADATA_KEY: SOURCE_NER,
                NER_MODEL_METADATA_KEY: self._profile.model_id,
                NER_BOUNDARY_CONTAINER_KEY: True,
                NER_PERSON_CONTROL_KEY: True,
            },
        ), 1

    def _tokenize_content(
        self,
        text: str,
    ) -> tuple[list[int], list[tuple[int, int]]]:
        encoded = self._tokenizer(
            text,
            add_special_tokens=False,
            padding=False,
            return_attention_mask=False,
            return_offsets_mapping=True,
            truncation=False,
        )
        input_ids = encoded.get("input_ids")
        raw_offsets = encoded.get("offset_mapping")
        if not isinstance(input_ids, list) or any(
            not isinstance(token_id, int) for token_id in input_ids
        ):
            raise NERConfigurationError("NER tokenizer returned invalid input_ids")
        if not isinstance(raw_offsets, list) or len(raw_offsets) != len(input_ids):
            raise NERConfigurationError("NER tokenizer returned invalid offsets")
        try:
            offsets = [
                (int(offset[0]), int(offset[1]))
                for offset in raw_offsets
            ]
        except (TypeError, ValueError, IndexError) as exc:
            raise NERConfigurationError("NER tokenizer offsets are invalid") from exc
        return input_ids, offsets

    def _predict_window_entities(
        self,
        normalized_text: str,
        *,
        cancellation_event: threading.Event | None = None,
        document_edges: tuple[bool, bool] = (True, True),
    ) -> NERWindowAnalysis:
        _raise_if_cancelled(cancellation_event)
        input_ids, offsets, windows = self._prepare_window_input(normalized_text)
        predictions, windows_processed = self._predict_windows(
            input_ids,
            offsets,
            windows,
            cancellation_event=cancellation_event,
            document_edges=document_edges,
        )
        return NERWindowAnalysis(
            predictions=predictions,
            windows_processed=windows_processed,
            input_tokens=len(input_ids),
            window_input=(input_ids, offsets, windows),
        )

    def _prepare_window_input(
        self,
        normalized_text: str,
    ) -> tuple[list[int], list[tuple[int, int]], tuple[TokenWindow, ...]]:
        try:
            input_ids, offsets = self._tokenize_content(normalized_text)
        except Exception as exc:
            raise NERProcessingError(
                phase="tokenization",
                failure_class="tokenizer_failed",
                windows_processed=0,
            ) from exc
        try:
            windows = plan_token_windows(
                normalized_text,
                offsets,
                max_content_tokens=MAX_CONTENT_TOKENS,
                overlap_tokens=WINDOW_OVERLAP_TOKENS,
                boundary_search_tokens=WINDOW_BOUNDARY_SEARCH_TOKENS,
            )
        except Exception as exc:
            raise NERProcessingError(
                phase="windowing",
                failure_class="window_planning_failed",
                windows_processed=0,
            ) from exc
        return input_ids, offsets, windows

    def _predict_windows(
        self,
        input_ids: list[int],
        offsets: list[tuple[int, int]],
        windows: tuple[TokenWindow, ...],
        *,
        cancellation_event: threading.Event | None = None,
        document_edges: tuple[bool, bool] = (True, True),
    ) -> tuple[list[WindowEntityPrediction], int]:
        predictions: list[WindowEntityPrediction] = []
        windows_processed = 0
        token_count = len(input_ids)
        for batch_start in range(0, len(windows), self._inference_batch_size):
            _raise_if_cancelled(cancellation_event)
            batch = windows[
                batch_start : batch_start + self._inference_batch_size
            ]
            try:
                batch_predictions = self._infer_window_batch(
                    [
                        input_ids[window.start_token : window.end_token]
                        for window in batch
                    ],
                    [
                        offsets[window.start_token : window.end_token]
                        for window in batch
                    ],
                )
            except NERBackendError as error:
                error.windows_processed += windows_processed
                raise
            except NERInferenceCancelled:
                raise
            except Exception as exc:
                failure_class = "forward_pass_failed"
                raise NERProcessingError(
                    phase="inference",
                    failure_class=failure_class,
                    windows_processed=windows_processed,
                ) from exc
            for window, token_predictions in zip(batch, batch_predictions):
                _raise_if_cancelled(cancellation_event)
                first_start = offsets[window.start_token][0]
                last_end = offsets[window.end_token - 1][1]
                try:
                    decoded_entities = decode_bio_predictions(token_predictions)
                except Exception as exc:
                    raise NERProcessingError(
                        phase="decoding",
                        failure_class="bio_decoding_failed",
                        windows_processed=windows_processed,
                    ) from exc
                windows_processed += 1
                for entity in decoded_entities:
                    predictions.append(
                        WindowEntityPrediction(
                            entity=entity,
                            window_index=window.index,
                            touches_left_boundary=(
                                (window.start_token > 0 or not document_edges[0])
                                and entity.start <= first_start
                            ),
                            touches_right_boundary=(
                                (window.end_token < token_count or not document_edges[1])
                                and entity.end >= last_end
                            ),
                        )
                    )
            _raise_if_cancelled(cancellation_event)
        return predictions, windows_processed

    def _recover_window_boundaries(
        self,
        normalized_text: str,
        clusters: tuple[CutWindowCluster, ...],
        *,
        window_input=None,
        cancellation_event: threading.Event | None = None,
        document_edges: tuple[bool, bool] = (True, True),
    ) -> tuple[list[WindowEntityPrediction], int]:
        input_ids, offsets, original_windows = window_input or self._prepare_window_input(
            normalized_text
        )
        token_count = len(input_ids)
        if token_count <= MAX_CONTENT_TOKENS:
            return [], 0

        boundary_tokens: set[int] = set()
        for cluster in clusters:
            for prediction in cluster.predictions:
                if not 0 <= prediction.window_index < len(original_windows):
                    continue
                window = original_windows[prediction.window_index]
                if prediction.touches_left_boundary and window.start_token > 0:
                    boundary_tokens.add(window.start_token)
                if (
                    prediction.touches_right_boundary
                    and window.end_token < token_count
                ):
                    boundary_tokens.add(window.end_token)

        original_ranges = {
            (window.start_token, window.end_token) for window in original_windows
        }
        recovery_ranges: set[tuple[int, int]] = set()
        window_size = min(MAX_CONTENT_TOKENS, token_count)
        latest_start = token_count - window_size
        for boundary_token in sorted(boundary_tokens):
            start_token = min(
                max(0, boundary_token - (window_size // 2)),
                latest_start,
            )
            recovery_range = (start_token, start_token + window_size)
            if recovery_range not in original_ranges:
                recovery_ranges.add(recovery_range)

        recovery_windows = tuple(
            TokenWindow(
                index=len(original_windows) + index,
                start_token=start_token,
                end_token=end_token,
            )
            for index, (start_token, end_token) in enumerate(
                sorted(recovery_ranges)
            )
        )
        if not recovery_windows:
            return [], 0
        return self._predict_windows(
            input_ids,
            offsets,
            recovery_windows,
            cancellation_event=cancellation_event,
            document_edges=document_edges,
        )

    def _merge_rechecked_window_predictions(
        self,
        text: str,
        predictions: list[WindowEntityPrediction],
        *,
        cancellation_event: threading.Event | None = None,
        document_edges: tuple[bool, bool] = (True, True),
        crosses_json_boolean: Callable[[int, int], bool] | None = None,
        field_name: str | None = None,
        value_role: str = VALUE_ROLE_TEXT,
    ) -> WindowMerge:
        merged = merge_window_predictions(predictions)
        if not merged.cut:
            return merged
        _raise_if_cancelled(cancellation_event)
        candidates = [
            (entity.start, entity.end, entity.entity_type, entity.score)
            for entity in (cluster.envelope for cluster in merged.cut)
        ]
        # Reuse the existing lexical repair only after shifted inference fails.
        # Every cut edge must expand or have independent syntactic evidence.
        expand_kwargs: dict[str, Any] = {}
        if field_name is not None:
            expand_kwargs["field_name"] = field_name
        if value_role != VALUE_ROLE_TEXT:
            expand_kwargs["value_role"] = value_role
        if document_edges != (True, True):
            expand_kwargs["document_edges"] = document_edges
        try:
            expanded = expand_value_spans_with_evidence(
                text,
                candidates,
                self._span_postprocessing,
                **expand_kwargs,
            )
        except Exception as exc:
            raise NERProcessingError(phase="postprocessing", failure_class="span_postprocessing_failed") from exc
        bounded = []
        for cluster, candidate, repaired in zip(merged.cut, candidates, expanded):
            _raise_if_cancelled(cancellation_event)
            start, end, kind, score = repaired.span
            left, right, original_kind, original_score = candidate
            if not (0 <= start <= left < right <= end <= len(text)
                    and kind == original_kind and score == original_score):
                continue
            if ((start == 0 and not document_edges[0])
                    or (end == len(text) and not document_edges[1])
                    or (start == 0 and end == len(text))):
                continue
            if (any(p.touches_left_boundary for p in cluster.predictions)
                    and start >= left and not repaired.left_confirmed):
                continue
            if (any(p.touches_right_boundary for p in cluster.predictions)
                    and end <= right and not repaired.right_confirmed):
                continue
            if crosses_json_boolean is not None and crosses_json_boolean(start, end):
                continue
            bounded.append(WindowEntityPrediction(
                EntityPrediction(kind, start, end, score),
                min(p.window_index for p in cluster.predictions), False, False,
            ))
        return merge_window_predictions(predictions + bounded) if bounded else merged

    def _infer_window(
        self,
        input_ids: list[int],
        offsets: list[tuple[int, int]],
    ) -> list[TokenPrediction]:
        return self._infer_window_batch([input_ids], [offsets])[0]

    def _infer_window_batch(
        self,
        input_id_batches: list[list[int]],
        offset_batches: list[list[tuple[int, int]]],
    ) -> list[list[TokenPrediction]]:
        """Run one fixed-length CPU Triton request for a batch of windows."""
        if not input_id_batches or len(input_id_batches) != len(offset_batches):
            raise NERConfigurationError("NER batch input is empty or inconsistent")
        prepared_batches: list[list[int]] = []
        token_type_batches: list[list[int]] = []
        special_token_batches: list[list[int]] = []
        window_offset_batches: list[list[tuple[int, int]]] = []
        for input_ids, offsets in zip(input_id_batches, offset_batches):
            if len(input_ids) != len(offsets):
                raise NERConfigurationError("NER ids and offsets do not match")
            prepared_ids = self._tokenizer.build_inputs_with_special_tokens(
                input_ids
            )
            if (
                not isinstance(prepared_ids, list)
                or len(prepared_ids) != len(input_ids) + 2
                or prepared_ids[1:-1] != input_ids
            ):
                raise NERConfigurationError(
                    "NER tokenizer does not implement expected BERT special tokens"
                )
            token_type_ids = self._tokenizer.create_token_type_ids_from_sequences(
                input_ids
            )
            if (
                not isinstance(token_type_ids, list)
                or len(token_type_ids) != len(prepared_ids)
            ):
                raise NERConfigurationError(
                    "NER tokenizer returned invalid token_type_ids"
                )
            special_tokens = [1, *([0] * len(input_ids)), 1]
            window_offsets = [(0, 0), *offsets, (0, 0)]
            prepared_batches.append(prepared_ids)
            token_type_batches.append(token_type_ids)
            special_token_batches.append(special_tokens)
            window_offset_batches.append(window_offsets)

        pad_token_id = getattr(self._tokenizer, "pad_token_id", 0)
        if pad_token_id is None:
            raise NERConfigurationError("NER tokenizer has no padding token")
        maximum_length = max(len(item) for item in prepared_batches)
        if maximum_length > MAX_CONTENT_TOKENS + 2:
            raise NERConfigurationError('Triton window exceeds content-token contract')
        if self._dynamic_padding:
            maximum_length = bucket_sequence_length(
                maximum_length, MAX_CONTENT_TOKENS + 2
            )
        else:
            maximum_length = MAX_CONTENT_TOKENS + 2
        padded_ids = []
        padded_attention = []
        padded_token_types = []
        for prepared_ids, token_type_ids in zip(
            prepared_batches,
            token_type_batches,
        ):
            padding = maximum_length - len(prepared_ids)
            padded_ids.append([*prepared_ids, *([int(pad_token_id)] * padding)])
            padded_attention.append([1] * len(prepared_ids) + [0] * padding)
            padded_token_types.append([*token_type_ids, *([0] * padding)])

        model_inputs = {
            "input_ids": np.asarray(padded_ids, dtype=np.int64),
            "attention_mask": np.asarray(padded_attention, dtype=np.int64),
            "token_type_ids": np.asarray(padded_token_types, dtype=np.int64),
        }
        logits = self._model(**model_inputs).logits
        predicted_ids, predicted_scores = classify_logits(logits, self._o_logit_bias)

        if len(predicted_ids) != len(prepared_batches):
            raise NERConfigurationError("NER model output batch does not match input")

        prediction_batches: list[list[TokenPrediction]] = []
        for batch_index, (window_offsets, special_tokens) in enumerate(
            zip(window_offset_batches, special_token_batches)
        ):
            item_ids = predicted_ids[batch_index]
            item_scores = predicted_scores[batch_index]
            if len(item_ids) < len(special_tokens):
                raise NERConfigurationError(
                    "NER model output length does not match input"
                )
            predictions: list[TokenPrediction] = []
            for index, ((start, end), special) in enumerate(
                zip(window_offsets, special_tokens)
            ):
                if special:
                    continue
                label_id = int(item_ids[index].item())
                try:
                    label = EXPECTED_ID2LABEL[label_id]
                except KeyError as exc:
                    raise NERConfigurationError(
                        "NER model returned unknown label id"
                    ) from exc
                predictions.append(
                    TokenPrediction(
                        label=label,
                        start=int(start),
                        end=int(end),
                        score=float(item_scores[index].item()),
                    )
                )
            prediction_batches.append(predictions)
        return prediction_batches


def _raise_if_cancelled(cancellation_event: threading.Event | None) -> None:
    check_work()
    if cancellation_event is not None and cancellation_event.is_set():
        raise NERInferenceCancelled("NER inference was cancelled")
