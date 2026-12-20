#!/usr/bin/env python3
"""Load the pinned model and run offline inference without printing input."""

from __future__ import annotations

import json

from model_contract import SEQUENCE_LENGTH
from ner import MODEL_ID, MODEL_REVISION, TritonNERRecognizer
from ner.text_processing import normalize_for_ner
from ner.triton_recognizer import (
    MAX_CONTENT_TOKENS,
    WINDOW_BOUNDARY_SEARCH_TOKENS,
    WINDOW_OVERLAP_TOKENS,
    plan_token_windows,
)


def _attach_shape_recorder(recognizer: TritonNERRecognizer) -> list[list[int]]:
    shapes: list[list[int]] = []
    model = recognizer._model
    client = getattr(model, "client", None)
    if client is None:
        return shapes

    def _on_request(request) -> None:
        if not request.url.path.endswith("/infer"):
            return
        header_len_raw = request.headers.get("Inference-Header-Content-Length")
        if not header_len_raw:
            return
        header = json.loads(request.content[: int(header_len_raw)])
        inputs = header.get("inputs") or []
        if inputs and "shape" in inputs[0]:
            shapes.append([int(dim) for dim in inputs[0]["shape"]])

    hooks = list(client.event_hooks.get("request", []))
    hooks.append(_on_request)
    client.event_hooks["request"] = hooks
    return shapes


