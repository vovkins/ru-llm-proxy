"""Three-mode real-Triton integration checks for opt-in NER dynamic sequence padding.

Exercises all three valid (ONNX export, Analyzer padding) combinations on real CPU Triton:
  1. static_fixed:           static ONNX (dims: [514])  + PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=0
  2. dynamic_dynamic:        dynamic ONNX (dims: [-1])  + PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=1
  3. dynamic_fixed_fallback: same dynamic ONNX ([-1])   + PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=0

Verifies:
- verify_triton_export.py contract on all three modes (server geometry from artifact,
  client shape enforcement before HTTP)
- wire-level Triton /infer tensor shapes via real_model_smoke.py
- Analyzer /api/v1/health active flag, ONNX SHA-256, and distinct analysis_signature values
- exact cross-mode parity of classes, boundaries, and coverage on short, multi-bucket,
  long multi-window, and JSON-argument inputs
- end-to-end LiteLLM MASK (provider body + exact restoration + valid JSON) and BLOCK (422 + 0 provider calls)
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

import model_smoke
from check_path_span_proxy import _is_pii_blocked_error
from ner_test_support import (
    IMAGE_TAGS,
    docker,
    identities,
    image_id,
    interruption,
    offline_probe,
    write_report,
)
from presidio.evaluation.account_cases import ACCOUNT_LOGINS, ACCOUNT_NON_VALUES
from presidio.evaluation.corpus import CorpusCase, EntitySpan
from presidio.evaluation.tiny2_comparison import coverage
from presidio.model_contract import DYNAMIC_PADDING_BUCKETS, SEQUENCE_LENGTH, reject_removed_settings

MASTER_KEY = "sk-test-master"
COMPOSE_FILE = ROOT / "tests/e2e/docker-compose.ner-proxy.yml"
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*_[1-9][0-9]*>")
PLACEHOLDER_RUN_RE = re.compile(r"(?:<[A-Z][A-Z0-9_]*_[1-9][0-9]*>)+")


@dataclass(frozen=True)
class ModeSpec:
    name: str
    analyzer_tag: str
    triton_tag: str
    export_tag: str
    dynamic_padding: bool
    artifact_dynamic_sequence: bool
    expected_triton_dim: int


def default_modes() -> tuple[ModeSpec, ...]:
    analyzer_static = os.environ.get("ANALYZER_IMAGE", IMAGE_TAGS["presidio-analyzer"])
    triton_static = os.environ.get("NER_TEST_TRITON_IMAGE", IMAGE_TAGS["ner-triton"])
    export_static = os.environ.get(
        "NER_TEST_EXPORT_STATIC_IMAGE", "ru-llm-proxy-ner-tests:export-static"
    )
    analyzer_dynamic = os.environ.get(
        "NER_TEST_DYNAMIC_ANALYZER_IMAGE", "ru-llm-proxy-ner-tests:analyzer-dynamic"
    )
    triton_dynamic = os.environ.get(
        "NER_TEST_DYNAMIC_TRITON_IMAGE", "ru-llm-proxy-ner-tests:triton-dynamic"
    )
    export_dynamic = os.environ.get(
        "NER_TEST_EXPORT_DYNAMIC_IMAGE", "ru-llm-proxy-ner-tests:export-dynamic"
    )
    return (
        ModeSpec(
            name="static_fixed",
            analyzer_tag=analyzer_static,
            triton_tag=triton_static,
            export_tag=export_static,
            dynamic_padding=False,
            artifact_dynamic_sequence=False,
            expected_triton_dim=SEQUENCE_LENGTH,
        ),
        ModeSpec(
            name="dynamic_dynamic",
            analyzer_tag=analyzer_dynamic,
            triton_tag=triton_dynamic,
            export_tag=export_dynamic,
            dynamic_padding=True,
            artifact_dynamic_sequence=True,
            expected_triton_dim=-1,
        ),
        ModeSpec(
            name="dynamic_fixed_fallback",
            analyzer_tag=analyzer_dynamic,
            triton_tag=triton_dynamic,
            export_tag=export_dynamic,
            dynamic_padding=False,
            artifact_dynamic_sequence=True,
            expected_triton_dim=-1,
        ),
    )


JSON_TOOL_ARGS = {
    "owner": "Олег Волков",
    "organization": "ООО Север",
    "password": "Mix3d-Value!",
    "contract": "OV-2026/81",
    "count": 42,
}

JSON_TOOL_PROTECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "owner": ("Олег Волков",),
    "organization": ("ООО Север",),
    "password": ("Mix3d-Value!",),
    "contract": ("OV-2026/81",),
}

# Multi-window note placing "Марина Орлова" strictly across the W=512 window cut
# (Tiny2 content tokens 511..512 across Window 0 end_token=512; total 603 tokens).
WINDOW_EDGE_NOTE = (
    "сведения " * 510
    + "куратор Марина Орлова, договор OV-2026/77. "
    + "данные " * 80
)

WINDOW_EDGE_TOOL_ARGS = {
    "note": WINDOW_EDGE_NOTE,
    "owner": "Олег Волков",
    "contract": "OV-2026/77",
    "count": 42,
}

WINDOW_EDGE_TOOL_PROTECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "note": ("Марина Орлова", "OV-2026/77"),
    "owner": ("Олег Волков",),
    "contract": ("OV-2026/77",),
}


LOGIN_REGRESSION_CASES: tuple[dict[str, object], ...] = (
    {
        "id": "login_account_short_ivan",
        "text": "Учётная запись: иван.петров.",
        "values": ("иван.петров",),
        "mask": True,
        "block": True,
        "json_tool_args": False,
    },
    {
        "id": "login_account_short_marina",
        "text": "Учётная запись: марина.орлова.",
        "values": ("марина.орлова",),
        "mask": True,
        "block": True,
        "json_tool_args": False,
    },
    {
        "id": "login_account_short_mikhail",
        "text": "Учетная запись: михаил.соколов.",
        "values": ("михаил.соколов",),
        "mask": True,
        "block": True,
        "json_tool_args": False,
    },
    *(
        {
            "id": case_id,
            "text": text,
            "values": (value,),
            "mask": True,
            "block": True,
            "json_tool_args": True,
        }
        for case_id, text, value in ACCOUNT_LOGINS
    ),
    {
        "id": "login_account_indep_env_latin",
        "text": (
            "Журнал проверки доступа без персональных сведений. " * 45
            + "Учётная запись: elena.kuznetsova; роль: auditor."
        ),
        "values": ("elena.kuznetsova",),
        "mask": True,
        "block": False,
        "json_tool_args": False,
    },
    {
        "id": "login_account_indep_env_repeated",
        "text": (
            "Заявка на аудит инфраструктуры.\n"
            "Учетная запись: sergey_volkov\n"
            "Повтор поля — Учётная запись: sergey_volkov."
        ),
        "values": ("sergey_volkov",),
        "mask": True,
        "block": True,
        "json_tool_args": False,
    },
    {
        "id": "login_account_adjacent_field_no_sep",
        "text": "Учётная запись: андрей статус: активен.",
        "values": ("андрей",),
        "mask": True,
        "block": True,
        "json_tool_args": True,
    },
    {
        "id": "login_account_adjacent_multiword_field",
        "text": "Учётная запись: андрей дата регистрации: завтра.",
        "values": ("андрей",),
        "mask": True,
        "block": False,
        "json_tool_args": False,
    },
    {
        "id": "login_account_adjacent_description_field",
        "text": "Учётная запись: андрей описание: служебная.",
        "values": ("андрей",),
        "mask": True,
        "block": False,
        "json_tool_args": False,
    },
    {
        "id": "login_account_adjacent_noun_at_field",
        "text": "Учётная запись: андрей печать документов: разрешена.",
        "values": ("андрей",),
        "mask": True,
        "block": True,
        "json_tool_args": True,
    },
    {
        "id": "login_account_adjacent_noun_adverb_field",
        "text": "Учётная запись: андрей доступ извне: закрыт.",
        "values": ("андрей",),
        "mask": True,
        "block": True,
        "json_tool_args": True,
    },
    {
        "id": "login_account_adjacent_automatic_login_field",
        "text": "Учётная запись: андрей вход автоматически: разрешён.",
        "values": ("андрей",),
        "mask": True,
        "block": True,
        "json_tool_args": True,
    },
    {
        "id": "login_account_value_noun_at_before_status",
        "text": "Учётная запись: благодать статус: активен.",
        "values": ("благодать",),
        "mask": True,
        "block": False,
        "json_tool_args": False,
    },
    {
        "id": "login_account_quoted_stopword",
        "text": 'Учётная запись: "status".',
        "values": ("status",),
        "mask": True,
        "block": False,
        "json_tool_args": False,
        "canary": False,
    },
)

LOGIN_NEGATIVE_CASES: tuple[dict[str, str], ...] = (
    {
        "id": "login_account_neg_prose",
        "text": "Учётная запись заблокирована администратором.",
    },
    {
        "id": "login_account_neg_instruction",
        "text": "Учетная запись: введите имя пользователя в поле ниже.",
    },
    {
        "id": "login_account_neg_status_issued",
        "text": "Учётная запись: выдана.",
    },
    {
        "id": "login_account_neg_prose_with_colon",
        "text": "Учётная запись: успешно создана для сотрудника: доступ активен.",
    },
    {
        "id": "login_account_neg_imperative_description",
        "text": "Учётная запись: прочитайте описание поля: ниже подсказка.",
    },
    {
        "id": "login_account_neg_infinitive_confirm",
        "text": "Учётная запись: подтвердить статус заявки: ниже инструкция.",
    },
    {
        "id": "password_env_placeholder",
        "text": "password=${DB_PASSWORD}",
    },
)

CLEAN_BLOCK_CASES = (
    *ACCOUNT_NON_VALUES,
    ("completion_status", "Статус завершения: Done."),
    ("boolean_property_assignment", "this.Smirnov = true;"),
    ("anonymous_access_status", "Учётная запись: анонимный доступ извне: запрещён."),
)

SSH_FILTER_TEXT = "ssh Reply@go-i-ml-01"

ANALYZE_CORPUS: tuple[dict[str, object], ...] = (
    {
        "id": "short_bucket_32",
        "text": "Клиент Иван Петров подписал договор AB-12345.",
        "values": ("Иван Петров", "AB-12345"),
        "mask": True,
        "block": False,
    },
    {
        "id": "short_identity",
        "text": "Клиент Олег Волков, login=oleg.volkov, пароль=Mix3d-Value!, договор OV-2026/81.",
        "values": ("Олег Волков", "oleg.volkov", "Mix3d-Value!", "OV-2026/81"),
        "mask": True,
        "block": True,
    },
    {
        "id": "short_org",
        "text": "Для ООО Север в Туле заданы AUTH_TOKEN=mixed-auth-token-00073 и SECRET_KEY=mixed-secret-key-00084.",
        "values": ("ООО Север", "Туле", "mixed-auth-token-00073", "mixed-secret-key-00084"),
        "mask": True,
        "block": False,
    },
    {
        "id": "bucket_64",
        "text": (
            "Согласование доступа по заявке. " * 6
            + "Ответственный сотрудник: Ольга Смирнова, ООО Вектор."
        ),
        "values": ("Ольга Смирнова", "ООО Вектор"),
        "mask": False,
        "block": False,
    },
    {
        "id": "bucket_128",
        "text": (
            "Техническое описание внутреннего маршрута без секретных параметров. " * 11
            + "Контакт: Дмитрий Орлов, логин=d.orlov."
        ),
        "values": ("Дмитрий Орлов", "d.orlov"),
        "mask": True,
        "block": False,
    },
    {
        "id": "bucket_256",
        "text": (
            "Протокол проверки сетевой конфигурации для внутреннего стенда без персональных данных. " * 14
            + "Куратор: Сергей Волков, договор OV-2026/81."
        ),
        "values": ("Сергей Волков", "OV-2026/81"),
        "mask": True,
        "block": False,
    },
    {
        "id": "bucket_386",
        "text": (
            "Протокол проверки сетевой конфигурации для внутреннего стенда без персональных данных. " * 26
            + "Ответственный инженер: Павел Морозов, договор OV-2026/92."
        ),
        "values": ("Павел Морозов", "OV-2026/92"),
        "mask": True,
        "block": False,
    },
    {
        "id": "long_doc",
        "text": (
            "Служебная запись без чувствительных значений. " * 90
            + "Ответственный: Анна Соколова."
        ),
        "values": ("Анна Соколова",),
        "mask": True,
        "block": False,
    },
    {
        "id": "json_args",
        "text": json.dumps(JSON_TOOL_ARGS, ensure_ascii=False),
        "input_kind": "json_arguments",
        "values": ("Олег Волков", "ООО Север", "Mix3d-Value!", "OV-2026/81"),
        "mask": False,
        "block": False,
    },
    {
        "id": "window_edge_text",
        "text": WINDOW_EDGE_NOTE,
        "values": ("Марина Орлова", "OV-2026/77"),
        "mask": True,
        "block": True,
    },
    {
        "id": "window_edge_json_args",
        "text": json.dumps(WINDOW_EDGE_TOOL_ARGS, ensure_ascii=False),
        "input_kind": "json_arguments",
        "values": ("Марина Орлова", "Олег Волков", "OV-2026/77"),
        "mask": False,
        "block": False,
    },
)


def measure_corpus_token_counts(tokenizer) -> dict[str, int]:
    """Return actual tokenized content lengths for ANALYZE_CORPUS cases."""
    counts: dict[str, int] = {}
    for case in ANALYZE_CORPUS:
        encoded = tokenizer(str(case["text"]))
        ids = encoded["input_ids"] if isinstance(encoded, dict) else encoded.ids
        counts[str(case["id"])] = len(ids)
    return counts


def verify_window_edge_geometry(
    tokenizer,
    *,
    target_value: str = "Марина Орлова",
    max_content_tokens: int = 512,
    overlap_tokens: int = 64,
    boundary_search_tokens: int = 64,
) -> dict[str, object]:
    """Verify WINDOW_EDGE_NOTE places target_value strictly across Window 0's end boundary."""
    from presidio.ner.text_processing import plan_token_windows

    encoded = tokenizer(WINDOW_EDGE_NOTE)
    offsets = encoded["offset_mapping"]
    windows = plan_token_windows(
        WINDOW_EDGE_NOTE,
        offsets,
        max_content_tokens=max_content_tokens,
        overlap_tokens=overlap_tokens,
        boundary_search_tokens=boundary_search_tokens,
    )
    if len(windows) < 2:
        raise ValueError(f"WINDOW_EDGE_NOTE must span at least 2 windows, got {len(windows)}")
    start_char = WINDOW_EDGE_NOTE.index(target_value)
    end_char = start_char + len(target_value)
    entity_tokens = [
        idx for idx, (tok_start, tok_end) in enumerate(offsets)
        if tok_start < end_char and tok_end > start_char
    ]
    w0_end = windows[0].end_token
    if not entity_tokens or not (entity_tokens[0] < w0_end <= entity_tokens[-1]):
        raise ValueError(
            f"Expected {target_value!r} tokens {entity_tokens} to straddle Window 0 end_token={w0_end}"
        )
    return {
        "total_tokens": len(offsets),
        "window_0_end": w0_end,
        "window_1_start": windows[1].start_token,
        "entity_token_range": [entity_tokens[0], entity_tokens[-1]],
    }


