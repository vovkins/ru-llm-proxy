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
from presidio.model_contract import DYNAMIC_PADDING_BUCKETS, SEQUENCE_LENGTH, reject_removed_settings

MASTER_KEY = "sk-test-master"
COMPOSE_FILE = ROOT / "tests/e2e/docker-compose.ner-proxy.yml"
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*_[1-9][0-9]*>")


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
    presidio_dir = str(ROOT / "presidio")
    if presidio_dir not in sys.path:
        sys.path.insert(0, presidio_dir)
    from presidio.ner.triton_recognizer import plan_token_windows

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
        for case in ANALYZE_CORPUS
        for value in case["values"]  # type: ignore[union-attr]
    )
)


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


def _analyze_case(analyzer_url: str, text: str, *, input_kind: str = "text") -> list[list]:
    status, body = _http_json(
        "POST",
        f"{analyzer_url}/api/v1/analyze",
        {
            "text": text,
            "language": "ru",
            "score_threshold": 0.35,
            "input_kind": input_kind,
        },
        timeout=60.0,
    )
    if status != 200:
        raise RuntimeError(f"Analyzer returned unexpected status {status}")
    entities = body.get("entities")
    if not isinstance(entities, list):
        raise RuntimeError("Analyzer response missing entities list")
    spans = sorted(
        [str(item["entity_type"]), int(item["start"]), int(item["end"])]
        for item in entities
    )
    if any(not (0 <= span[1] < span[2] <= len(text)) for span in spans):
        raise RuntimeError("Analyzer returned invalid entity span offsets")
    return spans


def _check_mask_chat(mask_url: str, capture_url: str, text: str, values: tuple[str, ...]) -> None:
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
        raise RuntimeError(f"MASK chat request expected 200, got {status}")
    restored = body["choices"][0]["message"]["content"]
    if restored != text:
        raise RuntimeError("MASK chat response did not restore exact original text")
    missing = [val for val in values if val not in restored]
    if missing:
        raise RuntimeError("MASK chat response did not restore all protected values")
    if PLACEHOLDER_RE.search(restored):
        raise RuntimeError("MASK chat response still contains an unrestored placeholder")
    cap = _read_capture(capture_url)
    if cap.get("provider_requests") != 1:
        raise RuntimeError(f"MASK chat expected 1 provider request, got {cap.get('provider_requests')}")
    if cap.get("provider_saw_canary") is not False:
        raise RuntimeError("MASK chat leaked a canary to the mock provider")
    if cap.get("provider_saw_pii_placeholder") is not True:
        raise RuntimeError("MASK chat provider did not receive a PII placeholder")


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
    mask_url: str, capture_url: str, args: dict | None = None
) -> None:
    expected_args = JSON_TOOL_ARGS if args is None else args
    _reset_capture(capture_url)
    status, body = _http_json(
        "POST",
        f"{mask_url}/v1/chat/completions",
        _json_tool_call_payload(expected_args),
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=120.0,
    )
    if status != 200:
        raise RuntimeError(f"MASK JSON tool-call expected 200, got {status}")
    cap = _read_capture(capture_url)
    if cap.get("provider_requests") != 1:
        raise RuntimeError("MASK JSON tool-call expected 1 provider request")
    if cap.get("provider_saw_canary") is not False:
        raise RuntimeError("MASK JSON tool-call leaked a canary to the mock provider")
    if cap.get("provider_saw_pii_placeholder") is not True:
        raise RuntimeError("MASK JSON tool-call provider did not see a PII placeholder")
    native_args = cap.get("provider_native_arguments") or []
    if not native_args:
        raise RuntimeError("Mock provider did not capture masked JSON tool arguments")
    parsed_provider = json.loads(native_args[0])
    if parsed_provider.get("count") != 42:
        raise RuntimeError("Masked JSON tool arguments did not preserve numeric field")
    if not any(
        isinstance(v, str) and PLACEHOLDER_RE.search(v)
        for v in parsed_provider.values()
    ):
        raise RuntimeError("Masked JSON tool arguments contain no PII placeholders")
    message = body["choices"][0]["message"]
    restored_raw = message["tool_calls"][0]["function"]["arguments"]
    if json.loads(restored_raw) != expected_args:
        raise RuntimeError("Restored JSON tool arguments did not match original JSON")


def _check_block_payload(
    block_url: str, capture_url: str, payload: dict, values: tuple[str, ...]
) -> None:
    _reset_capture(capture_url)
    status, body = _http_json(
        "POST",
        f"{block_url}/v1/chat/completions",
        payload,
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=120.0,
    )
    if status != 422:
        raise RuntimeError(f"BLOCK request expected 422, got {status}")
    if not _is_pii_blocked_error(body):
        raise RuntimeError("BLOCK request expected a pii_blocked response")
    serialized = json.dumps(body, ensure_ascii=False)
    if any(value in serialized for value in values):
        raise RuntimeError("BLOCK response leaked raw protected values")
    cap = _read_capture(capture_url)
    if cap.get("provider_requests") != 0:
        raise RuntimeError(
            f"BLOCK request reached provider ({cap.get('provider_requests')} requests)"
        )
    if cap.get("provider_saw_canary") is not False:
        raise RuntimeError("BLOCK request leaked a canary to provider")


def _check_block_chat(
    block_url: str, capture_url: str, text: str, values: tuple[str, ...]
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
    )


def _check_block_json_tool_args(
    block_url: str,
    capture_url: str,
    args: dict | None = None,
    values: tuple[str, ...] = ("Олег Волков", "ООО Север", "Mix3d-Value!", "OV-2026/81"),
) -> None:
    _check_block_payload(
        block_url,
        capture_url,
        _json_tool_call_payload(args),
        values,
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
            spans = _analyze_case(analyzer_url, text, input_kind=input_kind)
            if not spans:
                raise RuntimeError(f"{spec.name} detected zero entities for {case_id}")
            analyze_findings[case_id] = spans

        mask_cases_passed = []
        for case in ANALYZE_CORPUS:
            if case["mask"]:
                _check_mask_chat(
                    mask_url,
                    capture_url,
                    str(case["text"]),
                    tuple(case["values"]),  # type: ignore[arg-type]
                )
                mask_cases_passed.append(str(case["id"]))
        _check_mask_json_tool_args(mask_url, capture_url)
        mask_cases_passed.append("json_tool_args")
        _check_mask_json_tool_args(mask_url, capture_url, WINDOW_EDGE_TOOL_ARGS)
        mask_cases_passed.append("window_edge_json_tool_args")

        block_cases_passed = []
        for case in ANALYZE_CORPUS:
            if case["block"]:
                _check_block_chat(
                    block_url,
                    capture_url,
                    str(case["text"]),
                    tuple(case["values"]),  # type: ignore[arg-type]
                )
                block_cases_passed.append(str(case["id"]))
        _check_block_json_tool_args(block_url, capture_url)
        block_cases_passed.append("json_tool_args")
        _check_block_json_tool_args(
            block_url,
            capture_url,
            WINDOW_EDGE_TOOL_ARGS,
            ("Марина Орлова", "Олег Волков", "OV-2026/77"),
        )
        block_cases_passed.append("window_edge_json_tool_args")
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