def main() -> None:
    recognizer = TritonNERRecognizer()
    recognizer.load_model()
    observed_shapes = _attach_shape_recorder(recognizer)
    runtime = recognizer.runtime_info()
    dynamic_padding = bool(runtime.get("dynamic_padding", False))

    short_text = "Клиент Иван Петров подписал договор номер AB-12345."
    short_results = recognizer.analyze(
        short_text,
        score_threshold=0.0,
    )
    bucket_64_text = (
        "Согласование доступа по заявке. " * 6
        + "Ответственный сотрудник: Ольга Смирнова, ООО Вектор."
    )
    bucket_64_results = recognizer.analyze(
        bucket_64_text,
        score_threshold=0.35,
    )
    bucket_128_text = (
        "Техническое описание внутреннего маршрута без секретных параметров. " * 11
        + "Контакт: Дмитрий Орлов, логин=d.orlov."
    )
    bucket_128_results = recognizer.analyze(
        bucket_128_text,
        score_threshold=0.35,
    )
    bucket_256_text = (
        "Протокол проверки сетевой конфигурации для внутреннего стенда без персональных данных. " * 14
        + "Куратор: Сергей Волков, договор OV-2026/81."
    )
    bucket_256_results = recognizer.analyze(
        bucket_256_text,
        score_threshold=0.35,
    )
    bucket_386_text = (
        "Протокол проверки сетевой конфигурации для внутреннего стенда без персональных данных. " * 26
        + "Ответственный инженер: Павел Морозов, договор OV-2026/92."
    )
    bucket_386_results = recognizer.analyze(
        bucket_386_text,
        score_threshold=0.35,
    )
    long_text = (
        "Служебная запись без чувствительных значений. " * 90
        + "Ответственный: Анна Соколова."
    )
    long_results = recognizer.analyze(
        long_text,
        score_threshold=0.35,
    )
    window_edge_text = (
        "сведения " * 510
        + "куратор Марина Орлова, договор OV-2026/77. "
        + "данные " * 80
    )
    window_edge_results = recognizer.analyze(
        window_edge_text,
        score_threshold=0.35,
    )
    unicode_text = "Клиент Сергеи\u0306 Петров согласовал документ."
    unicode_results = recognizer.analyze(
        unicode_text,
        score_threshold=0.0,
    )
    json_args_text = json.dumps(
        {
            "owner": "Иван Петров",
            "organization": "ООО Север",
            "password": "Mix3d-Value!",
            "contract": "OV-2026/81",
        },
        ensure_ascii=False,
    )
    json_args_results = recognizer.analyze(
        json_args_text,
        score_threshold=0.35,
    )

    result_sets = {
        "short": (short_text, short_results),
        "bucket_64": (bucket_64_text, bucket_64_results),
        "bucket_128": (bucket_128_text, bucket_128_results),
        "bucket_256": (bucket_256_text, bucket_256_results),
        "bucket_386": (bucket_386_text, bucket_386_results),
        "long": (long_text, long_results),
        "window_edge": (window_edge_text, window_edge_results),
        "unicode": (unicode_text, unicode_results),
        "json_args": (json_args_text, json_args_results),
    }
    for scenario, (text, results) in result_sets.items():
        if any(not 0 <= result.start < result.end <= len(text) for result in results):
            raise RuntimeError(f"{scenario} NER result has invalid original offsets")

    expected_long_start = long_text.index("Анна Соколова")
    if not any(
        result.entity_type == "PERSON"
        and result.start == expected_long_start
        and result.end == expected_long_start + len("Анна Соколова")
        for result in long_results
    ):
        raise RuntimeError("long-window NER did not detect the expected tail entity")

    edge_target = "Марина Орлова"
    edge_start = window_edge_text.index(edge_target)
    if not any(
        result.entity_type == "PERSON"
        and result.start == edge_start
        and result.end == edge_start + len(edge_target)
        for result in window_edge_results
    ):
        raise RuntimeError("window-edge NER did not detect the seam-crossing entity")

    normalized_name = "Сергей Петров"
    if not any(
        result.entity_type == "PERSON"
        and unicode_text[result.start : result.end] == "Сергеи\u0306 Петров"
        for result in unicode_results
    ):
        raise RuntimeError(
            f"Unicode NER did not map {len(normalized_name)} normalized characters"
        )

    if not recognizer.is_ready():
        raise RuntimeError("pinned NER model did not reach ready state")

    if not observed_shapes:
        raise RuntimeError("no Triton /infer tensor shapes were observed")
    sequence_lengths = sorted({shape[1] for shape in observed_shapes})
    if dynamic_padding:
        if not any(length < SEQUENCE_LENGTH for length in sequence_lengths):
            raise RuntimeError(
                f"dynamic padding did not send any bucket shorter than {SEQUENCE_LENGTH}: {sequence_lengths}"
            )
        if len(sequence_lengths) < 3:
            raise RuntimeError(
                f"dynamic padding expected multiple distinct buckets, got {sequence_lengths}"
            )
    else:
        if sequence_lengths != [SEQUENCE_LENGTH]:
            raise RuntimeError(
                f"fixed padding expected only sequence length {SEQUENCE_LENGTH}, got {sequence_lengths}"
            )

    token_counts = {
        scenario: len(recognizer._tokenizer(normalize_for_ner(text).text)["input_ids"])
        for scenario, (text, _results) in result_sets.items()
    }
    if not (256 < token_counts["bucket_386"] + 2 <= 386):
        raise RuntimeError(
            f"bucket_386 fixture must land in (256..386] total tokens, got {token_counts['bucket_386'] + 2}"
        )
    if token_counts["long"] <= SEQUENCE_LENGTH - 2:
        raise RuntimeError(
            f"long fixture must exceed one window ({SEQUENCE_LENGTH - 2} tokens), got {token_counts['long']}"
        )

    edge_norm = normalize_for_ner(window_edge_text).text
    edge_enc = recognizer._tokenizer(edge_norm)
    edge_offsets = edge_enc["offset_mapping"]
    edge_windows = plan_token_windows(
        edge_norm,
        edge_offsets,
        max_content_tokens=MAX_CONTENT_TOKENS,
        overlap_tokens=WINDOW_OVERLAP_TOKENS,
        boundary_search_tokens=WINDOW_BOUNDARY_SEARCH_TOKENS,
    )
    edge_norm_start = edge_norm.index(edge_target)
    edge_norm_end = edge_norm_start + len(edge_target)
    edge_tokens = [
        idx for idx, (tok_start, tok_end) in enumerate(edge_offsets)
        if tok_start < edge_norm_end and tok_end > edge_norm_start
    ]
    if (
        len(edge_windows) < 2
        or not edge_tokens
        or not (edge_tokens[0] < edge_windows[0].end_token <= edge_tokens[-1])
    ):
        raise RuntimeError(
            f"window_edge fixture must straddle Window 0 end_token; "
            f"windows={edge_windows}, entity_tokens={edge_tokens}"
        )
    window_edge_geometry = {
        "total_tokens": len(edge_offsets),
        "window_0_end": edge_windows[0].end_token,
        "window_1_start": edge_windows[1].start_token,
        "entity_token_range": [edge_tokens[0], edge_tokens[-1]],
    }

    entity_types = {
        scenario: sorted({result.entity_type for result in results})
        for scenario, (_text, results) in result_sets.items()
    }
    result_counts = {
        scenario: len(results)
        for scenario, (_text, results) in result_sets.items()
    }
    findings = {
        scenario: sorted(
            (result.entity_type, int(result.start), int(result.end))
            for result in results
        )
        for scenario, (_text, results) in result_sets.items()
    }

    print(
        json.dumps(
            {
                "status": "ok",
                "model": MODEL_ID,
                "revision": MODEL_REVISION,
                "onnx_sha256": runtime.get("onnx_sha256"),
                "dynamic_padding": dynamic_padding,
                "state": recognizer.state(),
                "warmed_up": recognizer.is_warmed_up(),
                "input_shapes": observed_shapes,
                "sequence_lengths": sequence_lengths,
                "token_counts": token_counts,
                "window_edge_geometry": window_edge_geometry,
                "result_counts": result_counts,
                "entity_types": entity_types,
                "findings": findings,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