def verify_window_edge_in_image(
    analyzer_image: str,
    *,
    target_value: str = "Марина Орлова",
) -> dict[str, dict[str, object]]:
    """Verify WINDOW_EDGE_NOTE and WINDOW_EDGE_TOOL_ARGS['note'] straddle Window 0 using the pinned image tokenizer."""
    probe_code = "\n".join([
        "import json, sys",
        "from ner.tokenization import ContentTokenizer",
        "from ner.text_processing import normalize_for_ner",
        "from ner.triton_recognizer import (",
        "    MAX_CONTENT_TOKENS, WINDOW_BOUNDARY_SEARCH_TOKENS, WINDOW_OVERLAP_TOKENS,",
        "    TritonNERRecognizer, plan_token_windows,",
        ")",
        "payload = json.loads(sys.argv[1])",
        "tok = ContentTokenizer(TritonNERRecognizer().model_directory)",
        "out = {}",
        "for key, text in payload['texts'].items():",
        "    norm = normalize_for_ner(text).text",
        "    enc = tok(norm)",
        "    offsets = enc['offset_mapping']",
        "    wins = plan_token_windows(",
        "        norm, offsets,",
        "        max_content_tokens=MAX_CONTENT_TOKENS,",
        "        overlap_tokens=WINDOW_OVERLAP_TOKENS,",
        "        boundary_search_tokens=WINDOW_BOUNDARY_SEARCH_TOKENS,",
        "    )",
        "    target = payload['target']",
        "    s = norm.index(target)",
        "    e = s + len(target)",
        "    etoks = [i for i, (ts, te) in enumerate(offsets) if ts < e and te > s]",
        "    if len(wins) < 2 or not etoks or not (etoks[0] < wins[0].end_token <= etoks[-1]):",
        "        raise RuntimeError(f'{key}: target tokens {etoks} do not straddle w0.end={wins[0].end_token if wins else None}')",
        "    out[key] = {",
        "        'total_tokens': len(offsets),",
        "        'window_0_end': wins[0].end_token,",
        "        'window_1_start': wins[1].start_token,",
        "        'entity_token_range': [etoks[0], etoks[-1]],",
        "    }",
        "print(json.dumps(out, sort_keys=True))",
    ])
    payload = json.dumps(
        {
            "target": target_value,
            "texts": {
                "window_edge_text": WINDOW_EDGE_NOTE,
                "window_edge_json_args_note": json.loads(
                    json.dumps(WINDOW_EDGE_TOOL_ARGS, ensure_ascii=False)
                )["note"],
            },
        },
        ensure_ascii=False,
    )
    result = offline_probe(analyzer_image, "python", "-c", probe_code, payload)
    geometry = json.loads(result.stdout.strip().splitlines()[-1])
    for key in ("window_edge_text", "window_edge_json_args_note"):
        item = geometry.get(key)
        if not isinstance(item, dict):
            raise RuntimeError(f"Missing pinned-tokenizer window geometry for {key}")
        tok_range = item.get("entity_token_range")
        w0_end = item.get("window_0_end")
        if (
            not isinstance(tok_range, list)
            or len(tok_range) != 2
            or not isinstance(w0_end, int)
            or not (tok_range[0] < w0_end <= tok_range[1])
        ):
            raise RuntimeError(f"Invalid pinned-tokenizer window geometry for {key}: {item!r}")
    return geometry

