"""Deterministic Triton HTTP inference stub for end-to-end path-span proxy checks.

Fixes predictions strictly at the Triton inference level while keeping the real
Presidio Analyzer (tokenizer, JsonArgumentView, BIO decoding, span postprocessing,
Base64 policy, result merging) and real LiteLLM proxy + Redis + mock provider.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path

import numpy as np

try:
    from model_contract import (
        EXPECTED_ID2LABEL,
        INPUT_NAMES,
        MAX_BATCH_SIZE,
        SEQUENCE_LENGTH,
        TRITON_MODEL_NAME,
        TRITON_MODEL_VERSION,
        parse_dynamic_padding,
    )
    from model_artifact import load_and_verify_runtime_artifact
    from model_profiles import DEFAULT_PROFILE, PROFILES
    from onnx_artifact import label_digest, load_export_manifest
    from ner.text_processing import normalize_for_ner
    from ner.tokenization import ContentTokenizer
except ImportError:
    from presidio.model_contract import (
        EXPECTED_ID2LABEL,
        INPUT_NAMES,
        MAX_BATCH_SIZE,
        SEQUENCE_LENGTH,
        TRITON_MODEL_NAME,
        TRITON_MODEL_VERSION,
        parse_dynamic_padding,
    )
    from presidio.model_artifact import load_and_verify_runtime_artifact
    from presidio.model_profiles import DEFAULT_PROFILE, PROFILES
    from presidio.onnx_artifact import label_digest, load_export_manifest
    from presidio.ner.text_processing import normalize_for_ner
    from presidio.ner.tokenization import ContentTokenizer


LABEL_TO_ID = {label: idx for idx, label in EXPECTED_ID2LABEL.items()}
NUM_LABELS = len(EXPECTED_ID2LABEL)


def _matching_token_positions(
    norm_text: str,
    offsets: list[tuple[int, int]],
    fragment: str,
) -> tuple[int, ...]:
    frag_start = norm_text.find(fragment)
    if frag_start == -1:
        raise ValueError(f"Fragment {fragment!r} not found in normalized text {norm_text!r}")
    frag_end = frag_start + len(fragment)
    positions: list[int] = []
    for idx, (tok_start, tok_end) in enumerate(offsets):
        if tok_end <= tok_start:
            continue
        if tok_start < frag_end and frag_start < tok_end:
            token_text = norm_text[tok_start:tok_end]
            if "/" in token_text:
                continue
            # +1 accounts for the leading [CLS] token prepended by TritonNERRecognizer.
            positions.append(idx + 1)
    if not positions:
        raise ValueError(f"No content tokens matched fragment {fragment!r} in {norm_text!r}")
    return tuple(positions)


def build_triton_config(
    *,
    source_model_sha256: str,
    tokenizer_sha256: str,
    onnx_sha256: str,
    max_batch_size: int = MAX_BATCH_SIZE,
    dynamic_sequence: bool = False,
) -> dict:
    seq_dim = -1 if dynamic_sequence else SEQUENCE_LENGTH
    return {
        "name": TRITON_MODEL_NAME,
        "backend": "onnxruntime",
        "max_batch_size": max_batch_size,
        "input": [
            {"name": name, "data_type": "TYPE_INT64", "dims": [seq_dim]}
            for name in INPUT_NAMES
        ],
        "output": [
            {
                "name": "logits",
                "data_type": "TYPE_FP32",
                "dims": [seq_dim, NUM_LABELS],
            }
        ],
        "instance_group": [{"kind": "KIND_CPU", "count": 1}],
        "parameters": {
            "source_model_sha256": {"string_value": source_model_sha256},
            "tokenizer_sha256": {"string_value": tokenizer_sha256},
            "label_contract_sha256": {"string_value": label_digest(EXPECTED_ID2LABEL)},
            "precision": {"string_value": "fp32"},
            "model_profile": {"string_value": "tiny2"},
            "onnx_sha256": {"string_value": onnx_sha256},
        },
    }


def _iter_json_strings(node: object):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _iter_json_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_json_strings(item)


def build_inference_rules(tokenizer, fixture_cases: list[dict]) -> dict[tuple[int, ...], tuple[str, tuple[int, ...]]]:
    rules: dict[tuple[int, ...], tuple[str, tuple[int, ...]]] = {}
    for case in fixture_cases:
        source = case["source"]
        fragment = case["fragment"]
        label = case["label"]
        if f"B-{label}" not in LABEL_TO_ID or f"I-{label}" not in LABEL_TO_ID:
            raise ValueError(f"Unsupported NER label in fixture: {label!r}")
        candidates = [source]
        try:
            parsed = json.loads(source)
        except ValueError:
            parsed = None
        if parsed is not None:
            candidates.extend(_iter_json_strings(parsed))
        for candidate in candidates:
            if fragment not in candidate:
                continue
            norm_text = normalize_for_ner(candidate).text
            encoded = tokenizer(
                norm_text,
                add_special_tokens=False,
                padding=False,
                return_attention_mask=False,
                return_offsets_mapping=True,
                truncation=False,
            )
            input_ids = encoded["input_ids"]
            offsets = [(int(s), int(e)) for s, e in encoded["offset_mapping"]]
            full_ids = tuple(tokenizer.build_inputs_with_special_tokens(input_ids))
            positions = _matching_token_positions(norm_text, offsets, fragment)
            rules[full_ids] = (label, positions)
    if not rules:
        raise ValueError("Fixture produced zero inference rules")
    return rules


class MockTritonPathSpanBackend:
    """In-process Triton v2 binary HTTP handler for fixed path-span BIO inference."""

    def __init__(self, *, triton_config: dict, rules: dict[tuple[int, ...], tuple[str, tuple[int, ...]]]):
        self.triton_config = triton_config
        self.rules = rules
        self.base_path = f"/v2/models/{TRITON_MODEL_NAME}/versions/{TRITON_MODEL_VERSION}"

    @classmethod
    def from_runtime_model(cls, model_dir: Path, fixture_path: Path) -> "MockTritonPathSpanBackend":
        if not fixture_path.is_file():
            raise FileNotFoundError(f"Missing required path-span fixture: {fixture_path}")
        fixture_cases = json.loads(fixture_path.read_text(encoding="utf-8"))
        manifest = load_and_verify_runtime_artifact(model_dir)
        export_manifest = load_export_manifest(source_manifest=manifest)
        files = {entry.path: entry.sha256 for entry in manifest.files}
        triton_config = build_triton_config(
            source_model_sha256=files["model.safetensors"],
            tokenizer_sha256=files["tokenizer.json"],
            onnx_sha256=export_manifest["onnx_sha256"],
            dynamic_sequence=bool(export_manifest.get("dynamic_sequence", False)),
        )
        tokenizer = ContentTokenizer(model_dir)
        rules = build_inference_rules(tokenizer, fixture_cases)
        return cls(triton_config=triton_config, rules=rules)

    def _infer(self, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], bytes]:
        lowered = {k.lower(): v for k, v in headers.items()}
        header_len = int(lowered["inference-header-content-length"])
        req_meta = json.loads(body[:header_len].decode("utf-8"))
        cursor = header_len
        tensors: dict[str, np.ndarray] = {}
        for item in req_meta["inputs"]:
            nbytes = int(item["parameters"]["binary_data_size"])
            shape = tuple(int(dim) for dim in item["shape"])
            arr = np.frombuffer(body[cursor : cursor + nbytes], dtype="<i8").reshape(shape)
            tensors[item["name"]] = arr
            cursor += nbytes

        input_ids = tensors["input_ids"]
        attention_mask = tensors["attention_mask"]
        batch_size, seq_len = input_ids.shape
        logits = np.zeros((batch_size, seq_len, NUM_LABELS), dtype="<f4")
        logits[:, :, 0] = 10.0  # Strong "O" default everywhere.

        for row_idx in range(batch_size):
            active_len = int(attention_mask[row_idx].sum())
            key = tuple(int(tok) for tok in input_ids[row_idx, :active_len].tolist())
            matched = self.rules.get(key)
            if matched is None:
                continue
            label, positions = matched
            b_id = LABEL_TO_ID[f"B-{label}"]
            i_id = LABEL_TO_ID[f"I-{label}"]
            for idx_pos, pos in enumerate(positions):
                if 0 <= pos < seq_len:
                    logits[row_idx, pos, 0] = 0.0
                    logits[row_idx, pos, b_id if idx_pos == 0 else i_id] = 15.0

        raw_logits = np.ascontiguousarray(logits, dtype="<f4").tobytes()
        resp_header = json.dumps(
            {
                "model_name": TRITON_MODEL_NAME,
                "model_version": TRITON_MODEL_VERSION,
                "outputs": [
                    {
                        "name": "logits",
                        "datatype": "FP32",
                        "shape": [batch_size, seq_len, NUM_LABELS],
                        "parameters": {"binary_data_size": len(raw_logits)},
                    }
                ],
            },
            separators=(",", ":"),
        ).encode("utf-8")
        payload = resp_header + raw_logits
        return (
            200,
            {
                "Content-Type": "application/octet-stream",
                "Inference-Header-Content-Length": str(len(resp_header)),
                "Content-Length": str(len(payload)),
            },
            payload,
        )

    def handle_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == f"{self.base_path}/ready":
            return 200, {"Content-Type": "application/json", "Content-Length": "2"}, b"{}"
        if method == "GET" and path == f"{self.base_path}/config":
            raw = json.dumps(self.triton_config).encode("utf-8")
            return 200, {"Content-Type": "application/json", "Content-Length": str(len(raw))}, raw
        if method == "POST" and path == f"{self.base_path}/infer":
            return self._infer(headers, body)
        return 404, {"Content-Type": "application/json", "Content-Length": "2"}, b"{}"


def main() -> None:
    model_dir = Path(os.environ.get("NER_MODEL_DIR", str(PROFILES[DEFAULT_PROFILE].directory)))
    fixture_path = Path(
        os.environ.get("PATH_SPAN_FIXTURE", "/workspace/tests/fixtures/path-span-roundtrip.json")
    )
    port = int(os.environ.get("PORT", "8000"))
    backend = MockTritonPathSpanBackend.from_runtime_model(model_dir, fixture_path)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("content-length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            status, resp_headers, resp_body = backend.handle_request(
                method, self.path, dict(self.headers.items()), body
            )
            self.send_response(status)
            for key, value in resp_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if resp_body:
                self.wfile.write(resp_body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
