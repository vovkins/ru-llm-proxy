"""Tests for NER span boundary repair."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from presidio.ner.span_postprocessing import (
    ValueSpanExpansion, expand_value_spans, expand_value_spans_with_evidence, postprocess_spans,
)

PATH_SPAN_FIXTURE = (
    Path(__file__).resolve().parents[2] / "tests/fixtures/path-span-roundtrip.json"
)
PATH_SPAN_CASES = json.loads(PATH_SPAN_FIXTURE.read_text(encoding="utf-8"))


def _spans(text, pieces, score=0.9):
    spans = []
    for fragment, label in pieces:
        start = text.index(fragment)
        spans.append((start, start + len(fragment), label, score))
    return spans


def _values(text, spans):
    return [(text[start:end], label) for start, end, label, _ in spans]


def test_none_mode_returns_model_spans_unchanged():
    text = "документ 2020/АГ/6581."
    spans = _spans(text, [("2020", "CONTRACT_NUMBER"), ("АГ/6581", "CONTRACT_NUMBER")])

    assert postprocess_spans(text, spans, "none") == spans


@pytest.mark.parametrize("source,value,label", [
    ("prefix 12345678 suffix", "12345678", "CONTRACT_NUMBER"),
    ('{"token":"abc+def"}', "abc+def", "AUTH_TOKEN"),
    ('token="abc def"', "abc def", "SECRET_KEY"),
    ("postgresql://svc:pass@host/db", "pass", "PASSWORD"),
    ("https://host/api?token=abc+def&other=ok", "abc+def", "AUTH_TOKEN"),
    ("Договор № АБ-123/25 подписан", "АБ-123/25", "CONTRACT_NUMBER"),
    (" prefix token=abc+def suffix", "abc+def", "AUTH_TOKEN"),
])
def test_bounded_value_evidence_reuses_existing_span_expansion(source, value, label):
    start = source.index(value)
    span = (start, start + 1, label, .8)
    result, = expand_value_spans_with_evidence(source, [span], "secrets-contracts")
    assert result.span == (start, start + len(value), label, .8)
    assert result.left_confirmed and result.right_confirmed
    assert expand_value_spans(source, [span], "secrets-contracts") == [result.span]


@pytest.mark.parametrize("source,start,end,label", [
    ("abcdef", 0, 6, "AUTH_TOKEN"),
    ("abc def", 0, 7, "AUTH_TOKEN"),
    ('{"a":"abc","b":"def"}', 7, 19, "AUTH_TOKEN"),
    ("https://svc:pass@host/db", 0, 5, "AUTH_TOKEN"),
    ('{"person":"Ivan"}', 11, 15, "PERSON"),
])
def test_unknown_ranges_do_not_masquerade_as_confirmed_internal_edges(source, start, end, label):
    result, = expand_value_spans_with_evidence(source, [(start, end, label, .8)], "secrets-contracts")
    assert not result.left_confirmed and not result.right_confirmed


def test_credential_label_coverage_is_not_relabelled_as_value_boundary():
    source = " prefix PASSWORD=abcdef suffix"
    start = source.index("WORD")
    result, = expand_value_spans_with_evidence(source, [(start, start + 4, "PASSWORD", .8)], "secrets-contracts")
    assert result.span == (start, source.index(" suffix"), "PASSWORD", .8)
    assert not result.left_confirmed and result.right_confirmed


def test_contract_fragments_expand_without_guessing_an_unconfirmed_final_dot():
    text = "Статус обработки: успешно завершено для документа 2020/АГ/6581."
    spans = _spans(text, [("2020", "CONTRACT_NUMBER"), ("АГ/6581", "CONTRACT_NUMBER")])

    result = postprocess_spans(text, spans, "secrets-contracts")

    assert _values(text, result) == [("2020/АГ/6581.", "CONTRACT_NUMBER")]


def test_secrets_mode_leaves_contract_numbers_untouched():
    text = "документ 2020/АГ/6581."
    spans = _spans(text, [("2020", "CONTRACT_NUMBER"), ("АГ/6581", "CONTRACT_NUMBER")])

    assert postprocess_spans(text, spans, "secrets") == spans


def test_credential_fragments_preserve_types_until_common_merge():
    text = "MINIO_SECRET_KEY=whsec_NJ09mthHfqlQs3gps+biyjd"
    spans = _spans(
        text,
        [
            ("whsec_NJ09mthHf", "SECRET_KEY"),
            ("qlQs3gps", "AUTH_TOKEN"),
            ("biyjd", "SECRET_KEY"),
        ],
    )

    result = postprocess_spans(text, spans, "secrets")

    assert _values(text, result) == [
        ("whsec_NJ09mthHfqlQs3gps+biyjd", "AUTH_TOKEN"),
        ("whsec_NJ09mthHfqlQs3gps+biyjd", "SECRET_KEY"),
    ]


def test_partial_login_expands_but_stops_at_dsn_separators():
    text = "DATABASE_URL=postgresql://svc-media-eu1-a9b9:1592@db-master:5432/app"
    spans = _spans(text, [("svc-media", "LOGIN"), ("1592", "PASSWORD")])

    result = postprocess_spans(text, spans, "secrets-contracts")

    assert _values(text, result) == [
        ("svc-media-eu1-a9b9", "LOGIN"),
        ("1592", "PASSWORD"),
    ]


def test_middle_of_key_expands_including_ambiguous_sentence_dot():
    text = "Не забудьте, проверьте ключ 6sm7eRYoUhbhwBDHkQezdo9YdN0wOxe3x20tZycn."
    spans = _spans(text, [("hwBDHkQezdo9YdN0wOx", "SECRET_KEY")])

    result = postprocess_spans(text, spans, "secrets")

    assert _values(text, result) == [
        ("6sm7eRYoUhbhwBDHkQezdo9YdN0wOxe3x20tZycn.", "SECRET_KEY")
    ]


def test_fragments_separated_by_a_delimiter_stay_separate():
    text = "login=admin password=hunter2"
    spans = _spans(text, [("admin", "LOGIN"), ("hunter2", "PASSWORD")])

    result = postprocess_spans(text, spans, "secrets")

    assert _values(text, result) == [("admin", "LOGIN"), ("hunter2", "PASSWORD")]


def test_expanded_value_keeps_each_original_score():
    text = "token=abc+def"
    spans = [(6, 9, "AUTH_TOKEN", 0.9), (10, 13, "AUTH_TOKEN", 0.6)]

    assert postprocess_spans(text, spans, "secrets") == [
        (6, 13, "AUTH_TOKEN", 0.6), (6, 13, "AUTH_TOKEN", 0.9),
    ]


def test_person_and_location_are_never_changed():
    text = "Иван Петров из Москвы."
    spans = _spans(text, [("Иван Петров", "PERSON"), ("Москвы", "LOCATION")])

    assert postprocess_spans(text, spans, "secrets-contracts") == spans


def test_expansion_overlap_is_deferred_to_the_common_merger():
    text = "key=abcdef"
    spans = [(4, 6, "SECRET_KEY", 0.9), (7, 9, "PERSON", 0.8)]

    result = postprocess_spans(text, spans, "secrets")

    assert _values(text, result) == [("abcdef", "SECRET_KEY"), ("de", "PERSON")]


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError, match="unknown span post-processing mode"):
        postprocess_spans("x", [], "aggressive")


def test_value_expansion_preserves_associations_before_final_deduplication():
    text = 'key="abcdef"'
    spans = [(8, 10, "AUTH_TOKEN", .8), (5, 6, "AUTH_TOKEN", .8), (8, 10, "AUTH_TOKEN", .8)]
    assert expand_value_spans(text, spans, "secrets-contracts") == [(5, 11, "AUTH_TOKEN", .8)] * 3
    assert postprocess_spans(text, spans, "secrets-contracts") == [(5, 11, "AUTH_TOKEN", .8)]


@pytest.mark.parametrize("mode,kind", [("none", "AUTH_TOKEN"), ("secrets-contracts", "PERSON")])
def test_disabled_or_unhandled_expansion_keeps_order_and_duplicates(mode, kind):
    spans = [(3, 4, kind, .9), (0, 1, kind, .8), (3, 4, kind, .9)]
    assert expand_value_spans("abcdef", spans, mode) == spans
    assert postprocess_spans("abcdef", spans, mode) == spans


@pytest.mark.parametrize(
    "source,fragment,label,expected,field_name",
    [
        (
            '{"workdir":"/Users/dev/.local/share/jobs/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "87180033dc8e40ce866830b6271c144a",
            None,
        ),
        (
            "/Users/dev/.local/share/jobs/cases/61967/87180033dc8e40ce866830b6271c144a",
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "87180033dc8e40ce866830b6271c144a",
            "workdir",
        ),
        (
            "cd /Users/dev/Documents/projects/development/__P4P_23625d837eade307c6c5fb11_1__-B",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
            None,
        ),
        (
            'cd "/Users/dev/Documents/projects/__P4P_23625d837eade307c6c5fb11_1__-B"',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
            None,
        ),
        (
            '{"file_path":"sources/automation/src/main/java/ru/__P4P_23625d837eade307c6c5fb11_2__/WebViewActions.kt"}',
            "23625d837eade",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_2__",
            None,
        ),
        (
            "sources/automation/src/main/java/ru/__P4P_23625d837eade307c6c5fb11_2__/WebViewActions.kt",
            "23625d837eade",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_2__",
            "path",
        ),
        (
            "workdir=/tmp/secrets/sk_live_abc123def456/config.json",
            "abc123def456",
            "SECRET_KEY",
            "sk_live_abc123def456",
            None,
        ),
        (
            "pwd && cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
            "command",
        ),
        (
            'cd "/Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B" && pwd',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
            "command",
        ),
    ],
)
def test_confirmed_path_bounds_secret_and_auth_expansion_to_segment(
    source, fragment, label, expected, field_name
):
    spans = _spans(source, [(fragment, label)])
    result = postprocess_spans(source, spans, "secrets-contracts", field_name=field_name)
    assert _values(source, result) == [(expected, label)]
    # Verify path outside the masked segment stays intact.
    start, end, _, _ = result[0]
    if "/" in source:
        assert "/" in (source[:start] + source[end:])


@pytest.mark.parametrize(
    "source,fragment,label,expected,field_name",
    [
        # Unpadded Base64 with slashes in plain text, neutral JSON, and path field.
        (
            "alpha/bravo/charly/delta",
            "bravo",
            "AUTH_TOKEN",
            "alpha/bravo/charly/delta",
            None,
        ),
        (
            '{"value":"alpha/bravo/charly/delta"}',
            "bravo",
            "AUTH_TOKEN",
            "alpha/bravo/charly/delta",
            None,
        ),
        (
            "alpha/bravo/charly/delta",
            "bravo",
            "AUTH_TOKEN",
            "alpha/bravo/charly/delta",
            "path",
        ),
        # Leading slash does NOT clear Base64 ambiguity even inside confirmed workdir/cd.
        (
            '{"workdir":"/alpha/bravo/charly/xxxx"}',
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/xxxx",
            None,
        ),
        (
            "/alpha/bravo/charly/xxxx",
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/xxxx",
            "workdir",
        ),
        (
            '{"workdir":"/alpha/bravo/charly/xxw"}',
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/xxw",
            None,
        ),
        (
            "cd /alpha/bravo/charly/xxxx",
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/xxxx",
            "command",
        ),
        # Leading slash without confirmed path role stays full-value.
        (
            "/alpha/bravo/charly/delta",
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/delta",
            None,
        ),
        (
            '{"data":"/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a",
            None,
        ),
        # Secret or neutral field containing 'cd ...' must NOT narrow.
        (
            '{"token":"cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit"}',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit",
            None,
        ),
        (
            "cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "/Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            "token",
        ),
        (
            '{"value":"cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit"}',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit",
            None,
        ),
        (
            'token="cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B"',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            None,
        ),
        # Quoted or non-command 'cd ...' inside command must NOT narrow.
        (
            '{"command":"echo \'cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B\'"}',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "echo 'cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B'",
            None,
        ),
        (
            "echo 'cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B'",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "/Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            "command",
        ),
        (
            '{"command":"echo \\"x; cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B\\""}',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            'echo \\"x; cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B\\"',
            None,
        ),
        (
            'echo "x; cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B"',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "/Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            "command",
        ),
        (
            "echo cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "/Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B",
            "command",
        ),
        # Nearby path field must not leak path role onto a separate secret field.
        (
            '{"workdir":"/tmp/ok","secret":"/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a",
            None,
        ),
        # Explicit secret/token fields stay full-value.
        (
            "api_key=YdEUNMqr/vy6XxHpAUkrS7KNcAgvpYoRYedpssyN",
            "vy6XxHpAUkrS7K",
            "SECRET_KEY",
            "YdEUNMqr/vy6XxHpAUkrS7KNcAgvpYoRYedpssyN",
            None,
        ),
        (
            '{"aws_secret":"wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}',
            "K7MDENG",
            "SECRET_KEY",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            None,
        ),
        (
            '{"token":"aBcDeF12/gHiJkL34/mNoPqR56/sTuVwX78"}',
            "gHiJkL34",
            "AUTH_TOKEN",
            "aBcDeF12/gHiJkL34/mNoPqR56/sTuVwX78",
            None,
        ),
        # Finding crossing two segments keeps full value even inside confirmed workdir.
        (
            '{"workdir":"/Users/dev/seg1/seg2/file.txt"}',
            "seg1/seg2",
            "SECRET_KEY",
            "/Users/dev/seg1/seg2/file.txt",
            None,
        ),
        # LOGIN and PASSWORD are never narrowed.
        (
            '{"workdir":"/Users/u_fensarjin_879/project/file.txt"}',
            "u_fensarjin_879",
            "LOGIN",
            "/Users/u_fensarjin_879/project/file.txt",
            None,
        ),
        (
            "/Users/pass_secret_879/project/file.txt",
            "pass_secret_879",
            "PASSWORD",
            "/Users/pass_secret_879/project/file.txt",
            "workdir",
        ),
    ],
)
def test_unconfirmed_base64_crossing_and_other_classes_keep_full_value_expansion(
    source, fragment, label, expected, field_name
):
    spans = _spans(source, [(fragment, label)])
    result = postprocess_spans(source, spans, "secrets-contracts", field_name=field_name)
    assert _values(source, result) == [(expected, label)]


class _CharTokenizer:
    """Minimal character-level tokenizer for driving real TritonNERRecognizer end-to-end."""

    is_fast = True

    def __call__(
        self,
        text,
        *,
        add_special_tokens=False,
        padding=False,
        return_attention_mask=False,
        return_offsets_mapping=True,
        truncation=False,
    ):
        del add_special_tokens, padding, return_attention_mask, return_offsets_mapping, truncation
        return {
            "input_ids": [index + 1 for index in range(len(text))],
            "offset_mapping": [(index, index + 1) for index in range(len(text))],
        }


def _make_fixed_inference_recognizer(monkeypatch, fragment: str, label: str, score: float = 0.95):
    """Build a real TritonNERRecognizer mocking only inference, keeping real postprocessing."""
    from presidio.ner.triton_recognizer import TokenPrediction
    from presidio.tests.test_ner import FakeModel, make_recognizer

    instance = make_recognizer(
        tokenizer=_CharTokenizer(),
        model=FakeModel(),
        span_postprocessing="secrets-contracts",
    )
    current_texts: dict[tuple[int, ...], str] = {}
    orig_tokenize = instance._tokenize_content

    def tracking_tokenize(text: str):
        ids, offsets = orig_tokenize(text)
        current_texts[tuple(ids)] = text
        return ids, offsets

    def fake_infer_window_batch(id_windows, offset_windows):
        batch = []
        for ids, offsets in zip(id_windows, offset_windows):
            window_text = current_texts.get(tuple(ids), "")
            frag_start = window_text.find(fragment) if fragment and window_text else -1
            frag_end = frag_start + len(fragment) if frag_start != -1 else -1
            preds = []
            for tok_start, tok_end in offsets:
                if frag_start != -1 and frag_start <= tok_start < tok_end <= frag_end:
                    tag = f"B-{label}" if tok_start == frag_start else f"I-{label}"
                    preds.append(TokenPrediction(label=tag, start=tok_start, end=tok_end, score=score))
                else:
                    preds.append(TokenPrediction(label="O", start=tok_start, end=tok_end, score=0.99))
            batch.append(preds)
        return batch

    monkeypatch.setattr(instance, "_tokenize_content", tracking_tokenize)
    monkeypatch.setattr(instance, "_infer_window_batch", fake_infer_window_batch)
    return instance


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
@pytest.mark.parametrize("case", PATH_SPAN_CASES, ids=lambda c: c["id"])
def test_analyzer_end_to_end_exact_coordinates_for_fixture_cases(
    monkeypatch, input_kind, case
):
    from presidio import analyzer_server as server

    source = case["source"]
    fragment = case["fragment"]
    label = case["label"]
    expected = (
        case["expected_json_arguments"]
        if input_kind == "json_arguments"
        else case["expected_text"]
    )
    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, label)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == label
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), label, expected)]


@pytest.mark.parametrize("base64_policy", ["content", "logistic"])
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
@pytest.mark.parametrize("case", PATH_SPAN_CASES, ids=lambda c: c["id"])
def test_analyzer_full_pipeline_preserves_contract_under_both_base64_policies(
    monkeypatch, base64_policy, input_kind, case
):
    from presidio import analyzer_server as server

    source = case["source"]
    fragment = case["fragment"]
    label = case["label"]
    expected = (
        case["expected_json_arguments"]
        if input_kind == "json_arguments"
        else case["expected_text"]
    )
    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, label)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    b64_recognizers = [
        rec for rec in server.analyzer.registry.recognizers
        if isinstance(rec, server.Base64DataRecognizer)
    ]
    assert b64_recognizers, "Base64DataRecognizer must be registered in analyzer"
    for rec in b64_recognizers:
        monkeypatch.setattr(rec, "policy", base64_policy)

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    exp_start = source.index(expected)
    exp_end = exp_start + len(expected)
    covered = set()
    for ent in response.entities:
        covered.update(range(ent["start"], ent["end"]))
    # Full required coverage must always be masked.
    assert set(range(exp_start, exp_end)) <= covered
    # On confirmed narrowed paths, safe segments must stay uncovered.
    for safe_segment in case["safe_segments_preserved"]:
        safe_start = source.index(safe_segment)
        safe_range = set(range(safe_start, safe_start + len(safe_segment)))
        assert safe_range.isdisjoint(covered), (
            base64_policy, input_kind, case["id"], safe_segment, response.entities
        )


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
@pytest.mark.parametrize(
    "source,fragment,label,expected",
    [
        # Relative file tool path narrows to segment.
        (
            '{"file_path":"sources/automation/src/main/java/ru/__P4P_23625d837eade307c6c5fb11_2__/WebViewActions.kt"}',
            "23625d837eade",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_2__",
        ),
        # Leading slash in neutral field keeps full value.
        (
            '{"data":"/alpha/bravo/charly/delta"}',
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/delta",
        ),
        # Explicit secret field keeps full value.
        (
            '{"token":"/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a",
        ),
        # Finding crossing two segments in workdir keeps full value.
        (
            '{"workdir":"/Users/dev/seg1/seg2/file.txt"}',
            "seg1/seg2",
            "SECRET_KEY",
            "/Users/dev/seg1/seg2/file.txt",
        ),
        # LOGIN and PASSWORD are never narrowed even inside workdir.
        (
            '{"workdir":"/Users/u_fensarjin_879/project/file.txt"}',
            "u_fensarjin_879",
            "LOGIN",
            "/Users/u_fensarjin_879/project/file.txt",
        ),
        (
            '{"workdir":"/Users/pass_secret_879/project/file.txt"}',
            "pass_secret_879",
            "PASSWORD",
            "/Users/pass_secret_879/project/file.txt",
        ),
    ],
)
def test_analyzer_end_to_end_additional_exact_coordinates(
    monkeypatch, input_kind, source, fragment, label, expected
):
    from presidio import analyzer_server as server

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, label)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == label
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), label, expected)]


def test_analyzer_json_arguments_handles_escaped_key_and_slashes(monkeypatch):
    from presidio import analyzer_server as server

    source = r'{"\u0077orkdir":"\/Users\/dev\/cases\/61967\/87180033dc8e40ce866830b6271c144a"}'
    fragment = "40ce866830b6271c144a"
    expected = "87180033dc8e40ce866830b6271c144a"

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, "SECRET_KEY")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind="json_arguments",
        )
    )
    matched = [
        (ent["start"], ent["end"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "SECRET_KEY"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), expected)]


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_preserves_independent_whole_container_finding_in_confirmed_path(monkeypatch, input_kind):
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_STRUCTURAL

    full_path = "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
    source = f'{{"workdir":"{full_path}"}}'
    fragment = "40ce866830b6271c144a"

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, "SECRET_KEY", score=0.9)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    def fake_deterministic(text, **_kwargs):
        if full_path not in text:
            return []
        start = text.index(full_path)
        return [
            RecognizerResult(
                entity_type="SECRET_KEY",
                start=start,
                end=start + len(full_path),
                score=0.95,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_STRUCTURAL},
            )
        ]

    monkeypatch.setattr(server.analyzer, "analyze", fake_deterministic)
    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    matched = [
        (ent["start"], ent["end"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "SECRET_KEY"
    ]
    exp_start = source.index(full_path)
    assert matched == [(exp_start, exp_start + len(full_path), full_path)]


def test_mock_triton_path_span_backend_binary_protocol_end_to_end(monkeypatch):
    """Verify mock_triton_path_span binary HTTP protocol directly against real TritonModel and Analyzer."""
    import httpx
    from presidio import analyzer_server as server
    from presidio.model_artifact import ModelFile, ModelManifest
    from presidio.model_contract import INPUT_NAMES, MODEL_ID, MODEL_REVISION, MODEL_VARIANT, SEQUENCE_LENGTH
    from presidio.model_profiles import PROFILES
    from presidio.ner.backend_settings import BackendSettings
    from presidio.ner.triton_model import TritonModel, label_digest
    from presidio.ner.triton_recognizer import EXPECTED_ID2LABEL
    from presidio.tests.test_ner import make_recognizer
    from tests.e2e.mock_triton_path_span import (
        MockTritonPathSpanBackend,
        build_inference_rules,
        build_triton_config,
    )

    class _ContractCharTokenizer:
        is_fast = True
        cls_token_id = 101
        sep_token_id = 102
        pad_token_id = 0

        def __call__(
            self,
            text,
            *,
            add_special_tokens=False,
            padding=False,
            return_attention_mask=False,
            return_offsets_mapping=True,
            truncation=False,
        ):
            del add_special_tokens, padding, return_attention_mask, return_offsets_mapping, truncation
            return {
                "input_ids": [ord(ch) + 1000 for ch in text],
                "offset_mapping": [(idx, idx + 1) for idx in range(len(text))],
            }

        def build_inputs_with_special_tokens(self, input_ids):
            return [self.cls_token_id, *input_ids, self.sep_token_id]

        def create_token_type_ids_from_sequences(self, input_ids):
            return [0] * (len(input_ids) + 2)

    tokenizer = _ContractCharTokenizer()
    triton_config = build_triton_config(
        source_model_sha256="a" * 64,
        tokenizer_sha256="b" * 64,
        onnx_sha256="c" * 64,
    )
    rules = build_inference_rules(tokenizer, PATH_SPAN_CASES)
    backend = MockTritonPathSpanBackend(triton_config=triton_config, rules=rules)

    def transport_handler(request: httpx.Request) -> httpx.Response:
        status, resp_headers, resp_body = backend.handle_request(
            request.method,
            request.url.path,
            dict(request.headers.items()),
            request.content,
        )
        return httpx.Response(status, headers=resp_headers, content=resp_body)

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
        source_files=[dict(path=f.path, size=f.size, sha256=f.sha256) for f in manifest.files],
        versions={name: "test" for name in ("python", "torch", "transformers", "onnx", "onnxruntime", "tokenizers")},
    )
    client = httpx.Client(transport=httpx.MockTransport(transport_handler))
    model = TritonModel(
        BackendSettings(backend="triton", url="http://test"),
        manifest,
        config,
        client,
        export_manifest=trusted,
    )
    try:
        recognizer = make_recognizer(
            tokenizer=tokenizer,
            model=model,
            span_postprocessing="secrets-contracts",
            o_logit_bias=1.0,
        )
        monkeypatch.setattr(server, "ner_recognizer", recognizer)
        monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
        monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
        monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

        # Warmup/ordinary text returns zero entities.
        warmup = server._analyze_sync(
            server.AnalyzeRequest(text="Проверка готовности NER.", language="ru", score_threshold=0.35)
        )
        assert warmup.entities == []

        # Every path-span fixture case passes through real TritonModel binary HTTP + real postprocessing.
        for case in PATH_SPAN_CASES:
            for input_kind in ("text", "json_arguments"):
                source = case["source"]
                label = case["label"]
                expected = (
                    case["expected_json_arguments"]
                    if input_kind == "json_arguments"
                    else case["expected_text"]
                )
                response = server._analyze_sync(
                    server.AnalyzeRequest(
                        text=source,
                        language="ru",
                        score_threshold=0.35,
                        input_kind=input_kind,
                    )
                )
                matched = [
                    (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
                    for ent in response.entities
                    if ent["entity_type"] == label
                ]
                exp_start = source.index(expected)
                assert matched == [(exp_start, exp_start + len(expected), label, expected)], (
                    case["id"], input_kind, matched
                )
    finally:
        model.close()


def test_analyzer_json_arguments_batch_and_sequential_parity_with_field_context(monkeypatch):
    """Batched and sequential paths must agree on field_name without leaking context across scalars."""
    from presidio import analyzer_server as server

    path_val = "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
    fragment = "40ce866830b6271c144a"
    narrowed_val = "87180033dc8e40ce866830b6271c144a"
    source = json.dumps(
        {
            "workdir": path_val,
            "note": path_val,
            "token": path_val,
            "file_path": "/tmp/example/bravo/file.txt",
        },
        ensure_ascii=False,
    )

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, "SECRET_KEY")
    batch_infer_calls: list[int] = []
    orig_infer = recognizer._infer_window_batch

    def counting_infer(window_ids, window_offsets):
        batch_infer_calls.append(len(window_ids))
        return orig_infer(window_ids, window_offsets)

    monkeypatch.setattr(recognizer, "_infer_window_batch", counting_infer)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    # Batched path (uses analyze_batch from #152).
    batched_response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind="json_arguments",
        )
    )
    batched_calls = list(batch_infer_calls)
    batch_infer_calls.clear()

    # Sequential path (forced via instance attribute on analyze, matching analyzer_server switch).
    orig_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
    seq_response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind="json_arguments",
        )
    )
    seq_calls = list(batch_infer_calls)

    batched_spans = [
        (e["start"], e["end"], e["entity_type"], source[e["start"]:e["end"]])
        for e in batched_response.entities
    ]
    seq_spans = [
        (e["start"], e["end"], e["entity_type"], source[e["start"]:e["end"]])
        for e in seq_response.entities
    ]
    assert batched_spans == seq_spans
    # workdir narrows to segment; note (neutral) and token (secret) keep full path.
    assert [s[3] for s in batched_spans] == [narrowed_val, path_val, path_val]
    # Batched path combines windows across scalars into fewer Triton calls than sequential.
    assert len(batched_calls) < len(seq_calls)
    assert max(batched_calls) > 1


def test_analyzer_json_arguments_key_never_receives_value_field_name(monkeypatch):
    """Key scalars must not inherit field_name from their value or adjacent fields."""
    from presidio import analyzer_server as server

    key_path = "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
    fragment = "40ce866830b6271c144a"
    source = json.dumps({"workdir": "ok", key_path: "val"}, ensure_ascii=False)

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, "SECRET_KEY")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind="json_arguments",
        )
    )
    matched = [
        (e["entity_type"], source[e["start"]:e["end"]])
        for e in response.entities
        if e["entity_type"] == "SECRET_KEY"
    ]
    assert matched == [("SECRET_KEY", key_path)]


def test_analyzer_json_arguments_oversized_and_multichunk_parity(monkeypatch):
    """Oversized single scalar and multi-chunk scalar keep parity between batched and sequential."""
    from presidio import analyzer_server as server

    # 1. Oversized single scalar (> _batch_max_logical_windows) in workdir vs token.
    fragment = "40ce866830b6271c144a"
    long_path = "/Users/dev/" + "/".join(f"dir{i}" for i in range(30)) + "/87180033dc8e40ce866830b6271c144a"
    source = json.dumps({"workdir": long_path, "token": long_path}, ensure_ascii=False)

    recognizer = _make_fixed_inference_recognizer(monkeypatch, fragment, "SECRET_KEY")
    recognizer._batch_max_logical_windows = 1
    recognizer._batch_max_tokens = 10
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    batched = server._analyze_sync(
        server.AnalyzeRequest(text=source, language="ru", score_threshold=0.35, input_kind="json_arguments")
    )
    orig_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
    sequential = server._analyze_sync(
        server.AnalyzeRequest(text=source, language="ru", score_threshold=0.35, input_kind="json_arguments")
    )
    monkeypatch.delattr(recognizer, "analyze")

    assert [(e["start"], e["end"], e["entity_type"]) for e in batched.entities] == [
        (e["start"], e["end"], e["entity_type"]) for e in sequential.entities
    ]
    assert [source[e["start"]:e["end"]] for e in batched.entities] == [
        "87180033dc8e40ce866830b6271c144a",
        long_path,
    ]

    # 2. Multi-chunk scalar: artificial chunk boundary disables field_name narrowing consistently.
    orig_plan = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan(
            text, max_chunk_characters=140, overlap_characters=40, boundary_search_characters=24
        ),
    )
    chunked_val = (
        ("padding " * 15)
        + "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
        + " trailing"
    )
    planned = server.plan_text_chunks(chunked_val)
    assert len(planned) >= 2
    chunked_source = json.dumps({"workdir": chunked_val}, ensure_ascii=False)
    batched_c = server._analyze_sync(
        server.AnalyzeRequest(text=chunked_source, language="ru", score_threshold=0.35, input_kind="json_arguments")
    )
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
    seq_c = server._analyze_sync(
        server.AnalyzeRequest(text=chunked_source, language="ru", score_threshold=0.35, input_kind="json_arguments")
    )
    assert [(e["start"], e["end"], e["entity_type"]) for e in batched_c.entities] == [
        (e["start"], e["end"], e["entity_type"]) for e in seq_c.entities
    ]
    assert [chunked_source[e["start"]:e["end"]] for e in batched_c.entities] == [
        "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
    ]


@pytest.mark.parametrize(
    "command_value,expected_in_text,expected_in_json_args",
    [
        # Positive controls: genuine cd / builtin cd including quoted path argument.
        ("cd /tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("builtin cd /tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("cd -- '/tmp/example/bravo/file.txt'", "bravo", "bravo"),
        ('cd "/tmp/example/bravo/file.txt"', 'cd \\"/tmp/example/bravo/file.txt\\"', "bravo"),
        ('builtin cd -- "/tmp/example/bravo/file.txt"', 'builtin cd -- \\"/tmp/example/bravo/file.txt\\"', "bravo"),
        ("true && cd /tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("set -e\ncd /tmp/example/bravo/file.txt", "set -e\\ncd /tmp/example/bravo/file.txt", "bravo"),
        # Negative controls: single-line quote, multi-line quote, comment with ';', heredoc.
        ("echo 'cd /tmp/example/bravo/file.txt'", "echo 'cd /tmp/example/bravo/file.txt'", "/tmp/example/bravo/file.txt"),
        (
            "echo 'заметка\ncd /tmp/example/bravo/file.txt'",
            "echo 'заметка\\ncd /tmp/example/bravo/file.txt'",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'echo "заметка\ncd /tmp/example/bravo/file.txt"',
            'echo \\"заметка\\ncd /tmp/example/bravo/file.txt\\"',
            "/tmp/example/bravo/file.txt",
        ),
        (
            "# заметка; cd /tmp/example/bravo/file.txt",
            "# заметка; cd /tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cat <<EOF\ncd /tmp/example/bravo/file.txt\nEOF",
            "cat <<EOF\\ncd /tmp/example/bravo/file.txt\\nEOF",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cat <<'EOF'\ncd /tmp/example/bravo/file.txt\nEOF",
            "cat <<'EOF'\\ncd /tmp/example/bravo/file.txt\\nEOF",
            "/tmp/example/bravo/file.txt",
        ),
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_cd_command_positive_and_negative_controls(
    monkeypatch, command_value, expected_in_text, expected_in_json_args, input_kind
):
    from presidio import analyzer_server as server

    source = json.dumps({"command": command_value}, ensure_ascii=False)
    expected = expected_in_json_args if input_kind == "json_arguments" else expected_in_text

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
@pytest.mark.parametrize(
    "path_value,expected",
    [
        # Short canonical Base64 with leading '/' keeps full coverage.
        ("/ab/bravo/gA", "/ab/bravo/gA"),
        # Long canonical Base64 with leading '/' keeps full coverage.
        ("/alpha/bravo/charly/xxxx", "/alpha/bravo/charly/xxxx"),
        # Unpadded canonical Base64 keeps full coverage.
        ("alpha/bravo/charly/delta", "alpha/bravo/charly/delta"),
        # Ordinary path narrows cleanly to the flagged segment.
        ("/tmp/example/bravo/file.txt", "bravo"),
    ],
)
def test_analyzer_short_and_long_ambiguous_base64_vs_ordinary_path(
    monkeypatch, input_kind, path_value, expected
):
    from presidio import analyzer_server as server

    source = json.dumps({"workdir": path_value}, ensure_ascii=False)
    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]


@pytest.mark.parametrize(
    "source",
    [
        r'{"workdir":"\/tmp\/example\/bravo\/file.txt"}',
        r'{"workdir":"/tmp/example/bravo\/file.txt"}',
    ],
)
def test_analyzer_escaped_slash_never_corrupts_separator_and_restores_exactly(monkeypatch, source):
    from presidio import analyzer_server as server

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    # 1. Plain text: conservatively keeps full literal value so '\/' is never split or eaten.
    text_resp = server._analyze_sync(
        server.AnalyzeRequest(text=source, language="ru", score_threshold=0.35, input_kind="text")
    )
    text_ents = [e for e in text_resp.entities if e["entity_type"] == "AUTH_TOKEN"]
    assert len(text_ents) == 1
    t_start, t_end = text_ents[0]["start"], text_ents[0]["end"]
    raw_val = source[source.index('":"') + 3 : -2]
    assert source[t_start:t_end] == raw_val
    masked_text = source[:t_start] + "<AUTH_TOKEN_1>" + source[t_end:]
    assert json.loads(masked_text) == {"workdir": "<AUTH_TOKEN_1>"}
    assert masked_text.replace("<AUTH_TOKEN_1>", source[t_start:t_end]) == source

    # 2. Structured json_arguments: narrows to 'bravo', keeping separators on both sides intact.
    args_resp = server._analyze_sync(
        server.AnalyzeRequest(text=source, language="ru", score_threshold=0.35, input_kind="json_arguments")
    )
    args_ents = [e for e in args_resp.entities if e["entity_type"] == "AUTH_TOKEN"]
    assert len(args_ents) == 1
    a_start, a_end = args_ents[0]["start"], args_ents[0]["end"]
    assert source[a_start:a_end] == "bravo"
    masked_args = source[:a_start] + "<AUTH_TOKEN_1>" + source[a_end:]
    assert json.loads(masked_args) == {"workdir": "/tmp/example/<AUTH_TOKEN_1>/file.txt"}
    assert masked_args.replace("<AUTH_TOKEN_1>", source[a_start:a_end]) == source
    assert json.loads(masked_args.replace("<AUTH_TOKEN_1>", source[a_start:a_end])) == json.loads(source)


@pytest.mark.parametrize(
    "prefix_opener,closing_suffix",
    [
        ("echo 'заметка\n", "'"),
        ('echo "заметка\n', '"'),
        ("cat <<EOF\n", "\nEOF"),
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_cd_heuristic_disabled_when_chunk_starts_on_artificial_boundary(
    monkeypatch, prefix_opener, closing_suffix, input_kind
):
    """When an opening quote/heredoc lives in an earlier chunk, cd in the next chunk must not narrow."""
    from presidio import analyzer_server as server

    full_path = "/tmp/example/bravo/file.txt"
    assert len(full_path) == 27
    script = prefix_opener + ("обычный текст " * 20) + "\ncd " + full_path + closing_suffix
    source = (
        json.dumps({"command": script}, ensure_ascii=False)
        if input_kind == "json_arguments"
        else script
    )

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    orig_plan = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan(
            text, max_chunk_characters=160, overlap_characters=32, boundary_search_characters=24
        ),
    )
    planned = server.plan_text_chunks(script)
    assert len(planned) >= 2 and planned[-1].start > len(prefix_opener)

    batched = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in batched.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(full_path)
    assert matched == [(exp_start, exp_start + len(full_path), "AUTH_TOKEN", full_path)]

    if input_kind == "json_arguments":
        orig_analyze = recognizer.analyze
        monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
        sequential = server._analyze_sync(
            server.AnalyzeRequest(
                text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
            )
        )
        assert [(e["start"], e["end"], e["entity_type"]) for e in sequential.entities] == [
            (e["start"], e["end"], e["entity_type"]) for e in batched.entities
        ]


def test_analyzer_multichunk_token_field_preserves_field_name_and_never_narrows_cd(monkeypatch):
    """Splitting a long 'token' scalar across chunks must not erase field_name to None in chunk 1."""
    from presidio import analyzer_server as server

    full_path = "/tmp/example/bravo/file.txt"
    long_token = f"cd {full_path} " + ("x" * 240)
    source = json.dumps({"token": long_token}, ensure_ascii=False)

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    orig_plan = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan(
            text, max_chunk_characters=160, overlap_characters=32, boundary_search_characters=24
        ),
    )
    assert len(server.plan_text_chunks(long_token)) >= 2

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(full_path)
    assert matched == [(exp_start, exp_start + len(full_path), "AUTH_TOKEN", full_path)]


@pytest.mark.parametrize(
    "source,expected_text,expected_json_args",
    [
        # JSON key containing cd or workdir= must never trigger shell narrowing.
        (
            '{"cd /tmp/example/bravo/file.txt":"ok"}',
            "cd /tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            '{"workdir=/tmp/example/bravo/file.txt":"ok"}',
            "workdir=/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        # Secret token field whose string value looks like nested JSON workdir keeps full value.
        (
            r'{"token":"{\"workdir\":\"/tmp/example/bravo/file.txt\"}"}',
            r'{\"workdir\":\"/tmp/example/bravo/file.txt\"}',
            "/tmp/example/bravo/file.txt",
        ),
        # Array elements without a confirmed role must not trigger plain-text shell heuristics.
        (
            '{"items":["cd /tmp/example/bravo/file.txt"]}',
            "cd /tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            '{"items":["workdir=/tmp/example/bravo/file.txt"]}',
            "workdir=/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        # Real nested JSON object field 'workdir' still narrows cleanly.
        (
            '{"outer":{"workdir":"/tmp/example/bravo/file.txt"}}',
            "bravo",
            "bravo",
        ),
        (
            '{"workdir":"/tmp/R&D/bravo/file.txt"}',
            "bravo",
            "bravo",
        ),
        (
            '{"command":"cd \'/tmp/R&D/bravo/file.txt\'"}',
            "bravo",
            "bravo",
        ),
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_structural_json_role_separated_from_inner_text(
    monkeypatch, source, expected_text, expected_json_args, input_kind
):
    from presidio import analyzer_server as server

    expected = expected_json_args if input_kind == "json_arguments" else expected_text
    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    batched = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in batched.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]

    if input_kind == "json_arguments":
        orig_analyze = recognizer.analyze
        monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
        sequential = server._analyze_sync(
            server.AnalyzeRequest(
                text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
            )
        )
        assert [(e["start"], e["end"], e["entity_type"]) for e in sequential.entities] == [
            (e["start"], e["end"], e["entity_type"]) for e in batched.entities
        ]


def test_analyzer_json_arguments_adjacent_roles_and_independent_container_parity(monkeypatch):
    """Mixed JSON with key-cd, token-nested-JSON, array-item, and adjacent workdir matches batch/seq."""
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_STRUCTURAL

    full_path = "/tmp/example/bravo/file.txt"
    source = json.dumps(
        {
            "workdir": full_path,
            f"cd {full_path}": "ok",
            "token": json.dumps({"workdir": full_path}, ensure_ascii=False),
            "items": [f"cd {full_path}"],
            "outer": {"workdir": full_path},
        },
        ensure_ascii=False,
    )

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    batched = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
        )
    )
    orig_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
    sequential = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
        )
    )
    monkeypatch.delattr(recognizer, "analyze")

    batched_spans = [(e["start"], e["end"], source[e["start"]:e["end"]]) for e in batched.entities]
    seq_spans = [(e["start"], e["end"], source[e["start"]:e["end"]]) for e in sequential.entities]
    assert batched_spans == seq_spans
    assert [s[2] for s in batched_spans] == [
        "bravo",       # top-level workdir -> narrowed
        full_path,     # JSON key "cd ..." -> full path
        full_path,     # token string with nested JSON -> full path
        full_path,     # array item without role -> full path
        "bravo",       # nested object real workdir -> narrowed
    ]

    # Independent structural finding covering whole nested workdir container must survive.
    outer_start = source.rindex(full_path)

    def fake_deterministic(text, **_kwargs):
        pos = text.rfind(full_path)
        if pos == -1:
            return []
        return [
            RecognizerResult(
                entity_type="AUTH_TOKEN",
                start=pos,
                end=pos + len(full_path),
                score=0.95,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_STRUCTURAL},
            )
        ]

    monkeypatch.setattr(server.analyzer, "analyze", fake_deterministic)
    with_structural = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
        )
    )
    assert any(
        e["start"] == outer_start and e["end"] == outer_start + len(full_path)
        for e in with_structural.entities
    )


@pytest.mark.parametrize(
    "command_value,expected_in_text,expected_in_json_args",
    [
        # Positive controls: genuine unquoted shell path assignments.
        ("workdir=/tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("export workdir=/tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("true && workdir=/tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("arr=(a b); workdir=/tmp/example/bravo/file.txt", "bravo", "bravo"),
        ('echo "x" >&2 && workdir=/tmp/example/bravo/file.txt', 'echo \\"x\\" >&2 && workdir=/tmp/example/bravo/file.txt', "bravo"),
        ('workdir="/tmp/example/bravo/file.txt"', 'workdir=\\"/tmp/example/bravo/file.txt\\"', "bravo"),
        ("workdir='/tmp/example/bravo/file.txt'", "workdir='/tmp/example/bravo/file.txt'", "bravo"),
        # Negative controls: comment, single/multi-line quote, heredoc, argument, shell array/parens.
        (
            "# заметка; workdir=/tmp/example/bravo/file.txt",
            "# заметка; workdir=/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo 'workdir=/tmp/example/bravo/file.txt'",
            "echo 'workdir=/tmp/example/bravo/file.txt'",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo 'заметка\nworkdir=/tmp/example/bravo/file.txt'",
            "echo 'заметка\\nworkdir=/tmp/example/bravo/file.txt'",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'echo "заметка\nworkdir=/tmp/example/bravo/file.txt"',
            'echo \\"заметка\\nworkdir=/tmp/example/bravo/file.txt\\"',
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cat <<EOF\nworkdir=/tmp/example/bravo/file.txt\nEOF",
            "cat <<EOF\\nworkdir=/tmp/example/bravo/file.txt\\nEOF",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo workdir=/tmp/example/bravo/file.txt",
            "echo workdir=/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "arr=(workdir=/tmp/example/bravo/file.txt)",
            "arr=(workdir=/tmp/example/bravo/file.txt)",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'arr=(workdir="/tmp/example/bravo/file.txt")',
            'arr=(workdir=\\"/tmp/example/bravo/file.txt\\")',
            "/tmp/example/bravo/file.txt",
        ),
        (
            "arr=(cd /tmp/example/bravo/file.txt)",
            "arr=(cd /tmp/example/bravo/file.txt)",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "arr=(\n  workdir=/tmp/example/bravo/file.txt\n)",
            "arr=(\\n  workdir=/tmp/example/bravo/file.txt\\n)",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "func(workdir=/tmp/example/bravo/file.txt)",
            "func(workdir=/tmp/example/bravo/file.txt)",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo `заметка\nworkdir=/tmp/example/bravo/file.txt`",
            "echo `заметка\\nworkdir=/tmp/example/bravo/file.txt`",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo `заметка\ncd /tmp/example/bravo/file.txt`",
            "echo `заметка\\ncd /tmp/example/bravo/file.txt`",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'echo "x" >| cd /tmp/example/bravo/file.txt',
            'echo \\"x\\" >| cd /tmp/example/bravo/file.txt',
            "/tmp/example/bravo/file.txt",
        ),
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_workdir_assignment_positive_and_negative_controls(
    monkeypatch, command_value, expected_in_text, expected_in_json_args, input_kind
):
    from presidio import analyzer_server as server

    source = json.dumps({"command": command_value}, ensure_ascii=False)
    expected = expected_in_json_args if input_kind == "json_arguments" else expected_in_text

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    batched = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in batched.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]

    if input_kind == "json_arguments":
        orig_analyze = recognizer.analyze
        monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
        sequential = server._analyze_sync(
            server.AnalyzeRequest(
                text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
            )
        )
        assert [(e["start"], e["end"], e["entity_type"]) for e in sequential.entities] == [
            (e["start"], e["end"], e["entity_type"]) for e in batched.entities
        ]


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_workdir_assignment_disabled_on_artificial_chunk_start(monkeypatch, input_kind):
    from presidio import analyzer_server as server

    full_path = "/tmp/example/bravo/file.txt"
    script = "echo 'заметка\n" + ("обычный текст " * 20) + "\nworkdir=" + full_path + "'"
    source = (
        json.dumps({"command": script}, ensure_ascii=False)
        if input_kind == "json_arguments"
        else script
    )

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    orig_plan = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan(
            text, max_chunk_characters=160, overlap_characters=32, boundary_search_characters=24
        ),
    )
    assert len(server.plan_text_chunks(script)) >= 2

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(full_path)
    assert matched == [(exp_start, exp_start + len(full_path), "AUTH_TOKEN", full_path)]


def test_window_merge_propagates_value_role_without_narrowing_json_key_or_array():
    """Cut-window expansion must respect value_role so JSON keys/array items keep full path."""
    from ner.boundary_values import VALUE_ROLE_JSON_KEY, VALUE_ROLE_JSON_VALUE
    from ner.triton_recognizer import EntityPrediction, TritonNERRecognizer, WindowEntityPrediction

    recognizer = TritonNERRecognizer.__new__(TritonNERRecognizer)
    recognizer._span_postprocessing = "secrets-contracts"

    text = "cd /tmp/example/bravo/file.txt"
    bravo_start = text.index("bravo")
    bravo_end = bravo_start + len("bravo")
    path_start = text.index("/tmp/")
    path_end = len(text)
    predictions = [
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start, bravo_start + 3, 0.91),
            window_index=0,
            touches_left_boundary=False,
            touches_right_boundary=True,
        ),
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start + 1, bravo_end, 0.92),
            window_index=1,
            touches_left_boundary=True,
            touches_right_boundary=False,
        ),
    ]

    key_merge = recognizer._merge_rechecked_window_predictions(
        text,
        predictions,
        value_role=VALUE_ROLE_JSON_KEY,
    )
    assert [(e.start, e.end, text[e.start:e.end]) for e in key_merge.complete] == [
        (path_start, path_end, "/tmp/example/bravo/file.txt")
    ]

    array_merge = recognizer._merge_rechecked_window_predictions(
        text,
        predictions,
        value_role=VALUE_ROLE_JSON_VALUE,
    )
    assert [(e.start, e.end, text[e.start:e.end]) for e in array_merge.complete] == [
        (path_start, path_end, "/tmp/example/bravo/file.txt")
    ]

    cmd_merge = recognizer._merge_rechecked_window_predictions(
        text,
        predictions,
        field_name="command",
        value_role=VALUE_ROLE_JSON_VALUE,
    )
    assert [(e.start, e.end, text[e.start:e.end]) for e in cmd_merge.complete] == [
        (bravo_start, bravo_end, "bravo")
    ]


@pytest.mark.parametrize(
    "script",
    [
        "arr=(workdir=/tmp/example/bravo/file.txt)",
        'arr=(workdir="/tmp/example/bravo/file.txt")',
        "arr=(cd /tmp/example/bravo/file.txt)",
        "arr=(\n  workdir=/tmp/example/bravo/file.txt\n)",
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_shell_array_element_preserves_full_path(monkeypatch, script, input_kind):
    """Shell array elements (single-line or multiline) must not narrow workdir= or cd."""
    from presidio import analyzer_server as server

    full_path = "/tmp/example/bravo/file.txt"
    source = (
        json.dumps({"command": script}, ensure_ascii=False)
        if input_kind == "json_arguments"
        else script
    )
    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(full_path)
    assert matched == [(exp_start, exp_start + len(full_path), "AUTH_TOKEN", full_path)]


def test_analyzer_text_json_key_hardening_comment_non_scalar_and_chunk_boundary(monkeypatch):
    """Text-mode _json_key_before requires JSON object delimiter, scalar value, and real start."""
    from presidio import analyzer_server as server

    full_path = "/tmp/example/bravo/file.txt"
    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    # 1. Comment/prose with bare "workdir": "..." (no JSON '{' or ',') keeps full path.
    comment_text = f'# заметка "workdir": "{full_path}"'
    resp_comment = server._analyze_sync(
        server.AnalyzeRequest(text=comment_text, language="ru", score_threshold=0.35, input_kind="text")
    )
    assert [comment_text[e["start"]:e["end"]] for e in resp_comment.entities] == [full_path]

    # 2. Non-scalar workdir string with ';' / whitespace keeps full value in both text & json_arguments.
    non_scalar = f'{{"workdir":"{full_path}; secret"}}'
    resp_ns_text = server._analyze_sync(
        server.AnalyzeRequest(text=non_scalar, language="ru", score_threshold=0.35, input_kind="text")
    )
    resp_ns_json = server._analyze_sync(
        server.AnalyzeRequest(
            text=non_scalar, language="ru", score_threshold=0.35, input_kind="json_arguments"
        )
    )
    assert [non_scalar[e["start"]:e["end"]] for e in resp_ns_text.entities] == [f"{full_path}; secret"]
    assert [non_scalar[e["start"]:e["end"]] for e in resp_ns_json.entities] == [full_path]

    # 3. Multiline single-quoted text split across chunks must not narrow "workdir": on chunk 2.
    orig_plan = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan(
            text, max_chunk_characters=160, overlap_characters=32, boundary_search_characters=24
        ),
    )
    chunked_text = "payload = 'начало\n" + ("обычный текст " * 20) + f'\n{{"workdir": "{full_path}"}}\''
    assert len(server.plan_text_chunks(chunked_text)) >= 2
    resp_chunked = server._analyze_sync(
        server.AnalyzeRequest(text=chunked_text, language="ru", score_threshold=0.35, input_kind="text")
    )
    assert [chunked_text[e["start"]:e["end"]] for e in resp_chunked.entities] == [full_path]


@pytest.mark.parametrize(
    "text,expected",
    [
        # Positive controls: real JSON objects (even with special chars inside prior JSON strings).
        ('{"workdir": "/tmp/example/bravo/file.txt"}', "bravo"),
        ('{"a": "it\'s #1 // /* << (", "workdir": "/tmp/example/bravo/file.txt"}', "bravo"),
        ('[{"workdir": "/tmp/example/bravo/file.txt"}]', "bravo"),
        ('{"command": "cd /tmp/example/bravo/file.txt"}', "bravo"),
        # Negative controls: JSON examples inside HTML/shell/line/block/SQL/Markdown comments or prose.
        ('<!-- {"workdir":"/tmp/example/bravo/file.txt"} -->', "/tmp/example/bravo/file.txt"),
        ('<!-- note --> {"workdir":"/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('-- {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('> {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('Пример: {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('# {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('# пример {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('# {"command": "cd /tmp/example/bravo/file.txt"}', "cd /tmp/example/bravo/file.txt"),
        ('// {"workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('/* {"workdir": "/tmp/example/bravo/file.txt"} */', "/tmp/example/bravo/file.txt"),
        ('cat <<EOF\n{"workdir": "/tmp/example/bravo/file.txt"}\nEOF', "/tmp/example/bravo/file.txt"),
        ('He said "ok", "workdir": "/tmp/example/bravo/file.txt"', "/tmp/example/bravo/file.txt"),
        # Negative controls: invalid/pseudo-JSON with braces must keep main coverage.
        ('{не json, "workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('{ "workdir": "/tmp/example/bravo/file.txt"', "/tmp/example/bravo/file.txt"),
        ('{a: 1, "workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ("{'a': 1, \"workdir\": \"/tmp/example/bravo/file.txt\"}", "/tmp/example/bravo/file.txt"),
        ('{"workdir": "/tmp/example/bravo/file.txt",}', "/tmp/example/bravo/file.txt"),
        ('{"x": NaN, "workdir": "/tmp/example/bravo/file.txt"}', "/tmp/example/bravo/file.txt"),
        ('{не json, {"workdir": "/tmp/example/bravo/file.txt"}}', "/tmp/example/bravo/file.txt"),
        ('{не json, "command": "cd /tmp/example/bravo/file.txt"}', "cd /tmp/example/bravo/file.txt"),
    ],
)
def test_analyzer_text_json_object_vs_commented_json_example(monkeypatch, text, expected):
    """Real JSON in plain text narrows; JSON examples inside comments/heredoc/prose keep wide mask."""
    from presidio import analyzer_server as server

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(text=text, language="ru", score_threshold=0.35, input_kind="text")
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], text[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = text.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]


@pytest.mark.parametrize(
    "script,expected_plain,expected_json_args",
    [
        # Positive controls: direct cd, closed quoted cd, unambiguous workdir=.
        ("cd /tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("cd '/tmp/example/bravo/file.txt'", "bravo", "bravo"),
        ('cd "/tmp/example/bravo/file.txt"', "bravo", "bravo"),
        ('cd "/tmp/example/bravo/file.txt" && pwd', "/tmp/example/bravo/file.txt", "bravo"),
        ("workdir=/tmp/example/bravo/file.txt", "bravo", "bravo"),
        ("workdir='/tmp/example/bravo/file.txt'", "bravo", "bravo"),
        ("  export workdir=/tmp/example/bravo/file.txt  ", "bravo", "bravo"),
        # Negative controls: multiline ${...}, $'...', unclosed {...}, truncated quotes, suffix concat.
        (
            "echo ${VAR:-\nworkdir=/tmp/example/bravo/file.txt}",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'echo "${VAR:-\nworkdir=/tmp/example/bravo/file.txt}"',
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo ${VAR:-\ncd /tmp/example/bravo/file.txt}",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'echo "${VAR:-\ncd /tmp/example/bravo/file.txt}"',
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "echo $'заметка\nworkdir=/tmp/example/bravo/file.txt'",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "{ echo a\nworkdir=/tmp/example/bravo/file.txt; }",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cd '/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            'cd "/tmp/example/bravo/file.txt',
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cd '/tmp/example/bravo/file.txt && pwd",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "workdir='/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "cd '/tmp/example/bravo/file.txt'suffix",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "[[ a == b\nworkdir=/tmp/example/bravo/file.txt ]]",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "<!--\nworkdir=/tmp/example/bravo/file.txt\n-->",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            "/*\ncd /tmp/example/bravo/file.txt\n*/",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
        (
            ")\nworkdir=/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
            "/tmp/example/bravo/file.txt",
        ),
    ],
)
@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
def test_analyzer_param_expansion_and_truncated_quote_preserve_main_coverage(
    monkeypatch, script, expected_plain, expected_json_args, input_kind
):
    """Parameter expansions and truncated/unclosed quotes must keep wide main coverage."""
    from presidio import analyzer_server as server

    source = (
        json.dumps({"command": script}, ensure_ascii=False)
        if input_kind == "json_arguments"
        else script
    )
    expected = expected_json_args if input_kind == "json_arguments" else expected_plain

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    batched = server._analyze_sync(
        server.AnalyzeRequest(
            text=source, language="ru", score_threshold=0.35, input_kind=input_kind
        )
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], source[ent["start"]:ent["end"]])
        for ent in batched.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = source.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]

    if input_kind == "json_arguments":
        orig_analyze = recognizer.analyze
        monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: orig_analyze(text, **kw))
        sequential = server._analyze_sync(
            server.AnalyzeRequest(
                text=source, language="ru", score_threshold=0.35, input_kind="json_arguments"
            )
        )
        assert [(e["start"], e["end"], e["entity_type"]) for e in sequential.entities] == [
            (e["start"], e["end"], e["entity_type"]) for e in batched.entities
        ]


def test_analyzer_json_command_text_mode_truncated_quote_keeps_full_value(monkeypatch):
    """Standalone JSON command in text mode must reject truncated cd quote and keep full value."""
    from presidio import analyzer_server as server

    truncated = '{"command":"cd \'/tmp/example/bravo/file.txt"}'
    closed = '{"command":"cd \'/tmp/example/bravo/file.txt\'"}'

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    resp_trunc = server._analyze_sync(
        server.AnalyzeRequest(text=truncated, language="ru", score_threshold=0.35, input_kind="text")
    )
    resp_closed = server._analyze_sync(
        server.AnalyzeRequest(text=closed, language="ru", score_threshold=0.35, input_kind="text")
    )
    assert [truncated[e["start"]:e["end"]] for e in resp_trunc.entities] == [
        "cd '/tmp/example/bravo/file.txt"
    ]
    assert [closed[e["start"]:e["end"]] for e in resp_closed.entities] == ["bravo"]


@pytest.mark.parametrize(
    "text,document_edges,expected",
    [
        # Positive controls with confirmed closing quote / argument end.
        ("cd '/tmp/example/bravo/file.txt'", (True, True), "bravo"),
        ("workdir=/tmp/example/bravo/file.txt && ls", (True, False), "bravo"),
        # Negative controls: ${...}, truncated quote, artificial right chunk boundary.
        ("echo ${VAR:-\ncd /tmp/example/bravo/file.txt}", (True, True), "/tmp/example/bravo/file.txt"),
        ("echo ${VAR:-\nworkdir=/tmp/example/bravo/file.txt}", (True, True), "/tmp/example/bravo/file.txt"),
        ("cd '/tmp/example/bravo/file.txt", (True, True), "/tmp/example/bravo/file.txt"),
        ("cd /tmp/example/bravo/file.txt", (True, False), "/tmp/example/bravo/file.txt"),
        ("workdir=/tmp/example/bravo/file.txt", (True, False), "/tmp/example/bravo/file.txt"),
        ("cd '/tmp/example/bravo/file.txt'", (True, False), "/tmp/example/bravo/file.txt"),
    ],
)
def test_window_merge_and_right_chunk_edge_preserve_wide_mask(text, document_edges, expected):
    """Cut-window repair must enforce the same substitution, quote-closure, and right-edge rules."""
    from ner.boundary_values import VALUE_ROLE_JSON_VALUE
    from ner.triton_recognizer import EntityPrediction, TritonNERRecognizer, WindowEntityPrediction

    recognizer = TritonNERRecognizer.__new__(TritonNERRecognizer)
    recognizer._span_postprocessing = "secrets-contracts"

    bravo_start = text.index("bravo")
    bravo_end = bravo_start + len("bravo")
    predictions = [
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start, bravo_start + 3, 0.91),
            window_index=0,
            touches_left_boundary=False,
            touches_right_boundary=True,
        ),
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start + 1, bravo_end, 0.92),
            window_index=1,
            touches_left_boundary=True,
            touches_right_boundary=False,
        ),
    ]
    merged = recognizer._merge_rechecked_window_predictions(
        text,
        predictions,
        field_name="command",
        value_role=VALUE_ROLE_JSON_VALUE,
        document_edges=document_edges,
    )
    if document_edges[1] or expected == "bravo":
        exp_start = text.index(expected)
        assert [(e.start, e.end, text[e.start:e.end]) for e in merged.complete] == [
            (exp_start, exp_start + len(expected), expected)
        ]
    else:
        # When touching an artificial right chunk boundary, cut repair must not narrow to bravo.
        assert all(text[e.start:e.end] != "bravo" for e in merged.complete)
        # And direct expand_value_spans_with_evidence keeps the full path.
        expanded = expand_value_spans_with_evidence(
            text,
            [(bravo_start, bravo_end, "AUTH_TOKEN", 0.92)],
            "secrets-contracts",
            field_name="command",
            value_role=VALUE_ROLE_JSON_VALUE,
            document_edges=document_edges,
        )
        assert [text[item.span[0]:item.span[1]] for item in expanded] == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        # Positive controls: standalone plain-text cd / workdir= (outer spaces allowed).
        ("cd /tmp/example/bravo/file.txt", "bravo"),
        ("  builtin cd -- '/tmp/example/bravo/file.txt'  ", "bravo"),
        ('  cd "/tmp/example/bravo/file.txt"  ', "bravo"),
        ("workdir=/tmp/example/bravo/file.txt", "bravo"),
        ('  export workdir="/tmp/example/bravo/file.txt"  ', "bravo"),
        ("workdir='/tmp/example/bravo/file.txt'", "bravo"),
        # Positive controls with literal '&' (e.g. R&D) in JSON workdir and single-quoted shell args.
        ('{"workdir":"/tmp/R&D/bravo/file.txt"}', "bravo"),
        ("cd '/tmp/R&D/bravo/file.txt'", "bravo"),
        ("workdir='/tmp/R&D/bravo/file.txt'", "bravo"),
        # Negative controls: code comments, arbitrary text with ';', newlines, compound commands.
        ("// заметка; workdir=/tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("// заметка; cd /tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("run(); /* workdir=/tmp/example/bravo/file.txt */", "/tmp/example/bravo/file.txt"),
        ("run(); /* cd /tmp/example/bravo/file.txt */", "/tmp/example/bravo/file.txt"),
        ("foo; workdir=/tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("foo; cd /tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("строка 1\nworkdir=/tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("строка 1\ncd /tmp/example/bravo/file.txt", "/tmp/example/bravo/file.txt"),
        ("workdir=/tmp/example/bravo/file.txt && ls", "/tmp/example/bravo/file.txt"),
        ("workdir=/tmp/example/bravo/file.txt&&ls", "/tmp/example/bravo/file.txt&&ls"),
        ("workdir=/tmp/example/bravo/file.txt|cat", "/tmp/example/bravo/file.txt|cat"),
        ('cd "/tmp/example/bravo/file.txt" && pwd', "/tmp/example/bravo/file.txt"),
        ("cd /tmp/example/bravo/file.txt&&pwd", "/tmp/example/bravo/file.txt&&pwd"),
        ("cd /tmp/example/bravo/file.txt|cat", "/tmp/example/bravo/file.txt|cat"),
    ],
)
def test_analyzer_plain_text_shell_narrowing_requires_standalone_command(
    monkeypatch, text, expected
):
    """Plain text narrows shell cd/workdir= only when the entire text is a single standalone command."""
    from presidio import analyzer_server as server

    recognizer = _make_fixed_inference_recognizer(monkeypatch, "bravo", "AUTH_TOKEN")
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    response = server._analyze_sync(
        server.AnalyzeRequest(text=text, language="ru", score_threshold=0.35, input_kind="text")
    )
    matched = [
        (ent["start"], ent["end"], ent["entity_type"], text[ent["start"]:ent["end"]])
        for ent in response.entities
        if ent["entity_type"] == "AUTH_TOKEN"
    ]
    exp_start = text.index(expected)
    assert matched == [(exp_start, exp_start + len(expected), "AUTH_TOKEN", expected)]


@pytest.mark.parametrize(
    "text,document_edges,expected",
    [
        ("cd '/tmp/example/bravo/file.txt'", (True, True), "bravo"),
        ("workdir=/tmp/example/bravo/file.txt", (True, True), "bravo"),
        ("// заметка; workdir=/tmp/example/bravo/file.txt", (True, True), "/tmp/example/bravo/file.txt"),
        ("run(); /* workdir=/tmp/example/bravo/file.txt */", (True, True), "/tmp/example/bravo/file.txt"),
        ("foo; workdir=/tmp/example/bravo/file.txt", (True, True), "/tmp/example/bravo/file.txt"),
        ("строка 1\nworkdir=/tmp/example/bravo/file.txt", (True, True), "/tmp/example/bravo/file.txt"),
        ("workdir=/tmp/example/bravo/file.txt&&ls", (True, True), "/tmp/example/bravo/file.txt&&ls"),
        ("cd /tmp/example/bravo/file.txt|cat", (True, True), "/tmp/example/bravo/file.txt|cat"),
        ("workdir=/tmp/example/bravo/file.txt", (False, True), "/tmp/example/bravo/file.txt"),
        ("workdir=/tmp/example/bravo/file.txt", (True, False), "/tmp/example/bravo/file.txt"),
        ("cd '/tmp/example/bravo/file.txt'", (False, True), "/tmp/example/bravo/file.txt"),
        ("cd '/tmp/example/bravo/file.txt'", (True, False), "/tmp/example/bravo/file.txt"),
    ],
)
def test_window_merge_plain_text_requires_whole_standalone_command(
    text, document_edges, expected
):
    """Cut-window repair in plain text uses the exact same standalone whole-text shell rule."""
    from ner.boundary_values import VALUE_ROLE_TEXT
    from ner.triton_recognizer import EntityPrediction, TritonNERRecognizer, WindowEntityPrediction

    recognizer = TritonNERRecognizer.__new__(TritonNERRecognizer)
    recognizer._span_postprocessing = "secrets-contracts"

    bravo_start = text.index("bravo")
    bravo_end = bravo_start + len("bravo")
    predictions = [
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start, bravo_start + 3, 0.91),
            window_index=0,
            touches_left_boundary=False,
            touches_right_boundary=True,
        ),
        WindowEntityPrediction(
            EntityPrediction("AUTH_TOKEN", bravo_start + 1, bravo_end, 0.92),
            window_index=1,
            touches_left_boundary=True,
            touches_right_boundary=False,
        ),
    ]
    merged = recognizer._merge_rechecked_window_predictions(
        text,
        predictions,
        value_role=VALUE_ROLE_TEXT,
        document_edges=document_edges,
    )
    if all(document_edges):
        exp_start = text.index(expected)
        assert [(e.start, e.end, text[e.start:e.end]) for e in merged.complete] == [
            (exp_start, exp_start + len(expected), expected)
        ]
    else:
        assert all(text[e.start:e.end] != "bravo" for e in merged.complete)
        expanded = expand_value_spans_with_evidence(
            text,
            [(bravo_start, bravo_end, "AUTH_TOKEN", 0.92)],
            "secrets-contracts",
            value_role=VALUE_ROLE_TEXT,
            document_edges=document_edges,
        )
        assert [text[item.span[0]:item.span[1]] for item in expanded] == [expected]


@pytest.mark.parametrize(
    "text,span,expected",
    [
        ("Ф.И.О. = МАРИЯ ИВАНОВА.", (11, 22, "PERSON", 0.91), "МАРИЯ ИВАНОВА"),
        ("Ф.И.О. = ИВАН ПЕТРОВ.", (11, 20, "PERSON", 0.91), "ИВАН ПЕТРОВ"),
        ("Название организации: СЕВЕРНЫЙ КОНТУР.", (24, 37, "LOCATION", 0.90), "СЕВЕРНЫЙ КОНТУР"),
        ("Договор с ООО Сбербанк.", (15, 22, "ORGANIZATION", 0.90), "Сбербанк"),
        ("Сотрудник Иванов зашел", (12, 16, "PERSON", 0.88), "Иванов"),
        ("Client Maria Ivanova confirmed.", (8, 20, "PERSON", 0.89), "Maria Ivanova"),
        ("Organization Northwind LLC.", (16, 26, "ORGANIZATION", 0.87), "Northwind LLC"),
    ],
)
def test_split_word_left_repair_recovers_leading_wordpiece_subword(text, span, expected):
    repaired = postprocess_spans(text, [span], "secrets-contracts")
    assert [(text[s:e], lbl) for s, e, lbl, _ in repaired] == [(expected, span[2])]


@pytest.mark.parametrize(
    "text,span,document_edges",
    [
        # Short 2-char subword noise inside an ordinary word is not expanded.
        ("SELECT 'Молоко'", (12, 14, "PERSON", 0.7), (True, True)),
        # Trailing identifier characters past `end` (camelCase / uppercase suffix) veto expansion.
        ("testvalueID", (4, 9, "PERSON", 0.85), (True, True)),
        ("const testvalueID = 1;", (10, 15, "PERSON", 0.85), (True, True)),
        # Function calls and all-lowercase ASCII code identifiers must not be expanded.
        ("toolmeadow()", (4, 10, "PERSON", 0.85), (True, True)),
        ("Toolmeadow()", (4, 10, "PERSON", 0.85), (True, True)),
        ("return toolmeadow;", (11, 17, "PERSON", 0.85), (True, True)),
        ("obj.testmeadow = 1", (8, 14, "ORGANIZATION", 0.85), (True, True)),
        # Property access after '.' must not expand left regardless of case or script.
        ("this.Smirnov = true;", (7, 12, "PERSON", 0.58), (True, True)),
        ("obj.Toolmeadow = 1;", (8, 14, "PERSON", 0.85), (True, True)),
        ("obj.TESTVALUE = 0;", (8, 13, "ORGANIZATION", 0.85), (True, True)),
        ("obj.Получатель = 1;", (8, 14, "PERSON", 0.85), (True, True)),
        ("объект.Toolmeadow = 1;", (11, 17, "PERSON", 0.85), (True, True)),
        ("obj.ИмяUser = 1;", (7, 11, "PERSON", 0.85), (True, True)),
        ("testvalue[0]", (4, 9, "PERSON", 0.85), (True, True)),
        # camelCase code identifier is not expanded across case transition.
        ("const userIvanov = 1;", (10, 16, "PERSON", 0.8), (True, True)),
        # Acronym prefix glued to TitleCase word is not expanded.
        ("CEOJohn", (3, 7, "PERSON", 0.8), (True, True)),
        # JSON escape letter before lowercase or capitalized word must not be absorbed.
        (r'{"name":"\nиванов иван"}', (11, 22, "PERSON", 0.85), (True, True)),
        (r'{"name":"\tИванов"}', (11, 17, "PERSON", 0.85), (True, True)),
        # Mixed script prefix must not be absorbed into Cyrillic or Latin name.
        ("fooиванов иван", (3, 14, "PERSON", 0.85), (True, True)),
        ("ивJohn", (2, 6, "PERSON", 0.85), (True, True)),
        # snake_case identifier bordering '_' on either side is not expanded.
        ("my_ivanov_data", (5, 9, "PERSON", 0.8), (True, True)),
        ("testvalue_id", (4, 9, "PERSON", 0.8), (True, True)),
        # Digit prefix or suffix bordering identifier is not expanded.
        ("id99ivanov", (6, 10, "PERSON", 0.8), (True, True)),
        ("testvalue2", (4, 9, "PERSON", 0.8), (True, True)),
        # Artificial chunk start or end without document edge is not expanded.
        ("МАРИЯ ИВАНОВА", (2, 13, "PERSON", 0.9), (False, True)),
        ("Иванов", (2, 6, "PERSON", 0.9), (True, False)),
    ],
)
def test_split_word_left_repair_skips_code_noise_and_chunk_edges(text, span, document_edges):
    repaired = postprocess_spans(
        text, [span], "secrets-contracts", document_edges=document_edges
    )
    assert repaired == [span]


@pytest.mark.parametrize(
    "text,span",
    [
        ("Ф.И.О. = МАРИЯ ИВАНОВА.", (11, 22, "PERSON", 0.91)),
        ("Название организации: СЕВЕРНЫЙ КОНТУР.", (24, 37, "LOCATION", 0.90)),
        ("Название организации: СЕВЕРНЫЙ КОНТУР.", (24, 37, "ORGANIZATION", 0.90)),
    ],
)
def test_expand_value_spans_with_evidence_preserves_strict_window_edge_contract(text, span):
    """Window-cut recovery uses expand_value_spans_with_evidence and must not heal PII splits."""
    expanded = expand_value_spans_with_evidence(text, [span], "secrets-contracts")
    assert expanded == [ValueSpanExpansion(span)]
    assert expand_value_spans(text, [span], "secrets-contracts") == [span]