ALL_CANARIES = tuple(
    dict.fromkeys(
        value
        for case in (*ANALYZE_CORPUS, *LOGIN_REGRESSION_CASES)
        if case.get("canary", True)
        for value in case["values"]  # type: ignore[union-attr]
    )
)


def expected_spans_for_values(
    text: str,
    values: tuple[str, ...],
    *,
    entity_type: str = "PROTECTED",
) -> tuple[EntitySpan, ...]:
    """Build expected EntitySpan entries for every occurrence of each protected value."""
    spans: list[EntitySpan] = []
    for value in values:
        if not value:
            raise ValueError("Protected value must be non-empty")
        matches = list(re.finditer(re.escape(value), text))
        if not matches:
            raise ValueError(f"Protected value {value!r} not found in source text")
        for match in matches:
            spans.append(EntitySpan(entity_type=entity_type, start=match.start(), end=match.end()))
    spans.sort(key=lambda item: (item.start, item.end, item.entity_type))
    return tuple(spans)


def verify_analyze_spans(
    text: str,
    spans: list[list],
    expected_spans: tuple[EntitySpan, ...],
    *,
    allowed_entity_types: set[str] | frozenset[str] | None = None,
    require_typed: bool = False,
    exact_matches: tuple[tuple[str, int, int], ...] | None = None,
    case_id: str = "case",
) -> dict:
    """Verify span bounds, zero overlaps, allowed classes, full occurrence coverage, and exact matches."""
    if not isinstance(spans, list):
        raise RuntimeError(f"{case_id}: spans must be a list")
    normalized: list[dict] = []
    for raw in spans:
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            raise RuntimeError(f"{case_id}: malformed span {raw!r}")
        entity_type, start, end = raw
        if not isinstance(entity_type, str) or not entity_type:
            raise RuntimeError(f"{case_id}: invalid entity_type {entity_type!r}")
        if isinstance(start, bool) or not isinstance(start, int) or isinstance(end, bool) or not isinstance(end, int):
            raise RuntimeError(f"{case_id}: non-integer span coordinates {raw!r}")
        if not (0 <= start < end <= len(text)):
            raise RuntimeError(f"{case_id}: span {raw!r} outside text length {len(text)}")
        if allowed_entity_types is not None and entity_type not in allowed_entity_types:
            raise RuntimeError(
                f"{case_id}: unexpected entity_type {entity_type!r}; allowed={sorted(allowed_entity_types)}"
            )
        normalized.append({"entity_type": entity_type, "start": start, "end": end})

    by_offset = sorted(normalized, key=lambda item: (item["start"], item["end"]))
    for prev, curr in zip(by_offset, by_offset[1:]):
        if curr["start"] < prev["end"]:
            raise RuntimeError(
                f"{case_id}: overlapping spans {(prev['entity_type'], prev['start'], prev['end'])} "
                f"and {(curr['entity_type'], curr['start'], curr['end'])}"
            )

    if exact_matches is not None:
        observed = {(item["entity_type"], item["start"], item["end"]) for item in normalized}
        for expected_tuple in exact_matches:
            if expected_tuple not in observed:
                raise RuntimeError(
                    f"{case_id}: missing exact span {expected_tuple!r}; got {sorted(observed)!r}"
                )

    case = CorpusCase(
        case_id=case_id,
        text=text,
        expected=tuple(expected_spans),
        critical=False,
        tags=(),
    )
    cov = coverage(case, normalized)
    for item in cov["values"]:
        if not item["significant_fully_covered"]:
            raise RuntimeError(
                f"{case_id}: incomplete coverage for {item['entity_type']} "
                f"[{item['start']},{item['end']}) "
                f"({item['covered_significant_characters']}/{item['significant_characters']} significant chars)"
            )
        if require_typed and not item["typed_significant_fully_covered"]:
            raise RuntimeError(
                f"{case_id}: incomplete typed coverage for {item['entity_type']} "
                f"[{item['start']},{item['end']})"
            )
    return cov


def _anchored_span_regex(original_text: str, sorted_spans: list[list]) -> re.Pattern[str]:
    parts: list[str] = []
    cursor = 0
    for entity_type, start, end in sorted_spans:
        parts.append(re.escape(original_text[cursor:start]))
        parts.append(rf"<{re.escape(entity_type)}_[1-9][0-9]*>")
        cursor = end
    parts.append(re.escape(original_text[cursor:]))
    return re.compile(r"\A" + "".join(parts) + r"\Z", re.DOTALL)


