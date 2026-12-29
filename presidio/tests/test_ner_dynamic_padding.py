"""Unit and contract tests for opt-in NER dynamic sequence padding."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from presidio import analyzer_server
from presidio.model_artifact import ModelFile, ModelManifest
from presidio.model_contract import (
    DYNAMIC_PADDING_ENV,
    INPUT_NAMES,
    MODEL_ID,
    MODEL_REVISION,
    MODEL_VARIANT,
    SEQUENCE_LENGTH,
    parse_dynamic_padding,
    validate_triton_config,
)
from presidio.model_profiles import PROFILES
from presidio.ner.backend_settings import BackendSettings
from presidio.ner.triton_model import TritonModel, label_digest
from presidio.ner.triton_recognizer import (
    EXPECTED_ID2LABEL,
    MAX_CONTENT_TOKENS,
    NERConfigurationError,
    TritonNERRecognizer,
)
from presidio.tests.test_ner import FakeTokenizer
from presidio.tests.test_onnx_artifact import fixture_metadata


def _dynamic_fixture_model(*, dynamic_padding: bool, dynamic_export: bool = True, dynamic_dims: bool = True):
    manifest = ModelManifest(
        PROFILES["tiny2"].model_id,
        PROFILES["tiny2"].revision,
        "BertForTokenClassification",
        "test",
        "test",
        (
            ModelFile("model.safetensors", 1, "a" * 64),
            ModelFile("tokenizer.json", 1, "b" * 64),
        ),
    )
    config = {
        "architectures": ["BertForTokenClassification"],
        "id2label": EXPECTED_ID2LABEL,
    }
    params = {
        "source_model_sha256": "a" * 64,
        "tokenizer_sha256": "b" * 64,
        "label_contract_sha256": label_digest(EXPECTED_ID2LABEL),
        "precision": "fp32",
        "model_profile": "tiny2",
        "onnx_sha256": "c" * 64,
    }
    seq_dim = -1 if dynamic_dims else SEQUENCE_LENGTH
    remote = {
        "backend": "onnxruntime",
        "max_batch_size": 32,
        "parameters": {key: {"string_value": value} for key, value in params.items()},
        "input": [
            {"name": name, "data_type": "TYPE_INT64", "dims": [seq_dim]}
            for name in INPUT_NAMES
        ],
        "output": [
            {"name": "logits", "data_type": "TYPE_FP32", "dims": [seq_dim, 17]}
        ],
        "instance_group": [{"kind": "KIND_CPU"}],
    }
    state: dict = {"last_inputs": None, "all_shapes": [], "last_arrays": None}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ready"):
            return httpx.Response(200)
        if request.url.path.endswith("/config"):
            return httpx.Response(200, json=remote)
        size = int(request.headers["Inference-Header-Content-Length"])
        header = json.loads(request.content[:size])
        state["last_inputs"] = header
        state["request_id_header"] = request.headers.get("X-Ru-LLM-Request-ID")
        shape = header["inputs"][0]["shape"]
        state["all_shapes"].append(tuple(shape))
        payload = request.content[size:]
        offset = 0
        arrays = {}
        for item in header["inputs"]:
            nbytes = item["parameters"]["binary_data_size"]
            arrays[item["name"]] = np.frombuffer(
                payload[offset : offset + nbytes], dtype="<i8"
            ).reshape(item["shape"]).copy()
            offset += nbytes
        state["last_arrays"] = arrays
        logits = np.zeros([*shape, 17], dtype="<f4")
        logits[..., 0] = 5.0
        out = {
            "model_name": "tiny2",
            "model_version": "1",
            "outputs": [
                {
                    "name": "logits",
                    "datatype": "FP32",
                    "shape": list(logits.shape),
                    "parameters": {"binary_data_size": logits.nbytes},
                }
            ],
        }
        encoded = json.dumps(out).encode()
        return httpx.Response(
            200,
            content=encoded + logits.tobytes(),
            headers={"Inference-Header-Content-Length": str(len(encoded))},
        )

    client = httpx.Client(transport=httpx.MockTransport(handle))
    trusted = dict(
        schema_version=2,
        model_profile="tiny2",
        precision="fp32",
        source_model_id=MODEL_ID,
        source_revision=MODEL_REVISION,
        source_variant=MODEL_VARIANT,
        source_model_sha256="a" * 64,
        tokenizer_sha256="b" * 64,
        onnx_sha256="c" * 64,
        label_contract_sha256=label_digest(EXPECTED_ID2LABEL),
        sequence_length=SEQUENCE_LENGTH,
        max_batch_size=32,
        input_names=list(INPUT_NAMES),
        opset=17,
        source_files=[
            dict(path=f.path, size=f.size, sha256=f.sha256) for f in manifest.files
        ],
        versions={
            name: "test"
            for name in (
                "python",
                "torch",
                "transformers",
                "onnx",
                "onnxruntime",
                "tokenizers",
            )
        },
    )
    if dynamic_export:
        trusted["dynamic_sequence"] = True
    model = TritonModel(
        BackendSettings(backend="triton", url="http://test"),
        manifest,
        config,
        client,
        export_manifest=trusted,
        dynamic_padding=dynamic_padding,
    )
    return model, state


class _RecordingDynamicModel:
    def __init__(self):
        self.config = SimpleNamespace(
            architectures=["BertForTokenClassification"],
            id2label=dict(EXPECTED_ID2LABEL),
        )
        self.max_batch_size = 32
        self.graph_digest = "c" * 64
        self.client = SimpleNamespace(close=lambda: None)
        self.calls: list[dict[str, np.ndarray]] = []

    def ready(self):
        return True

    def close(self):
        self.client.close()

    def __call__(self, **kwargs):
        self.calls.append({k: v.copy() for k, v in kwargs.items()})
        batch, seq = kwargs["input_ids"].shape
        logits = np.full((batch, seq, len(EXPECTED_ID2LABEL)), -10.0, dtype=np.float32)
        logits[..., 0] = 10.0
        return SimpleNamespace(logits=logits)


def test_parse_dynamic_padding_defaults_to_false_and_validates():
    assert parse_dynamic_padding(environ={}) is False
    assert parse_dynamic_padding(environ={DYNAMIC_PADDING_ENV: ""}) is False
    assert parse_dynamic_padding(environ={DYNAMIC_PADDING_ENV: "0"}) is False
    assert parse_dynamic_padding(environ={DYNAMIC_PADDING_ENV: "1"}) is True
    for bad in ("true", "false", "2", "yes", "on"):
        with pytest.raises(ValueError, match=DYNAMIC_PADDING_ENV):
            parse_dynamic_padding(environ={DYNAMIC_PADDING_ENV: bad})


@pytest.mark.parametrize("env_value", [None, "0"])
def test_default_behavior_is_fixed_386_padding(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv(DYNAMIC_PADDING_ENV, raising=False)
    else:
        monkeypatch.setenv(DYNAMIC_PADDING_ENV, env_value)
    model, state = _dynamic_fixture_model(
        dynamic_padding=False, dynamic_export=False, dynamic_dims=False
    )
    recognizer = TritonNERRecognizer(
        tokenizer=FakeTokenizer([(0, 6)]),
        model=model,
        o_logit_bias=0.0,
        span_postprocessing="none",
    )
    assert recognizer.runtime_info()["dynamic_padding"] is False
    assert recognizer.analyze("Привет") == []
    assert state["all_shapes"] == [(1, SEQUENCE_LENGTH)]
    assert state["last_inputs"]["inputs"][0]["parameters"]["binary_data_size"] == SEQUENCE_LENGTH * 8


@pytest.mark.parametrize("dynamic", [False, True])
def test_padding_modes_preserve_transport_correlation(dynamic):
    from uuid import uuid4
    from ru_llm_logging import request_id

    model, state = _dynamic_fixture_model(dynamic_padding=dynamic)
    length = 32 if dynamic else SEQUENCE_LENGTH
    inputs = {name: np.zeros((1, length), dtype=np.int64) for name in INPUT_NAMES}
    uid = str(uuid4())
    token = request_id.set(uid)
    try:
        result = model(**inputs).logits
    finally:
        request_id.reset(token)
        model.close()
    assert result.shape == (1, length, len(EXPECTED_ID2LABEL))
    assert state["last_inputs"]["id"] == state["request_id_header"] == uid
    assert state["last_inputs"]["inputs"][0]["parameters"]["binary_data_size"] == length * 8


def test_dynamic_padding_short_text_sends_short_tensor(monkeypatch):
    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "1")
    model, state = _dynamic_fixture_model(
        dynamic_padding=True, dynamic_export=True, dynamic_dims=True
    )
    recognizer = TritonNERRecognizer(
        tokenizer=FakeTokenizer([(0, 6)]),
        model=model,
        o_logit_bias=0.0,
        span_postprocessing="none",
    )
    assert recognizer.runtime_info()["dynamic_padding"] is True
    assert recognizer.analyze("Привет") == []
    # 1 content token + [CLS] + [SEP] = 3 tokens -> quantized to smallest bucket 32 (<< SEQUENCE_LENGTH)
    assert state["all_shapes"] == [(1, 32)]
    assert state["last_inputs"]["inputs"][0]["parameters"]["binary_data_size"] == 32 * 8
    assert state["last_arrays"]["attention_mask"].tolist() == [[1, 1, 1] + [0] * 29]


def test_dynamic_padding_pads_batch_to_bucketed_length_not_386():
    model = _RecordingDynamicModel()
    recognizer = TritonNERRecognizer(
        tokenizer=FakeTokenizer([(0, 1)]),
        model=model,
        dynamic_padding=True,
        o_logit_bias=0.0,
        span_postprocessing="none",
    )
    recognizer._infer_window_batch(
        [[10, 11], [20, 21, 22, 23, 24]],
        [[(0, 1), (1, 2)], [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5)]],
    )
    assert len(model.calls) == 1
    call = model.calls[0]
    # Batch max is 5 content tokens + 2 special tokens = 7 -> bucket 32 (<< SEQUENCE_LENGTH)
    assert call["input_ids"].shape == (2, 32)
    assert call["attention_mask"].tolist() == [
        [1, 1, 1, 1] + [0] * 28,
        [1] * 7 + [0] * 25,
    ]
    assert call["token_type_ids"].tolist() == [[0] * 32, [0] * 32]


def test_dynamic_padding_bucketing_groups_nearby_lengths_for_triton_batching():
    from presidio.model_contract import bucket_sequence_length

    assert bucket_sequence_length(3, 386) == 32
    assert bucket_sequence_length(32, 386) == 32
    assert bucket_sequence_length(33, 386) == 64
    assert bucket_sequence_length(47, 386) == 64
    assert bucket_sequence_length(49, 386) == 64
    assert bucket_sequence_length(51, 386) == 64
    assert bucket_sequence_length(128, 386) == 128
    assert bucket_sequence_length(129, 386) == 256
    assert bucket_sequence_length(257, 386) == 386
    assert bucket_sequence_length(386, 386) == 386
    assert bucket_sequence_length(387, 514) == 514
    assert bucket_sequence_length(513, 514) == 514
    assert bucket_sequence_length(514, 514) == 514
    assert bucket_sequence_length(600, 1026) == 768
    assert bucket_sequence_length(900, 1026) == 1026
    with pytest.raises(ValueError, match="1..386"):
        bucket_sequence_length(0, 386)
    with pytest.raises(ValueError, match="1..386"):
        bucket_sequence_length(387, 386)


def test_verify_triton_export_invalid_tensor_cases_and_compose_wiring():
    from pathlib import Path
    import yaml
    from presidio.verify_triton_export import (
        client_invalid_tensor_cases,
        invalid_tensor_cases,
    )

    fixed = invalid_tensor_cases(dynamic_sequence=False)
    dynamic = invalid_tensor_cases(dynamic_sequence=True)
    assert (1, SEQUENCE_LENGTH - 1, "INT64") in fixed and (1, SEQUENCE_LENGTH + 1, "INT64") in fixed
    assert (1, SEQUENCE_LENGTH - 1, "INT64") not in dynamic and (1, SEQUENCE_LENGTH + 1, "INT64") not in dynamic
    # Dynamic ONNX on Triton legitimately accepts seq=0; zero-length is enforced by the client.
    assert (1, 0, "INT64") not in dynamic
    assert (0, 32, "INT64") in dynamic and (33, 32, "INT64") in dynamic
    assert (1, 32, "INT32") in dynamic

    client_fixed = client_invalid_tensor_cases(dynamic_padding=False)
    client_dynamic = client_invalid_tensor_cases(dynamic_padding=True)
    assert ((1, 0), "INT64") in client_fixed and ((1, SEQUENCE_LENGTH - 1), "INT64") in client_fixed
    assert ((1, 32), "INT64") in client_fixed and ((1, SEQUENCE_LENGTH + 1), "INT64") in client_fixed
    assert ((1, 0), "INT64") in client_dynamic and ((1, SEQUENCE_LENGTH + 1), "INT64") in client_dynamic
    assert ((1, 32), "INT64") not in client_dynamic

    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "docker-compose.ner.yml").read_text())
    analyzer_env = compose["services"]["presidio-analyzer"]["environment"]
    triton_env = compose["services"]["ner-triton"]["environment"]
    build_args = compose["services"]["presidio-analyzer"]["build"]["args"]
    assert build_args["NER_DYNAMIC_SEQUENCE"] == "${NER_DYNAMIC_SEQUENCE:-1}"
    assert "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=${PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING:-1}" in analyzer_env
    assert triton_env["PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING"] == "${PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING:-1}"
    dockerfile = (root / "presidio/Dockerfile").read_text()
    assert "ARG NER_DYNAMIC_SEQUENCE=1" in dockerfile
    assert "--dynamic-sequence" in dockerfile
    assert "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=${NER_DYNAMIC_SEQUENCE}" in dockerfile

    ci_compose = yaml.safe_load((root / "tests/e2e/docker-compose.ner-proxy.yml").read_text())
    ci_analyzer_env = ci_compose["services"]["presidio-analyzer"]["environment"]
    ci_triton_env = ci_compose["services"]["ner-triton"]["environment"]
    assert "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING=${PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING:-1}" in ci_analyzer_env
    assert ci_triton_env["PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING"] == "${PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING:-1}"

    workflow = yaml.safe_load((root / ".github/workflows/ner-model-integration.yml").read_text())
    variants = workflow["jobs"]["ner-suites"]["strategy"]["matrix"]["variant"]
    assert "dynamic-padding" in variants
    steps = workflow["jobs"]["ner-suites"]["steps"]
    three_mode = [
        s for s in steps
        if s.get("if") == "matrix.variant == 'dynamic-padding'"
        and "dynamic_padding_checks.py" in str(s.get("run", ""))
    ]
    assert len(three_mode) == 1


def test_dynamic_padding_still_enforces_max_sequence_length():
    model = _RecordingDynamicModel()
    recognizer = TritonNERRecognizer(
        tokenizer=FakeTokenizer([(0, 1)]),
        model=model,
        dynamic_padding=True,
        o_logit_bias=0.0,
        span_postprocessing="none",
    )
    too_long = list(range(MAX_CONTENT_TOKENS + 1))
    offsets = [(i, i + 1) for i in range(MAX_CONTENT_TOKENS + 1)]
    with pytest.raises(NERConfigurationError, match="content-token contract"):
        recognizer._infer_window_batch([too_long], [offsets])

    triton_model, _ = _dynamic_fixture_model(
        dynamic_padding=True, dynamic_export=True, dynamic_dims=True
    )
    with pytest.raises(NERConfigurationError, match=f"1..{SEQUENCE_LENGTH}"):
        triton_model(
            **{name: np.zeros((1, SEQUENCE_LENGTH + 1), dtype=np.int64) for name in INPUT_NAMES}
        )
    with pytest.raises(NERConfigurationError, match=f"1..{SEQUENCE_LENGTH}"):
        triton_model(
            **{name: np.zeros((1, 0), dtype=np.int64) for name in INPUT_NAMES}
        )


def test_dynamic_padding_fails_closed_against_static_artifact_or_triton_config():
    with pytest.raises(NERConfigurationError, match="dynamic sequence"):
        _dynamic_fixture_model(
            dynamic_padding=True, dynamic_export=False, dynamic_dims=True
        )
    with pytest.raises(NERConfigurationError, match="tensor contract"):
        _dynamic_fixture_model(
            dynamic_padding=True, dynamic_export=True, dynamic_dims=False
        )


def test_triton_entrypoint_dynamic_sequence_config_and_fail_closed(tmp_path, monkeypatch):
    from presidio.triton_entrypoint import configure

    _, metadata = fixture_metadata()
    directory = tmp_path / "tiny2"
    (directory / "1").mkdir(parents=True)
    (directory / "1/model.onnx").write_bytes(b"synthetic-graph")
    (directory / "export-manifest.json").write_text(json.dumps(metadata))

    # Static export manifest writes fixed SEQUENCE_LENGTH when env is 0
    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "0")
    configure(tmp_path)
    fixed_text = (directory / "config.pbtxt").read_text()
    assert fixed_text.count(f"dims: [{SEQUENCE_LENGTH}]") == 3
    assert f"dims: [{SEQUENCE_LENGTH}, 17]" in fixed_text

    # Fail-closed if env enables dynamic padding for static export manifest
    (directory / "config.pbtxt").unlink()
    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "1")
    with pytest.raises(ValueError, match="dynamic sequence"):
        configure(tmp_path)
    assert not (directory / "config.pbtxt").exists()

    # Succeeds and writes dims: [-1] when manifest declares dynamic_sequence=True
    metadata["dynamic_sequence"] = True
    (directory / "export-manifest.json").write_text(json.dumps(metadata))
    configure(tmp_path)
    config_text = (directory / "config.pbtxt").read_text()
    assert config_text.count("dims: [-1]") == 3
    assert "dims: [-1, 17]" in config_text

    # When env is 0 on a dynamic-axis export, Triton config must still keep dims: [-1]
    # so Triton loads the dynamic ONNX graph and serves fixed-length fallback requests.
    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "0")
    configure(tmp_path)
    fallback_text = (directory / "config.pbtxt").read_text()
    assert fallback_text.count("dims: [-1]") == 3
    assert "dims: [-1, 17]" in fallback_text


def test_fixed_padding_fallback_works_against_dynamic_export_and_enforces_fixed_shape():
    triton_model, state = _dynamic_fixture_model(
        dynamic_padding=False, dynamic_export=True, dynamic_dims=True
    )
    out = triton_model(
        **{name: np.zeros((1, SEQUENCE_LENGTH), dtype=np.int64) for name in INPUT_NAMES}
    )
    assert out.logits.shape == (1, SEQUENCE_LENGTH, 17)
    assert state["all_shapes"] == [(1, SEQUENCE_LENGTH)]
    # In fixed-padding mode, short dynamic tensors must still be rejected client-side.
    with pytest.raises(NERConfigurationError, match=f"batch x{SEQUENCE_LENGTH}"):
        triton_model(
            **{name: np.zeros((1, 32), dtype=np.int64) for name in INPUT_NAMES}
        )


def test_validate_triton_config_distinguishes_fixed_and_dynamic_dims():
    _, artifact = fixture_metadata()
    expected = {
        key: artifact[key]
        for key in (
            "source_model_sha256",
            "tokenizer_sha256",
            "label_contract_sha256",
            "onnx_sha256",
        )
    }
    expected.update(precision="fp32", model_profile="tiny2")
    dynamic_config = {
        "parameters": {key: {"string_value": value} for key, value in expected.items()},
        "backend": "onnxruntime",
        "max_batch_size": 32,
        "input": [
            {"name": name, "data_type": "TYPE_INT64", "dims": [-1]}
            for name in INPUT_NAMES
        ],
        "output": [{"name": "logits", "data_type": "TYPE_FP32", "dims": [-1, 17]}],
        "instance_group": [{"kind": "KIND_CPU"}],
    }
    assert validate_triton_config(dynamic_config, expected, dynamic_sequence=True) == 32
    with pytest.raises(ValueError, match="tensor contract"):
        validate_triton_config(dynamic_config, expected, dynamic_sequence=False)


def test_analysis_signature_matches_for_unset_and_zero_and_differs_for_one(monkeypatch):
    assert DYNAMIC_PADDING_ENV in analyzer_server.ANALYSIS_SIGNATURE_ENV_NAMES

    monkeypatch.delenv(DYNAMIC_PADDING_ENV, raising=False)
    sig_unset = analyzer_server._build_analysis_signature()

    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "0")
    sig_zero = analyzer_server._build_analysis_signature()

    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "1")
    sig_one = analyzer_server._build_analysis_signature()

    assert sig_unset == sig_zero
    assert sig_one != sig_zero


@pytest.mark.parametrize("dynamic_padding", [False, True])
@pytest.mark.parametrize("bad_shape", [(), (32,), (1, 32, 1)])
def test_triton_model_rejects_non_2d_tensor_before_indexing_shape(
    dynamic_padding, bad_shape
):
    triton_model, _ = _dynamic_fixture_model(
        dynamic_padding=dynamic_padding,
        dynamic_export=dynamic_padding,
        dynamic_dims=dynamic_padding,
    )
    with pytest.raises(NERConfigurationError, match="Triton input shape"):
        triton_model(
            **{name: np.zeros(bad_shape, dtype=np.int64) for name in INPUT_NAMES}
        )


def test_loader_passes_explicit_false_dynamic_padding_overriding_env(
    monkeypatch, tmp_path
):
    from presidio.ner import triton_recognizer as module

    monkeypatch.setenv(DYNAMIC_PADDING_ENV, "1")
    captured: dict = {}
    fixture, _ = _dynamic_fixture_model(
        dynamic_padding=False, dynamic_export=False, dynamic_dims=False
    )

    def _capture_triton_model(*args, **kwargs):
        captured["kwargs"] = kwargs
        return fixture

    monkeypatch.setattr("presidio.ner.triton_model.TritonModel", _capture_triton_model)
    (tmp_path / "config.json").write_text(json.dumps({"vocab_size": 3}))
    monkeypatch.setattr(
        module,
        "load_and_verify_runtime_artifact",
        lambda _path: SimpleNamespace(
            model_id=PROFILES["tiny2"].model_id,
            revision=PROFILES["tiny2"].revision,
            architecture="BertForTokenClassification",
        ),
    )
    monkeypatch.setattr(
        "presidio.ner.tokenization.ContentTokenizer",
        lambda _p: FakeTokenizer([(0, 4)]),
    )

    recognizer = TritonNERRecognizer(model_directory=tmp_path, dynamic_padding=False)
    recognizer.load_model()

    assert captured["kwargs"]["dynamic_padding"] is False
    assert recognizer.runtime_info()["dynamic_padding"] is False


@pytest.mark.parametrize(
    ("dynamic_padding", "dynamic_export", "dynamic_dims"),
    [
        (False, False, False),
        (True, True, True),
        (False, True, True),
    ],
)
def test_triton_model_client_contract_rejects_invalid_inputs_before_http(
    dynamic_padding, dynamic_export, dynamic_dims
):
    from presidio.verify_triton_export import client_invalid_tensor_cases

    triton_model, state = _dynamic_fixture_model(
        dynamic_padding=dynamic_padding,
        dynamic_export=dynamic_export,
        dynamic_dims=dynamic_dims,
    )
    assert state["all_shapes"] == []

    for shape, dtype in client_invalid_tensor_cases(dynamic_padding=dynamic_padding):
        np_dtype = np.int64 if dtype == "INT64" else np.int32
        before = len(state["all_shapes"])
        with pytest.raises(NERConfigurationError):
            triton_model(**{name: np.zeros(shape, dtype=np_dtype) for name in INPUT_NAMES})
        assert len(state["all_shapes"]) == before

    # Valid shapes succeed and send exact dimensions.
    valid_seq = 32 if dynamic_padding else SEQUENCE_LENGTH
    out = triton_model(**{name: np.zeros((1, valid_seq), dtype=np.int64) for name in INPUT_NAMES})
    assert out.logits.shape == (1, valid_seq, 17)
    assert state["all_shapes"] == [(1, valid_seq)]


@pytest.mark.parametrize("tamper", ["wrong_shape", "wrong_byte_length", "wrong_sha"])
def test_triton_model_keeps_strict_response_and_sha_validation_in_dynamic_mode(tamper):
    from presidio.ner.triton_recognizer import NERUnavailableError

    manifest = ModelManifest(
        PROFILES["tiny2"].model_id,
        PROFILES["tiny2"].revision,
        "BertForTokenClassification",
        "test",
        "test",
        (
            ModelFile("model.safetensors", 1, "a" * 64),
            ModelFile("tokenizer.json", 1, "b" * 64),
        ),
    )
    config = {"architectures": ["BertForTokenClassification"], "id2label": EXPECTED_ID2LABEL}
    server_sha = "d" * 64 if tamper == "wrong_sha" else "c" * 64
    params = {
        "source_model_sha256": "a" * 64,
        "tokenizer_sha256": "b" * 64,
        "label_contract_sha256": label_digest(EXPECTED_ID2LABEL),
        "precision": "fp32",
        "model_profile": "tiny2",
        "onnx_sha256": server_sha,
    }
    remote = {
        "backend": "onnxruntime",
        "max_batch_size": 32,
        "parameters": {k: {"string_value": v} for k, v in params.items()},
        "input": [{"name": n, "data_type": "TYPE_INT64", "dims": [-1]} for n in INPUT_NAMES],
        "output": [{"name": "logits", "data_type": "TYPE_FP32", "dims": [-1, 17]}],
        "instance_group": [{"kind": "KIND_CPU"}],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ready"):
            return httpx.Response(200)
        if request.url.path.endswith("/config"):
            return httpx.Response(200, json=remote)
        logits = np.zeros((1, 32, 17), dtype="<f4")
        reported_shape = [1, 31, 17] if tamper == "wrong_shape" else [1, 32, 17]
        raw_bytes = logits.tobytes()[:-4] if tamper == "wrong_byte_length" else logits.tobytes()
        out = {
            "model_name": "tiny2",
            "model_version": "1",
            "outputs": [
                {
                    "name": "logits",
                    "datatype": "FP32",
                    "shape": reported_shape,
                    "parameters": {"binary_data_size": len(raw_bytes)},
                }
            ],
        }
        encoded = json.dumps(out).encode()
        return httpx.Response(
            200,
            content=encoded + raw_bytes,
            headers={"Inference-Header-Content-Length": str(len(encoded))},
        )

    _, trusted = fixture_metadata()
    trusted.update(
        source_model_sha256="a" * 64,
        tokenizer_sha256="b" * 64,
        onnx_sha256="c" * 64,
        source_files=[dict(path=f.path, size=f.size, sha256=f.sha256) for f in manifest.files],
        dynamic_sequence=True,
    )
    client = httpx.Client(transport=httpx.MockTransport(handle))
    if tamper == "wrong_sha":
        with pytest.raises(NERConfigurationError):
            TritonModel(
                BackendSettings(backend="triton", url="http://test"),
                manifest,
                config,
                client,
                export_manifest=trusted,
                dynamic_padding=True,
            )
        return

    triton_model = TritonModel(
        BackendSettings(backend="triton", url="http://test"),
        manifest,
        config,
        client,
        export_manifest=trusted,
        dynamic_padding=True,
    )
    with pytest.raises(NERUnavailableError) as err:
        triton_model(**{name: np.zeros((1, 32), dtype=np.int64) for name in INPUT_NAMES})
    assert err.value.failure_class == "triton_contract_invalid"


@pytest.mark.parametrize(
    ("artifact_dynamic", "client_dynamic", "should_pass"),
    [
        (False, False, True),
        (True, True, True),
        (True, False, True),
        (False, True, False),
    ],
)
def test_verify_triton_export_matrix_matches_real_triton_semantics(
    monkeypatch, tmp_path, capsys, artifact_dynamic, client_dynamic, should_pass
):
    """Simulate real Triton: dynamic graph ACCEPTS seq=0 and seq=SEQUENCE_LENGTH-1; static rejects !=SEQUENCE_LENGTH."""
    from contextlib import nullcontext
    import sys
    import types
    from presidio import verify_triton_export as vte

    class _FakeTensor:
        def __init__(self, array):
            self._arr = np.asarray(array)

        @property
        def shape(self):
            return self._arr.shape

        def numpy(self):
            return self._arr.copy()

        def clone(self):
            return _FakeTensor(self._arr.copy())

        def new_tensor(self, data):
            return _FakeTensor(np.asarray(data, dtype=self._arr.dtype))

        def fill_(self, value):
            self._arr.fill(value)
            return self

        def __getitem__(self, item):
            val = self._arr[item]
            return _FakeTensor(val) if isinstance(val, np.ndarray) else val

        def __setitem__(self, item, value):
            self._arr[item] = value._arr if isinstance(value, _FakeTensor) else value

        def __iadd__(self, other):
            self._arr += other
            return self

        def argmax(self, axis):
            return _FakeTensor(np.argmax(self._arr, axis=axis))

        def unsqueeze(self, axis):
            return _FakeTensor(np.expand_dims(self._arr, axis=axis))

        def squeeze(self, axis):
            return _FakeTensor(np.squeeze(self._arr, axis=axis))

        def gather(self, axis, index):
            return _FakeTensor(np.take_along_axis(self._arr, index._arr, axis=axis))

    def _fake_softmax(tensor, dim=-1):
        arr = tensor._arr.astype(np.float64)
        shifted = arr - np.max(arr, axis=dim, keepdims=True)
        exps = np.exp(shifted)
        return _FakeTensor((exps / np.sum(exps, axis=dim, keepdims=True)).astype(np.float32))

    fake_torch = types.ModuleType("torch")
    fake_torch.int64 = np.int64
    fake_torch.float32 = np.float32
    fake_torch.set_num_threads = lambda _n: None
    fake_torch.inference_mode = lambda: nullcontext()
    fake_torch.from_numpy = lambda arr: _FakeTensor(arr)
    fake_torch.softmax = _fake_softmax
    fake_torch.ones = lambda shape, dtype=np.int64: _FakeTensor(np.ones(shape, dtype=dtype))
    fake_torch.zeros = lambda shape, dtype=np.int64: _FakeTensor(np.zeros(shape, dtype=dtype))

    graph = tmp_path / "tiny2/1/model.onnx"
    graph.parent.mkdir(parents=True)
    graph.write_bytes(b"synthetic-graph")
    source_manifest, metadata = fixture_metadata()
    if artifact_dynamic:
        metadata["dynamic_sequence"] = True
    else:
        metadata.pop("dynamic_sequence", None)
    (tmp_path / "tiny2/export-manifest.json").write_text(json.dumps(metadata))

    class _FakeTokenizer:
        is_fast = True

        def __len__(self):
            return 100

        def num_special_tokens_to_add(self, pair=False):
            return 2

        def build_inputs_with_special_tokens(self, ids):
            return [1, *ids, 2]

        def create_token_type_ids_from_sequences(self, ids):
            return [0] * (len(ids) + 2)

        def __call__(self, texts, **kwargs):
            if isinstance(texts, str):
                ids = [10, 11] if texts else []
                return {"input_ids": ids, "offset_mapping": [(0, 1)] * len(ids)}
            max_len = kwargs.get("max_length", SEQUENCE_LENGTH)
            seq = max_len if kwargs.get("padding") == "max_length" else min(max_len, 16)
            batch = len(texts)
            return {
                "input_ids": fake_torch.ones((batch, seq), dtype=fake_torch.int64),
                "attention_mask": fake_torch.ones((batch, seq), dtype=fake_torch.int64),
                "token_type_ids": fake_torch.zeros((batch, seq), dtype=fake_torch.int64),
            }

    class _FakeModel:
        def __init__(self):
            self.config = SimpleNamespace(
                architectures=["BertForTokenClassification"],
                id2label=dict(EXPECTED_ID2LABEL),
                vocab_size=100,
                max_position_embeddings=2048,
                to_dict=lambda: {
                    "architectures": ["BertForTokenClassification"],
                    "id2label": dict(EXPECTED_ID2LABEL),
                },
            )

        def cpu(self):
            return self

        def eval(self):
            return self

        def __call__(self, input_ids, **_kwargs):
            batch, seq = input_ids.shape
            logits = np.zeros((batch, seq, 17), dtype=np.float32)
            logits[..., 0] = 3.0
            return SimpleNamespace(logits=_FakeTensor(logits))

    class _FakeSession:
        def run(self, _outputs, inputs):
            batch, seq = inputs["input_ids"].shape
            logits = np.zeros((batch, seq, 17), dtype=np.float32)
            logits[..., 0] = 3.0
            return [logits]

    seq_dim = -1 if artifact_dynamic else SEQUENCE_LENGTH
    params = {
        key: {"string_value": metadata[key]}
        for key in (
            "source_model_sha256",
            "tokenizer_sha256",
            "label_contract_sha256",
            "onnx_sha256",
        )
    }
    params.update(
        precision={"string_value": "fp32"},
        model_profile={"string_value": "tiny2"},
    )
    triton_config = {
        "backend": "onnxruntime",
        "max_batch_size": 32,
        "parameters": params,
        "input": [
            {"name": n, "data_type": "TYPE_INT64", "dims": [seq_dim]} for n in INPUT_NAMES
        ],
        "output": [{"name": "logits", "data_type": "TYPE_FP32", "dims": [seq_dim, 17]}],
        "instance_group": [{"kind": "KIND_CPU"}],
    }

    def triton_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ready"):
            return httpx.Response(200)
        if request.url.path.endswith("/config"):
            return httpx.Response(200, json=triton_config)
        size = int(request.headers["Inference-Header-Content-Length"])
        header = json.loads(request.content[:size])
        inp = header["inputs"][0]
        batch, seq = inp["shape"]
        if inp["datatype"] != "INT64" or not (1 <= batch <= 32):
            return httpx.Response(400, json={"error": "invalid batch or dtype"})
        if not artifact_dynamic and seq != SEQUENCE_LENGTH:
            return httpx.Response(400, json={"error": "static shape mismatch"})
        # Dynamic ONNX on Triton accepts seq=0 and seq=SEQUENCE_LENGTH-1 (reproducing real server behavior).
        logits = np.zeros((batch, seq, 17), dtype="<f4")
        logits[..., 0] = 3.0
        out = {
            "model_name": "tiny2",
            "model_version": "1",
            "outputs": [
                {
                    "name": "logits",
                    "datatype": "FP32",
                    "shape": [batch, seq, 17],
                    "parameters": {"binary_data_size": logits.nbytes},
                }
            ],
        }
        encoded = json.dumps(out).encode()
        return httpx.Response(
            200,
            content=encoded + logits.tobytes(),
            headers={"Inference-Header-Content-Length": str(len(encoded))},
        )

    real_client_cls = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(triton_handler)
        return real_client_cls(*args, **kwargs)

    fake_transformers = types.ModuleType("transformers")
    fake_transformers.AutoTokenizer = SimpleNamespace(
        from_pretrained=lambda *a, **k: _FakeTokenizer()
    )
    fake_transformers.AutoModelForTokenClassification = SimpleNamespace(
        from_pretrained=lambda *a, **k: _FakeModel()
    )
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = lambda: SimpleNamespace()
    fake_ort.InferenceSession = lambda *a, **k: _FakeSession()

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setattr(httpx, "Client", _patched_client)
    monkeypatch.setattr(vte, "load_and_verify_embedded_manifest", lambda _p: source_manifest)
    monkeypatch.setattr(vte, "file_sha256", lambda _p: metadata["onnx_sha256"])
    monkeypatch.setattr(
        "presidio.ner.tokenization.ContentTokenizer",
        lambda _p: _FakeTokenizer(),
    )

    if not should_pass:
        with pytest.raises(NERConfigurationError, match="dynamic sequence"):
            vte.verify(
                tmp_path, tmp_path, "http://triton-test", dynamic_padding=client_dynamic
            )
        return

    vte.verify(tmp_path, tmp_path, "http://triton-test", dynamic_padding=client_dynamic)
    output = json.loads(capsys.readouterr().out)
    assert output["artifact_dynamic_sequence"] is artifact_dynamic
    assert output["client_dynamic_padding"] is client_dynamic
    assert all(item["http_requests"] == 0 for item in output["client_rejected"])
    if artifact_dynamic:
        assert any(case["sequence_length"] != SEQUENCE_LENGTH for case in output["cases"])
        assert all(item["sequence"] != 0 for item in output["rejected"])
        assert all(item["sequence"] != SEQUENCE_LENGTH - 1 for item in output["rejected"])
    else:
        assert all(case["sequence_length"] == SEQUENCE_LENGTH for case in output["cases"])
        assert any(item["sequence"] == SEQUENCE_LENGTH - 1 for item in output["rejected"])
