"""Compare the pinned source, exported graph and a real internal Triton server."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

try:
    from .export_triton_model import parity_cases, validate_components
    from .model_artifact import MODEL_DIRECTORY, file_sha256, load_and_verify_embedded_manifest
    from .model_contract import INPUT_NAMES, MAX_BATCH_SIZE, SEQUENCE_LENGTH, parse_dynamic_padding
    from .onnx_artifact import load_export_manifest
except ImportError:
    from export_triton_model import parity_cases, validate_components
    from model_artifact import MODEL_DIRECTORY, file_sha256, load_and_verify_embedded_manifest
    from model_contract import INPUT_NAMES, MAX_BATCH_SIZE, SEQUENCE_LENGTH, parse_dynamic_padding
    from onnx_artifact import load_export_manifest


def invalid_tensor_cases(*, dynamic_sequence=False):
    """Server-side invalid tensor cases derived strictly from the ONNX artifact geometry."""
    if dynamic_sequence:
        return (
            (0, 32, "INT64"),
            (MAX_BATCH_SIZE + 1, 32, "INT64"),
            (1, 32, "INT32"),
        )
    return (
        (0, SEQUENCE_LENGTH, "INT64"),
        (MAX_BATCH_SIZE + 1, SEQUENCE_LENGTH, "INT64"),
        (1, SEQUENCE_LENGTH - 1, "INT64"),
        (1, SEQUENCE_LENGTH + 1, "INT64"),
        (1, SEQUENCE_LENGTH, "INT32"),
    )


def client_invalid_tensor_cases(*, dynamic_padding=False):
    """Client-side invalid tensor cases that TritonModel must reject before HTTP."""
    if dynamic_padding:
        return (
            ((0, 32), "INT64"),
            ((MAX_BATCH_SIZE + 1, 32), "INT64"),
            ((1, 0), "INT64"),
            ((1, SEQUENCE_LENGTH + 1), "INT64"),
            ((1, 32), "INT32"),
            ((32,), "INT64"),
        )
    return (
        ((0, SEQUENCE_LENGTH), "INT64"),
        ((MAX_BATCH_SIZE + 1, SEQUENCE_LENGTH), "INT64"),
        ((1, 0), "INT64"),
        ((1, 32), "INT64"),
        ((1, SEQUENCE_LENGTH - 1), "INT64"),
        ((1, SEQUENCE_LENGTH + 1), "INT64"),
        ((1, SEQUENCE_LENGTH), "INT32"),
        ((SEQUENCE_LENGTH,), "INT64"),
    )


def _dynamic_bucket_parity_cases(tokenizer):
    """Extra real supported dynamic bucket shapes for dynamic ONNX artifacts."""
    samples = [
        (["Привет", "Иван Петров"], 32),
        (["Для ООО Север в Туле заданы реквизиты. " * 4], 64),
    ]
    for batch, length in samples:
        if length >= SEQUENCE_LENGTH:
            continue
        inputs = tokenizer(
            batch,
            padding="max_length",
            max_length=length,
            truncation=True,
            return_tensors="pt",
        )
        yield {name: inputs[name] for name in INPUT_NAMES}


def _check_parity_case(model, session, remote, inputs, classify_logits, *, mode):
    import numpy as np
    import torch

    with torch.inference_mode():
        reference = model(**inputs).logits.numpy()
    local = session.run(["logits"], {n: v.numpy() for n, v in inputs.items()})[0]
    actual = remote(**{n: v.numpy() for n, v in inputs.items()}).logits
    score_error = 0.0
    for bias in (0.0, 1.0, 10.0):
        predicted, scores = classify_logits(actual, bias)
        raw = torch.from_numpy(actual)
        probabilities = torch.softmax(raw, dim=-1)
        corrected = raw.clone()
        corrected[..., 0] += bias
        expected_ids = corrected.argmax(-1) if bias else probabilities.argmax(-1)
        expected_scores = probabilities.gather(2, expected_ids.unsqueeze(2)).squeeze(2).numpy()
        if (
            not np.array_equal(predicted, expected_ids.numpy())
            or not np.allclose(scores, expected_scores, atol=2e-7, rtol=2e-6)
        ):
            raise ValueError("NumPy decoding differs from the reference")
        score_error = max(score_error, float(np.max(np.abs(scores - expected_scores))))
    for output in (local, actual):
        if (
            output.shape != reference.shape
            or not np.isfinite(output).all()
            or not np.allclose(output, reference, atol=1e-4, rtol=1e-4)
        ):
            raise ValueError("FP32 parity failed")
    return dict(
        mode=mode,
        batch=len(actual),
        sequence_length=int(actual.shape[1]),
        numpy_score_max_abs=score_error,
        source_ort_max_abs=float(np.max(np.abs(reference - local))),
        source_triton_max_abs=float(np.max(np.abs(reference - actual))),
        ort_triton_max_abs=float(np.max(np.abs(local - actual))),
        argmax_differences=int(np.sum(reference.argmax(-1) != actual.argmax(-1))),
    )


def verify(model_directory, export_root, url, *, dynamic_padding=None, dynamic_sequence=None):
    import httpx
    import numpy as np
    import onnxruntime as ort
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer
    try:
        from .ner.triton_model import TritonModel
        from .ner.triton_recognizer import NERConfigurationError
        from .ner.tokenization import ContentTokenizer
        from .ner.decoding import classify_logits
    except ImportError:
        from ner.triton_model import TritonModel
        from ner.triton_recognizer import NERConfigurationError
        from ner.tokenization import ContentTokenizer
        from ner.decoding import classify_logits

    torch.set_num_threads(1)
    source = load_and_verify_embedded_manifest(model_directory)
    directory = export_root / "tiny2"
    metadata = load_export_manifest(directory / "export-manifest.json", source)
    graph = directory / "1/model.onnx"
    if file_sha256(graph) != metadata["onnx_sha256"]:
        raise ValueError("Graph differs from the trusted export")
    tokenizer = AutoTokenizer.from_pretrained(model_directory, local_files_only=True,
        trust_remote_code=False, use_fast=True, fix_mistral_regex=False)
    model = AutoModelForTokenClassification.from_pretrained(model_directory,
        local_files_only=True, trust_remote_code=False, use_safetensors=True).cpu().eval()
    validate_components(tokenizer, model)
    content_tokenizer = ContentTokenizer(model_directory)
    texts = ["", "password=pine-dawn727", "\u0418\u0432\u0430\u043d \u041f\u0435\u0442\u0440\u043e\u0432",
             "\u0418\u0432\u0430\u0301\u043d \U0001f642\n", "a\u00adb\r\nc", "x " * 1600]
    for text in texts:
        expected = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)
        actual = content_tokenizer(text)
        if (expected["input_ids"] != actual["input_ids"] or expected["offset_mapping"] != actual["offset_mapping"]):
            raise ValueError("Content tokenization differs from the reference")
        ids = actual["input_ids"][:SEQUENCE_LENGTH - 2]
        if (tokenizer.build_inputs_with_special_tokens(ids) != content_tokenizer.build_inputs_with_special_tokens(ids)
            or tokenizer.create_token_type_ids_from_sequences(ids) != content_tokenizer.create_token_type_ids_from_sequences(ids)):
            raise ValueError("Special tokens differ from the reference")
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(graph), options, providers=["CPUExecutionProvider"])
    settings = SimpleNamespace(url=url.rstrip("/"), timeout=60, model_name="tiny2", model_version="1")
    artifact_dynamic = bool(metadata.get("dynamic_sequence", False))
    if dynamic_padding is None and dynamic_sequence is not None:
        dynamic_padding = dynamic_sequence
    client_dynamic = (
        parse_dynamic_padding() if dynamic_padding is None else bool(dynamic_padding)
    )
    rows = []
    request_count = 0

    def _count_request(_request):
        nonlocal request_count
        request_count += 1

    with httpx.Client(
        trust_env=False, timeout=60, event_hooks={"request": [_count_request]}
    ) as client:
        remote = TritonModel(settings, source, model.config.to_dict(), client,
                             export_manifest=metadata, dynamic_padding=client_dynamic)
        client_cases = list(parity_cases(tokenizer, dynamic_sequence=client_dynamic))
        if client_dynamic:
            client_cases.extend(_dynamic_bucket_parity_cases(tokenizer))
        for inputs in client_cases:
            rows.append(
                _check_parity_case(
                    model,
                    session,
                    remote,
                    inputs,
                    classify_logits,
                    mode="dynamic" if client_dynamic else "fixed",
                )
            )

        if artifact_dynamic and not client_dynamic:
            # Confirm the dynamic Triton server still serves real variable-length shapes
            # even when the client runs in fixed-padding fallback mode.
            with httpx.Client(trust_env=False, timeout=60) as dynamic_client:
                server_probe = TritonModel(
                    settings,
                    source,
                    model.config.to_dict(),
                    dynamic_client,
                    export_manifest=metadata,
                    dynamic_padding=True,
                )
                dynamic_only_cases = [
                    case
                    for case in parity_cases(tokenizer, dynamic_sequence=True)
                    if int(case["input_ids"].shape[1]) != SEQUENCE_LENGTH
                ]
                dynamic_only_cases.extend(_dynamic_bucket_parity_cases(tokenizer))
                for inputs in dynamic_only_cases:
                    rows.append(
                        _check_parity_case(
                            model,
                            session,
                            server_probe,
                            inputs,
                            classify_logits,
                            mode="server_dynamic_shape",
                        )
                    )

        client_rejected = []
        for shape, dtype in client_invalid_tensor_cases(dynamic_padding=client_dynamic):
            data = np.zeros(shape, dtype="<i8" if dtype == "INT64" else "<i4")
            before = request_count
            try:
                remote(**{name: data for name in INPUT_NAMES})
            except NERConfigurationError:
                if request_count != before:
                    raise ValueError("Invalid client tensor reached Triton over HTTP") from None
            else:
                raise ValueError(
                    f"Invalid client tensor {shape}/{dtype} was not rejected before HTTP"
                )
            client_rejected.append(
                dict(shape=list(shape), dtype=dtype, http_requests=request_count - before)
            )

        rejected = []
        for batch, sequence, dtype in invalid_tensor_cases(dynamic_sequence=artifact_dynamic):
            data = np.zeros((batch, sequence), dtype="<i8" if dtype == "INT64" else "<i4")
            header = dict(inputs=[dict(name=n, shape=list(data.shape), datatype=dtype,
                parameters=dict(binary_data_size=data.nbytes)) for n in INPUT_NAMES],
                outputs=[dict(name="logits", parameters=dict(binary_data=True))])
            encoded = json.dumps(header).encode()
            response = client.post(settings.url + remote.path + "/infer",
                content=encoded + data.tobytes()*3,
                headers={"Content-Type":"application/octet-stream",
                         "Inference-Header-Content-Length":str(len(encoded))})
            if response.status_code not in {400, 413, 422}:
                raise ValueError("Invalid tensor request was not safely rejected")
            rejected.append(dict(batch=batch, sequence=sequence, dtype=dtype,
                                 status=response.status_code))
        if not remote.ready():
            raise ValueError("Triton did not remain ready after invalid requests")
    print(
        json.dumps(
            dict(
                onnx_sha256=metadata["onnx_sha256"],
                artifact_dynamic_sequence=artifact_dynamic,
                client_dynamic_padding=client_dynamic,
                atol=1e-4,
                rtol=1e-4,
                tokenizer_cases=len(texts),
                cases=rows,
                rejected=rejected,
                client_rejected=client_rejected,
            ),
            sort_keys=True,
        ),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-directory", type=Path, default=MODEL_DIRECTORY)
    parser.add_argument("--export-root", type=Path, default=Path("/export/models"))
    parser.add_argument("--triton-url", required=True)
    parser.add_argument(
        "--dynamic-padding",
        choices=("0", "1"),
        default=None,
        help="Override Analyzer client dynamic padding mode (defaults to PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING)",
    )
    parser.add_argument(
        "--dynamic-sequence",
        action="store_true",
        default=None,
        help="Deprecated alias for --dynamic-padding 1 (server geometry is always read from export-manifest.json)",
    )
    args = parser.parse_args()
    override = None
    if args.dynamic_padding is not None:
        override = args.dynamic_padding == "1"
    elif args.dynamic_sequence is not None:
        override = bool(args.dynamic_sequence)
    verify(
        args.model_directory,
        args.export_root,
        args.triton_url,
        dynamic_padding=override,
    )