def verify_masked_provider_text(
    original_text: str,
    provider_text: str,
    protected_values: tuple[str, ...],
    *,
    replacement_spans: list[list] | None = None,
    case_id: str = "mask_case",
) -> dict:
    """Verify every significant char of every occurrence of protected_values was masked before egress.

    When replacement_spans (actual Analyzer spans) are supplied, verifies provider_text
    matches the exact anchored span-replaced template with zero alignment ambiguity.
    Without replacement_spans, conservatively rejects any alignment that is even
    potentially ambiguous with an exposed protected character.
    """
    if not isinstance(provider_text, str):
        raise RuntimeError(f"{case_id}: provider text must be a string")
    expected_spans = expected_spans_for_values(original_text, protected_values)
    forbidden_chars: set[int] = set()
    for span in expected_spans:
        for match in re.finditer(r"\S+", original_text[span.start : span.end]):
            forbidden_chars.update(range(span.start + match.start(), span.start + match.end()))

    if not forbidden_chars:
        return {"masked_intervals": [], "coverage": None}

    if not PLACEHOLDER_RE.search(provider_text):
        raise RuntimeError(f"{case_id}: provider text contains no PII placeholders")

    if replacement_spans is not None:
        cov = verify_analyze_spans(
            original_text,
            replacement_spans,
            expected_spans,
            case_id=case_id,
        )
        sorted_spans = sorted(
            [[str(s[0]), int(s[1]), int(s[2])] for s in replacement_spans],
            key=lambda item: (item[1], item[2]),
        )
        anchored = _anchored_span_regex(original_text, sorted_spans)
        if anchored.fullmatch(provider_text) is None:
            raise RuntimeError(
                f"{case_id}: provider text does not match exact anchored replacement spans"
            )
        masked_intervals = [
            {"entity_type": entity_type, "start": start, "end": end}
            for entity_type, start, end in sorted_spans
        ]
        return {"masked_intervals": masked_intervals, "coverage": cov}

    literals = PLACEHOLDER_RUN_RE.split(provider_text)
    if len(literals) < 2:
        raise RuntimeError(f"{case_id}: provider text has no placeholder replacements")

    prefix = literals[0]
    suffix = literals[-1]
    if not original_text.startswith(prefix):
        raise RuntimeError(f"{case_id}: provider text prefix does not align with original text")
    if not original_text.endswith(suffix):
        raise RuntimeError(f"{case_id}: provider text suffix does not align with original text")

    suffix_start = len(original_text) - len(suffix)
    if len(prefix) >= suffix_start:
        raise RuntimeError(f"{case_id}: provider text alignment leaves no masked characters")

    if any(idx in forbidden_chars for idx in range(0, len(prefix))):
        raise RuntimeError(f"{case_id}: provider text exposed protected character(s) in prefix")
    if any(idx in forbidden_chars for idx in range(suffix_start, len(original_text))):
        raise RuntimeError(f"{case_id}: provider text exposed protected character(s) in suffix")

    middles = literals[1:-1]
    clean_positions: list[tuple[int, int]] = [(0, len(prefix))]
    cursor = len(prefix) + 1
    for middle in middles:
        found_pos: int | None = None
        search_from = cursor
        limit = suffix_start - len(middle) - 1
        while search_from <= limit:
            pos = original_text.find(middle, search_from, suffix_start)
            if pos == -1 or pos > limit:
                break
            if not any(idx in forbidden_chars for idx in range(pos, pos + len(middle))):
                found_pos = pos
                break
            search_from = pos + 1
        if found_pos is None:
            raise RuntimeError(
                f"{case_id}: provider text exposed protected character(s) between placeholders"
            )
        clean_positions.append((found_pos, found_pos + len(middle)))
        cursor = found_pos + len(middle) + 1
    clean_positions.append((suffix_start, len(original_text)))

    # Fail closed if ANY valid alignment of middle literals overlaps forbidden_chars
    # (prevents an exposed character from hiding behind a later identical occurrence).
    if middles:
        earliest: list[int] = []
        any_cursor = len(prefix) + 1
        for middle in middles:
            pos = original_text.find(middle, any_cursor, suffix_start - 1)
            if pos == -1 or pos + len(middle) >= suffix_start:
                raise RuntimeError(f"{case_id}: provider text literals cannot align with original text")
            earliest.append(pos)
            any_cursor = pos + len(middle) + 1

        latest: list[int] = [0] * len(middles)
        any_end_limit = suffix_start - 1
        for idx in range(len(middles) - 1, -1, -1):
            middle = middles[idx]
            pos = original_text.rfind(middle, len(prefix) + 1, any_end_limit)
            if pos == -1 or pos < earliest[idx]:
                raise RuntimeError(f"{case_id}: provider text literals cannot align with original text")
            latest[idx] = pos
            any_end_limit = pos - 1

        for idx, middle in enumerate(middles):
            search_from = earliest[idx]
            max_start = latest[idx]
            while search_from <= max_start:
                pos = original_text.find(middle, search_from, max_start + len(middle))
                if pos == -1 or pos > max_start:
                    break
                if any(ch in forbidden_chars for ch in range(pos, pos + len(middle))):
                    raise RuntimeError(
                        f"{case_id}: provider text alignment is ambiguous with an exposed "
                        f"protected character; pass replacement_spans to prove exact replacements"
                    )
                search_from = pos + 1

    masked_intervals = [
        {"entity_type": "PROTECTED", "start": left_end, "end": right_start}
        for (_, left_end), (right_start, _) in zip(clean_positions, clean_positions[1:])
    ]
    if any(item["start"] >= item["end"] for item in masked_intervals):
        raise RuntimeError(f"{case_id}: empty masked interval during provider text alignment")

    case = CorpusCase(
        case_id=case_id,
        text=original_text,
        expected=expected_spans,
        critical=False,
        tags=(),
    )
    cov = coverage(case, masked_intervals)
    for item in cov["values"]:
        if not item["significant_fully_covered"]:
            raise RuntimeError(
                f"{case_id}: provider text left unmasked characters for occurrence "
                f"[{item['start']},{item['end']}) "
                f"({item['covered_significant_characters']}/{item['significant_characters']})"
            )
    return {"masked_intervals": masked_intervals, "coverage": cov}


def verify_masked_json_tool_args(
    expected_args: dict,
    provider_raw_args: str,
    protected_field_values: dict[str, tuple[str, ...]],
    *,
    replacement_spans: list[list] | None = None,
    case_id: str = "json_tool_args",
) -> dict:
    """Parse provider JSON tool args and verify structure, types, and full masking of protected fields."""
    if not isinstance(provider_raw_args, str):
        raise RuntimeError(f"{case_id}: provider raw arguments must be a JSON string")
    if replacement_spans is not None:
        raw_expected = json.dumps(expected_args, ensure_ascii=False)
        all_values = tuple(
            dict.fromkeys(
                val for vals in protected_field_values.values() for val in vals
            )
        )
        verify_masked_provider_text(
            raw_expected,
            provider_raw_args,
            all_values,
            replacement_spans=replacement_spans,
            case_id=f"{case_id}.raw_json",
        )
    try:
        parsed_provider = json.loads(provider_raw_args)
    except ValueError as exc:
        raise RuntimeError(f"{case_id}: provider arguments are not valid JSON") from exc
    if not isinstance(parsed_provider, dict):
        raise RuntimeError(f"{case_id}: provider JSON arguments must decode to an object")
    if set(parsed_provider.keys()) != set(expected_args.keys()):
        raise RuntimeError(
            f"{case_id}: provider JSON keys mismatch: "
            f"expected={sorted(expected_args)}, got={sorted(parsed_provider)}"
        )

    field_reports: dict[str, dict] = {}
    for key, original_value in expected_args.items():
        actual_value = parsed_provider[key]
        if type(actual_value) is not type(original_value):
            raise RuntimeError(
                f"{case_id}: provider JSON field {key!r} changed type from "
                f"{type(original_value).__name__} to {type(actual_value).__name__}"
            )
        if key in protected_field_values:
            if not isinstance(original_value, str) or not isinstance(actual_value, str):
                raise RuntimeError(f"{case_id}: protected JSON field {key!r} must be a string")
            if replacement_spans is None:
                field_reports[key] = verify_masked_provider_text(
                    original_value,
                    actual_value,
                    protected_field_values[key],
                    case_id=f"{case_id}.{key}",
                )
            else:
                if not PLACEHOLDER_RE.search(actual_value):
                    raise RuntimeError(
                        f"{case_id}.{key}: masked JSON field contains no PII placeholder"
                    )
                field_reports[key] = {"verified_by_raw_json_spans": True}
        else:
            if actual_value != original_value:
                raise RuntimeError(
                    f"{case_id}: non-sensitive JSON field {key!r} changed from "
                    f"{original_value!r} to {actual_value!r}"
                )
    return field_reports


def verify_block_response(
    status: int,
    body: dict,
    capture: dict,
    protected_values: tuple[str, ...],
    *,
    case_id: str = "block_case",
) -> None:
    """Verify BLOCK mode returns 422 pii_blocked, leaks no protected fragments, and makes 0 provider calls."""
    if status != 422:
        raise RuntimeError(f"{case_id}: BLOCK request expected 422, got {status}")
    if not _is_pii_blocked_error(body):
        raise RuntimeError(f"{case_id}: BLOCK request expected a pii_blocked response")
    serialized = json.dumps(body, ensure_ascii=False)
    for value in protected_values:
        if value in serialized:
            raise RuntimeError(f"{case_id}: BLOCK response leaked raw protected value")
        for token in re.findall(r"[^\s]{3,}", value):
            if token in serialized:
                raise RuntimeError(f"{case_id}: BLOCK response leaked protected token fragment")
    if capture.get("provider_requests") != 0:
        raise RuntimeError(
            f"{case_id}: BLOCK request reached provider ({capture.get('provider_requests')} requests)"
        )
    if capture.get("provider_saw_canary") is not False:
        raise RuntimeError(f"{case_id}: BLOCK request leaked a canary to provider")
    if capture.get("provider_captured_texts"):
        raise RuntimeError(f"{case_id}: BLOCK request recorded provider request payloads")


def _extract_provider_chat_content(capture: dict, *, case_id: str = "mask_chat") -> str:
    captured = capture.get("provider_captured_texts") or []
    if len(captured) != 1:
        raise RuntimeError(
            f"{case_id}: expected 1 captured provider payload, got {len(captured)}"
        )
    payload = json.loads(captured[0])
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise RuntimeError(f"{case_id}: captured provider payload missing messages list")
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                part["text"]
                for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            ]
            if parts:
                return "".join(parts)
    raise RuntimeError(f"{case_id}: captured provider payload missing user content")


def _http_json(
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, dict]:
    req_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw_status": err.code}
        return err.code, body


def _wait_http_ok(url: str, description: str, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            status, _ = _http_json("GET", url, timeout=5.0)
            if status == 200:
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {description} at {url}")
        time.sleep(1.0)


def _reset_capture(capture_url: str) -> None:
    status, _ = _http_json("POST", f"{capture_url}/capture/reset", {})
    if status != 200:
        raise RuntimeError(f"Capture reset failed with status {status}")


def _read_capture(capture_url: str) -> dict:
    status, body = _http_json("GET", f"{capture_url}/capture")
    if status != 200:
        raise RuntimeError(f"Capture read failed with status {status}")
    return body


def _analyze_case(
    analyzer_url: str,
    text: str,
    *,
    input_kind: str = "text",
    entities: list[str] | None = None,
) -> list[list]:
    payload: dict[str, object] = {
        "text": text,
        "language": "ru",
        "score_threshold": 0.35,
        "input_kind": input_kind,
    }
    if entities is not None:
        payload["entities"] = entities
    status, body = _http_json(
        "POST",
        f"{analyzer_url}/api/v1/analyze",
        payload,
        timeout=60.0,
    )
    if status != 200:
        raise RuntimeError(f"Analyzer returned unexpected status {status}")
    raw_entities = body.get("entities")
    if not isinstance(raw_entities, list):
        raise RuntimeError("Analyzer response missing entities list")
    spans = sorted(
        [str(item["entity_type"]), int(item["start"]), int(item["end"])]
        for item in raw_entities
    )
    if any(not (0 <= span[1] < span[2] <= len(text)) for span in spans):
        raise RuntimeError("Analyzer returned invalid entity span offsets")
    return spans


def _check_mask_chat(
    mask_url: str,
    capture_url: str,
    text: str,
    values: tuple[str, ...],
    *,
    replacement_spans: list[list] | None = None,
    case_id: str = "mask_chat",
) -> None:
    _reset_capture(capture_url)
    status, body = _http_json(
        "POST",
        f"{mask_url}/v1/chat/completions",
        {
            "model": "mock-chat",
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 128,
        },
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=120.0,
    )
    if status != 200:
        raise RuntimeError(f"{case_id}: MASK chat request expected 200, got {status}")
    restored = body["choices"][0]["message"]["content"]
    if restored != text:
        raise RuntimeError(f"{case_id}: MASK chat response did not restore exact original text")
    missing = [val for val in values if val not in restored]
    if missing:
        raise RuntimeError(f"{case_id}: MASK chat response did not restore all protected values")
    if PLACEHOLDER_RE.search(restored):
        raise RuntimeError(f"{case_id}: MASK chat response still contains an unrestored placeholder")
    cap = _read_capture(capture_url)
    if cap.get("provider_requests") != 1:
        raise RuntimeError(
            f"{case_id}: MASK chat expected 1 provider request, got {cap.get('provider_requests')}"
        )
    if cap.get("provider_saw_canary") is not False:
        raise RuntimeError(f"{case_id}: MASK chat leaked a canary to the mock provider")
    if cap.get("provider_saw_pii_placeholder") is not True:
        raise RuntimeError(f"{case_id}: MASK chat provider did not receive a PII placeholder")
    provider_text = _extract_provider_chat_content(cap, case_id=case_id)
    verify_masked_provider_text(
        text,
        provider_text,
        values,
        replacement_spans=replacement_spans,
        case_id=case_id,
    )


def _json_tool_call_payload(args: dict | None = None) -> dict:
    raw_args = json.dumps(JSON_TOOL_ARGS if args is None else args, ensure_ascii=False)
    return {
        "model": "mock-chat",
        "messages": [
            {"role": "user", "content": "JSON_NUMBER_ECHO"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_dynpad_1",
                        "type": "function",
                        "function": {
                            "name": "lookup_record",
                            "arguments": raw_args,
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_dynpad_1", "content": "ok"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup_record",
                    "parameters": {"type": "object"},
                },
            }
        ],
        "max_tokens": 128,
    }


def _check_mask_json_tool_args(
    mask_url: str,
    capture_url: str,
    args: dict | None = None,
    protected_field_values: dict[str, tuple[str, ...]] | None = None,
    *,
    replacement_spans: list[list] | None = None,
    case_id: str = "json_tool_args",
) -> None:
    expected_args = JSON_TOOL_ARGS if args is None else args
    field_values = JSON_TOOL_PROTECTED_FIELDS if protected_field_values is None else protected_field_values
    _reset_capture(capture_url)
    status, body = _http_json(
        "POST",
        f"{mask_url}/v1/chat/completions",
        _json_tool_call_payload(expected_args),
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=120.0,
    )
    if status != 200:
        raise RuntimeError(f"{case_id}: MASK JSON tool-call expected 200, got {status}")
    cap = _read_capture(capture_url)
    if cap.get("provider_requests") != 1:
        raise RuntimeError(f"{case_id}: MASK JSON tool-call expected 1 provider request")
    if cap.get("provider_saw_canary") is not False:
        raise RuntimeError(f"{case_id}: MASK JSON tool-call leaked a canary to the mock provider")
    if cap.get("provider_saw_pii_placeholder") is not True:
        raise RuntimeError(f"{case_id}: MASK JSON tool-call provider did not see a PII placeholder")
    native_args = cap.get("provider_native_arguments") or []
    if len(native_args) != 1:
        raise RuntimeError(
            f"{case_id}: expected 1 captured masked JSON tool argument payload, got {len(native_args)}"
        )
    verify_masked_json_tool_args(
        expected_args,
        native_args[0],
        field_values,
        replacement_spans=replacement_spans,
        case_id=case_id,
    )
    message = body["choices"][0]["message"]
    restored_raw = message["tool_calls"][0]["function"]["arguments"]
    restored = json.loads(restored_raw)
    if restored != expected_args:
        raise RuntimeError(f"{case_id}: Restored JSON tool arguments did not match original JSON")
    for key, expected_val in expected_args.items():
        if type(restored[key]) is not type(expected_val):
            raise RuntimeError(f"{case_id}: Restored JSON field {key!r} changed type")
        if isinstance(restored[key], str) and PLACEHOLDER_RE.search(restored[key]):
            raise RuntimeError(f"{case_id}: Restored JSON field {key!r} still contains a placeholder")


def _check_block_payload(
    block_url: str,
    capture_url: str,
    payload: dict,
    values: tuple[str, ...],
    *,
    case_id: str = "block_case",
) -> None:
    _reset_capture(capture_url)
    status, body = _http_json(
        "POST",
        f"{block_url}/v1/chat/completions",
        payload,
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=120.0,
    )
    cap = _read_capture(capture_url)
    verify_block_response(status, body, cap, values, case_id=case_id)


def _check_block_chat(
    block_url: str,
    capture_url: str,
    text: str,
    values: tuple[str, ...],
    *,
    case_id: str = "block_chat",
) -> None:
    _check_block_payload(
        block_url,
        capture_url,
        {
            "model": "mock-chat",
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 128,
        },
        values,
        case_id=case_id,
    )


def _check_block_json_tool_args(
    block_url: str,
    capture_url: str,
    args: dict | None = None,
    values: tuple[str, ...] = ("Олег Волков", "ООО Север", "Mix3d-Value!", "OV-2026/81"),
    *,
    case_id: str = "block_json_tool_args",
) -> None:
    _check_block_payload(
        block_url,
        capture_url,
        _json_tool_call_payload(args),
        values,
        case_id=case_id,
    )


def run_single_mode(spec: ModeSpec, *, litellm_image: str) -> dict:
    analyzer_id = image_id(spec.analyzer_tag)
    triton_id = image_id(spec.triton_tag)
    export_id = image_id(spec.export_tag)
    litellm_id = image_id(litellm_image)
    identity = identities({"presidio-analyzer": analyzer_id, "ner-triton": triton_id})
    window_edge_geometry = verify_window_edge_in_image(analyzer_id)

    smoke_report = model_smoke.run(
        analyzer_id,
        triton_id,
        dynamic_padding=spec.dynamic_padding,
        export_image=export_id,
    )
    assert smoke_report["status"] == "passed"
    assert smoke_report["triton_input_dims"] == [[spec.expected_triton_dim]] * 3
    export_ver = smoke_report["export_verification"]
    assert export_ver["artifact_dynamic_sequence"] is spec.artifact_dynamic_sequence
    assert export_ver["client_dynamic_padding"] is spec.dynamic_padding
    assert export_ver["onnx_sha256"] == identity["onnx_sha256"]

    project = f"ru-ner-dynpad-{spec.name}-{uuid.uuid4().hex[:8]}"
    analyzer_port = int(os.environ.get("NER_PROXY_ANALYZER_PORT", "15001"))
    mask_port = int(os.environ.get("NER_PROXY_MASK_PORT", "14010"))
    block_port = int(os.environ.get("NER_PROXY_BLOCK_PORT", "14011"))
    capture_port = int(os.environ.get("NER_PROXY_CAPTURE_PORT", "14012"))

    env = dict(
        os.environ,
        ANALYZER_IMAGE=analyzer_id,
        NER_TEST_TRITON_IMAGE=triton_id,
        LITELLM_IMAGE=litellm_id,
        PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING="1" if spec.dynamic_padding else "0",
        PRESIDIO_ANALYZER_BASE64_POLICY="content",
        MOCK_CAPTURE_PROVIDER_TEXTS="true",
        NER_PROXY_CANARIES=",".join(ALL_CANARIES),
        NER_PROXY_ANALYZER_PORT=str(analyzer_port),
        NER_PROXY_MASK_PORT=str(mask_port),
        NER_PROXY_BLOCK_PORT=str(block_port),
        NER_PROXY_CAPTURE_PORT=str(capture_port),
    )
    compose_cmd = ["compose", "-p", project, "-f", str(COMPOSE_FILE)]
    cleanup_ok = False
    try:
        docker(*compose_cmd, "up", "-d", timeout=300, cwd=ROOT, env=env)
        analyzer_url = f"http://127.0.0.1:{analyzer_port}"
        mask_url = f"http://127.0.0.1:{mask_port}"
        block_url = f"http://127.0.0.1:{block_port}"
        capture_url = f"http://127.0.0.1:{capture_port}"

        _wait_http_ok(f"{analyzer_url}/api/v1/health", f"{spec.name} Analyzer", 180.0)
        _wait_http_ok(f"{mask_url}/health/liveliness", f"{spec.name} mask proxy", 120.0)
        _wait_http_ok(f"{block_url}/health/liveliness", f"{spec.name} block proxy", 120.0)

        h_status, health = _http_json("GET", f"{analyzer_url}/api/v1/health", timeout=10.0)
        if h_status != 200 or health.get("status") != "ok" or health.get("ner_state") != "ready":
            raise RuntimeError(f"{spec.name} Analyzer health invalid: {health!r}")
        if health.get("ner_dynamic_padding") is not spec.dynamic_padding:
            raise RuntimeError(
                f"{spec.name} health ner_dynamic_padding mismatch: {health.get('ner_dynamic_padding')!r}"
            )
        if health.get("ner_onnx_sha256") != identity["onnx_sha256"]:
            raise RuntimeError(f"{spec.name} health onnx_sha256 mismatch")
        analysis_signature = health.get("analysis_signature")
        if not isinstance(analysis_signature, str) or len(analysis_signature) != 64:
            raise RuntimeError(f"{spec.name} health missing valid analysis_signature")

        analyze_findings: dict[str, list[list]] = {}
        for case in ANALYZE_CORPUS:
            case_id = str(case["id"])
            text = str(case["text"])
            input_kind = str(case.get("input_kind", "text"))
            values = tuple(case["values"])  # type: ignore[arg-type]
            spans = _analyze_case(analyzer_url, text, input_kind=input_kind)
            if not spans:
                raise RuntimeError(f"{spec.name} detected zero entities for {case_id}")
            verify_analyze_spans(
                text,
                spans,
                expected_spans_for_values(text, values),
                case_id=f"{spec.name}:{case_id}",
            )
            analyze_findings[case_id] = spans

        for case in LOGIN_REGRESSION_CASES:
            case_id = str(case["id"])
            text = str(case["text"])
            values = tuple(case["values"])  # type: ignore[arg-type]
            json_text = json.dumps({"note": text, "count": 42}, ensure_ascii=False)
            for input_kind, payload_text in (("text", text), ("json_arguments", json_text)):
                expected = expected_spans_for_values(payload_text, values, entity_type="LOGIN")
                exact_login = tuple((item.entity_type, item.start, item.end) for item in expected)
                for filter_name, filter_entities, allowed, req_typed, exact in (
                    ("all", None, None, False, None),
                    ("LOGIN", ["LOGIN"], {"LOGIN"}, True, exact_login),
                    ("PERSON_LOGIN", ["PERSON", "LOGIN"], {"PERSON", "LOGIN"}, False, None),
                ):
                    key = f"{case_id}:{input_kind}:{filter_name}"
                    spans = _analyze_case(
                        analyzer_url,
                        payload_text,
                        input_kind=input_kind,
                        entities=filter_entities,
                    )
                    verify_analyze_spans(
                        payload_text,
                        spans,
                        expected,
                        allowed_entity_types=allowed,
                        require_typed=req_typed,
                        exact_matches=exact,
                        case_id=f"{spec.name}:{key}",
                    )
                    analyze_findings[key] = spans

        for neg_case in LOGIN_NEGATIVE_CASES:
            neg_id = neg_case["id"]
            neg_text = neg_case["text"]
            for filter_name, filter_entities in (("all", None), ("LOGIN", ["LOGIN"])):
                key = f"{neg_id}:{filter_name}"
                spans = _analyze_case(analyzer_url, neg_text, entities=filter_entities)
                if spans:
                    raise RuntimeError(
                        f"{spec.name}:{key} expected zero findings for negative case, got {spans!r}"
                    )
                analyze_findings[key] = spans

        for case_id, text in CLEAN_BLOCK_CASES:
            args = {"note": text}
            for input_kind, source, payload in (
                ("text", text, {
                    "model": "mock-chat",
                    "messages": [{"role": "user", "content": text}],
                    "max_tokens": 128,
                }),
                ("json_arguments", json.dumps(args, ensure_ascii=False), _json_tool_call_payload(args)),
            ):
                key = f"{case_id}:{input_kind}"
                for label, entities in (("all", None), ("LOGIN", ["LOGIN"]), ("PERSON_LOGIN", ["PERSON", "LOGIN"])):
                    spans = _analyze_case(analyzer_url, source, input_kind=input_kind, entities=entities)
                    if spans:
                        raise RuntimeError(f"{spec.name}:{key}:{label} expected zero findings, got {spans!r}")
                    analyze_findings[f"{key}:{label}"] = spans
                for mode, url in (("mask", mask_url), ("block", block_url)):
                    _reset_capture(capture_url)
                    status, _ = _http_json(
                        "POST", f"{url}/v1/chat/completions", payload,
                        headers={"Authorization": f"Bearer {MASTER_KEY}"}, timeout=120.0,
                    )
                    capture = _read_capture(capture_url)
                    if status != 200 or capture.get("provider_requests") != 1:
                        raise RuntimeError(f"{spec.name}:{key}:{mode} expected 200 and one provider call, got {status}")
                    if input_kind == "text":
                        unchanged = _extract_provider_chat_content(capture, case_id=key) == text
                    else:
                        native = capture.get("provider_native_arguments") or []
                        unchanged = len(native) == 1 and json.loads(native[0]) == args
                    if not unchanged:
                        raise RuntimeError(f"{spec.name}:{key}:{mode} clean input changed before egress")

        ssh_json_text = json.dumps({"cmd": SSH_FILTER_TEXT, "count": 1}, ensure_ascii=False)
        for input_kind, payload_text in (("text", SSH_FILTER_TEXT), ("json_arguments", ssh_json_text)):
            reply_spans = expected_spans_for_values(payload_text, ("Reply",), entity_type="LOGIN")
            host_spans = expected_spans_for_values(payload_text, ("go-i-ml-01",), entity_type="HOSTNAME")
            both_spans = tuple(sorted((*reply_spans, *host_spans), key=lambda item: (item.start, item.end)))
            for filter_name, filter_entities, expected, allowed, req_typed, exact, exact_count in (
                ("all", None, both_spans, None, True, None, None),
                (
                    "LOGIN_HOSTNAME",
                    ["LOGIN", "HOSTNAME"],
                    both_spans,
                    {"LOGIN", "HOSTNAME"},
                    True,
                    None,
                    None,
                ),
                (
                    "LOGIN",
                    ["LOGIN"],
                    reply_spans,
                    {"LOGIN"},
                    True,
                    tuple((item.entity_type, item.start, item.end) for item in reply_spans),
                    1,
                ),
                (
                    "HOSTNAME",
                    ["HOSTNAME"],
                    host_spans,
                    {"HOSTNAME"},
                    True,
                    tuple((item.entity_type, item.start, item.end) for item in host_spans),
                    1,
                ),
            ):
                key = f"ssh_filter:{input_kind}:{filter_name}"
                spans = _analyze_case(
                    analyzer_url,
                    payload_text,
                    input_kind=input_kind,
                    entities=filter_entities,
                )
                verify_analyze_spans(
                    payload_text,
                    spans,
                    expected,
                    allowed_entity_types=allowed,
                    require_typed=req_typed,
                    exact_matches=exact,
                    case_id=f"{spec.name}:{key}",
                )
                if exact_count is not None and len(spans) != exact_count:
                    raise RuntimeError(
                        f"{spec.name}:{key} expected exactly {exact_count} span(s), got {spans!r}"
                    )
                analyze_findings[key] = spans

        mask_cases_passed = []
        for case in ANALYZE_CORPUS:
            if case["mask"]:
                case_id = str(case["id"])
                _check_mask_chat(
                    mask_url,
                    capture_url,
                    str(case["text"]),
                    tuple(case["values"]),  # type: ignore[arg-type]
                    replacement_spans=analyze_findings[case_id],
                    case_id=f"{spec.name}:mask:{case_id}",
                )
                mask_cases_passed.append(case_id)
        for case in LOGIN_REGRESSION_CASES:
            if case["mask"]:
                case_id = str(case["id"])
                _check_mask_chat(
                    mask_url,
                    capture_url,
                    str(case["text"]),
                    tuple(case["values"]),  # type: ignore[arg-type]
                    replacement_spans=analyze_findings[f"{case_id}:text:all"],
                    case_id=f"{spec.name}:mask:{case_id}",
                )
                mask_cases_passed.append(case_id)
        _check_mask_json_tool_args(
            mask_url,
            capture_url,
            JSON_TOOL_ARGS,
            JSON_TOOL_PROTECTED_FIELDS,
            replacement_spans=analyze_findings["json_args"],
            case_id=f"{spec.name}:mask:json_tool_args",
        )
        mask_cases_passed.append("json_tool_args")
        _check_mask_json_tool_args(
            mask_url,
            capture_url,
            WINDOW_EDGE_TOOL_ARGS,
            WINDOW_EDGE_TOOL_PROTECTED_FIELDS,
            replacement_spans=analyze_findings["window_edge_json_args"],
            case_id=f"{spec.name}:mask:window_edge_json_tool_args",
        )
        mask_cases_passed.append("window_edge_json_tool_args")
        for case in LOGIN_REGRESSION_CASES:
            if case.get("json_tool_args"):
                case_id = str(case["id"])
                tool_args = {"note": str(case["text"]), "count": 42}
                _check_mask_json_tool_args(
                    mask_url,
                    capture_url,
                    tool_args,
                    {"note": tuple(case["values"])},  # type: ignore[arg-type]
                    replacement_spans=analyze_findings[f"{case_id}:json_arguments:all"],
                    case_id=f"{spec.name}:mask:{case_id}_json_tool_args",
                )
                mask_cases_passed.append(f"{case_id}_json_tool_args")

        block_cases_passed = []
        for case in (*ANALYZE_CORPUS, *LOGIN_REGRESSION_CASES):
            if case["block"]:
                case_id = str(case["id"])
                _check_block_chat(
                    block_url,
                    capture_url,
                    str(case["text"]),
                    tuple(case["values"]),  # type: ignore[arg-type]
                    case_id=f"{spec.name}:block:{case_id}",
                )
                block_cases_passed.append(case_id)
        _check_block_json_tool_args(
            block_url,
            capture_url,
            JSON_TOOL_ARGS,
            ("Олег Волков", "ООО Север", "Mix3d-Value!", "OV-2026/81"),
            case_id=f"{spec.name}:block:json_tool_args",
        )
        block_cases_passed.append("json_tool_args")
        _check_block_json_tool_args(
            block_url,
            capture_url,
            WINDOW_EDGE_TOOL_ARGS,
            ("Марина Орлова", "Олег Волков", "OV-2026/77"),
            case_id=f"{spec.name}:block:window_edge_json_tool_args",
        )
        block_cases_passed.append("window_edge_json_tool_args")
        for case in LOGIN_REGRESSION_CASES:
            if case.get("json_tool_args"):
                case_id = str(case["id"])
                tool_args = {"note": str(case["text"]), "count": 42}
                _check_block_json_tool_args(
                    block_url,
                    capture_url,
                    tool_args,
                    tuple(case["values"]),  # type: ignore[arg-type]
                    case_id=f"{spec.name}:block:{case_id}_json_tool_args",
                )
                block_cases_passed.append(f"{case_id}_json_tool_args")
    finally:
        down = subprocess.run(
            ["docker", *compose_cmd, "down", "-v", "--remove-orphans"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            timeout=120,
        )
        cleanup_ok = down.returncode == 0
    if not cleanup_ok:
        raise RuntimeError(f"{spec.name} docker compose cleanup failed")

    return {
        "mode": spec.name,
        "artifact_dynamic_sequence": spec.artifact_dynamic_sequence,
        "dynamic_padding": spec.dynamic_padding,
        "onnx_sha256": identity["onnx_sha256"],
        "model_revision": identity["revision"],
        "triton_input_dims": smoke_report["triton_input_dims"],
        "analysis_signature": analysis_signature,
        "export_verification": export_ver,
        "window_edge_geometry": window_edge_geometry,
        "smoke": {
            "dynamic_padding": smoke_report["inference"]["dynamic_padding"],
            "sequence_lengths": smoke_report["inference"]["sequence_lengths"],
            "input_shapes": smoke_report["inference"]["input_shapes"],
            "findings": smoke_report["inference"]["findings"],
        },
        "analyze_findings": analyze_findings,
        "mask_cases_passed": mask_cases_passed,
        "block_cases_passed": block_cases_passed,
        "cleanup_ok": cleanup_ok,
    }


def verify_mode_matrix(mode_reports: dict[str, dict]) -> dict:
    """Assert cross-mode invariants so CI cannot silently repeat only fixed padding."""
    required = ("static_fixed", "dynamic_dynamic", "dynamic_fixed_fallback")
    if set(mode_reports) != set(required):
        raise AssertionError(f"Expected modes {required}, got {tuple(sorted(mode_reports))}")

    static_fixed = mode_reports["static_fixed"]
    dyn_dyn = mode_reports["dynamic_dynamic"]
    dyn_fixed = mode_reports["dynamic_fixed_fallback"]

    # Active flag and Triton graph geometry checks.
    assert static_fixed["dynamic_padding"] is False
    assert static_fixed["artifact_dynamic_sequence"] is False
    assert static_fixed["triton_input_dims"] == [[SEQUENCE_LENGTH]] * 3
    assert dyn_dyn["dynamic_padding"] is True
    assert dyn_dyn["artifact_dynamic_sequence"] is True
    assert dyn_dyn["triton_input_dims"] == [[-1]] * 3
    assert dyn_fixed["dynamic_padding"] is False
    assert dyn_fixed["artifact_dynamic_sequence"] is True
    assert dyn_fixed["triton_input_dims"] == [[-1]] * 3

    # Dynamic ONNX artifact must be reused across dynamic and fixed fallback.
    assert dyn_dyn["onnx_sha256"] == dyn_fixed["onnx_sha256"], (
        "dynamic and fixed fallback must reuse the exact same dynamic ONNX artifact"
    )

    # Wire-level input shapes prove fixed vs dynamic execution.
    assert static_fixed["smoke"]["sequence_lengths"] == [SEQUENCE_LENGTH]
    assert dyn_fixed["smoke"]["sequence_lengths"] == [SEQUENCE_LENGTH]
    dyn_seqs = dyn_dyn["smoke"]["sequence_lengths"]
    expected_dyn_seqs = sorted(
        {length for length in DYNAMIC_PADDING_BUCKETS if length <= SEQUENCE_LENGTH} | {SEQUENCE_LENGTH}
    )
    assert sorted(dyn_seqs) == expected_dyn_seqs, (
        f"dynamic mode expected sequence lengths {expected_dyn_seqs}, got {dyn_seqs}"
    )

    distinct_signatures = {report["analysis_signature"] for report in mode_reports.values()}
    assert len(distinct_signatures) == len(required), (
        "all three modes must have distinct analysis_signature values"
    )

    # Exact cross-mode parity of classes, boundaries, and coverage.
    for field in ("analyze_findings",):
        ref = static_fixed[field]
        for other_name in ("dynamic_dynamic", "dynamic_fixed_fallback"):
            if mode_reports[other_name][field] != ref:
                raise AssertionError(
                    f"Entity parity mismatch between static_fixed and {other_name} in {field}"
                )
    ref_smoke = static_fixed["smoke"]["findings"]
    for other_name in ("dynamic_dynamic", "dynamic_fixed_fallback"):
        if mode_reports[other_name]["smoke"]["findings"] != ref_smoke:
            raise AssertionError(
                f"Smoke entity parity mismatch between static_fixed and {other_name}"
            )

    # Every mode must prove the pinned tokenizer cuts WINDOW_EDGE_NOTE across Window 0.
    for mode_name, mode_report in mode_reports.items():
        geom = mode_report.get("window_edge_geometry")
        if not isinstance(geom, dict):
            raise AssertionError(f"{mode_name} missing window_edge_geometry verification")
        for key in ("window_edge_text", "window_edge_json_args_note"):
            item = geom.get(key)
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("window_0_end"), int)
                or not isinstance(item.get("entity_token_range"), list)
                or len(item["entity_token_range"]) != 2
                or not (item["entity_token_range"][0] < item["window_0_end"] <= item["entity_token_range"][1])
            ):
                raise AssertionError(f"{mode_name} window_edge_geometry invalid for {key}: {item!r}")

    return {
        "reused_dynamic_onnx_sha256": dyn_dyn["onnx_sha256"],
        "static_onnx_sha256": static_fixed["onnx_sha256"],
        "distinct_cache_signatures": len(distinct_signatures),
        "dynamic_sequence_lengths": dyn_seqs,
        "window_edge_geometry_verified": True,
        "parity_verified": True,
    }


def run(report_path: Path | None = None, *, litellm_image: str | None = None) -> dict:
    reject_removed_settings(os.environ)
    litellm_tag = litellm_image or os.environ.get("LITELLM_IMAGE", IMAGE_TAGS["litellm"])
    report: dict = {"status": "running", "modes": {}}
    try:
        for spec in default_modes():
            mode_report = run_single_mode(spec, litellm_image=litellm_tag)
            report["modes"][spec.name] = mode_report
            print(
                f"DYNAMIC PADDING MODE {spec.name}: passed "
                f"(flag={mode_report['dynamic_padding']}, "
                f"seqs={mode_report['smoke']['sequence_lengths']}, "
                f"sha={mode_report['onnx_sha256'][:12]})",
                flush=True,
            )
        report["summary"] = verify_mode_matrix(report["modes"])
        report["status"] = "passed"
    except BaseException as exc:
        report["status"] = "failed"
        report["error_type"] = type(exc).__name__
        raise
    finally:
        write_report(report_path, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--litellm-image", default=None)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interruption)
    run(args.report, litellm_image=args.litellm_image)


if __name__ == "__main__":
    main()
