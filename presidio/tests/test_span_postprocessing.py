"""Tests for NER span boundary repair."""

from __future__ import annotations

import pytest

from presidio.ner.span_postprocessing import (
    expand_value_spans, expand_value_spans_with_evidence, postprocess_spans,
)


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
            "cd /Users/dev/Documents/projects/development/__P4P_23625d837eade307c6c5fb11_1__-B || exit",
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
            None,
        ),
        (
            'cd "/Users/dev/Documents/projects/__P4P_23625d837eade307c6c5fb11_1__-B" && pwd',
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
        # Unpadded Base64 with slashes in plain text, neutral JSON, and even path field.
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


@pytest.mark.parametrize("input_kind", ["text", "json_arguments"])
@pytest.mark.parametrize(
    "source,fragment,label,expected",
    [
        # Positive: confirmed workdir narrows to segment (both text & json_arguments).
        (
            '{"workdir":"/Users/dev/.local/share/jobs/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "87180033dc8e40ce866830b6271c144a",
        ),
        # Positive: relative file tool path narrows to segment.
        (
            '{"file_path":"sources/automation/src/main/java/ru/__P4P_23625d837eade307c6c5fb11_2__/WebViewActions.kt"}',
            "23625d837eade",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_2__",
        ),
        # Positive: cd inside command argument narrows to segment.
        (
            '{"command":"cd /Users/dev/projects/__P4P_23625d837eade307c6c5fb11_1__-B || exit"}',
            "d837eade307c6c5fb11",
            "AUTH_TOKEN",
            "__P4P_23625d837eade307c6c5fb11_1__-B",
        ),
        # Negative: unpadded Base64 in neutral JSON keeps full value in both text & json_arguments.
        (
            '{"value":"alpha/bravo/charly/delta"}',
            "bravo",
            "AUTH_TOKEN",
            "alpha/bravo/charly/delta",
        ),
        # Negative: leading slash in neutral field keeps full value.
        (
            '{"data":"/alpha/bravo/charly/delta"}',
            "bravo",
            "AUTH_TOKEN",
            "/alpha/bravo/charly/delta",
        ),
        # Negative: explicit secret field keeps full value.
        (
            '{"token":"/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"}',
            "40ce866830b6271c144a",
            "SECRET_KEY",
            "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a",
        ),
        # Negative: finding crossing two segments in workdir keeps full value.
        (
            '{"workdir":"/Users/dev/seg1/seg2/file.txt"}',
            "seg1/seg2",
            "SECRET_KEY",
            "/Users/dev/seg1/seg2/file.txt",
        ),
    ],
)
def test_analyzer_end_to_end_exact_coordinates_for_text_and_json_arguments(
    monkeypatch, input_kind, source, fragment, label, expected
):
    pytest.importorskip("presidio_analyzer")
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_NER

    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    def fake_ner(text, **kwargs):
        if fragment not in text:
            return []
        start = text.index(fragment)
        ctx = kwargs.get("boundary_context")
        field_name = (
            ctx.field_name
            if ctx is not None and ctx.offset == 0 and len(text) == len(ctx.values.text)
            else None
        )
        repaired = postprocess_spans(
            text, [(start, start + len(fragment), label, 0.95)], "secrets-contracts",
            field_name=field_name,
        )
        return [
            RecognizerResult(
                entity_type=ent_label,
                start=ent_start,
                end=ent_end,
                score=ent_score,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER},
            )
            for ent_start, ent_end, ent_label, ent_score in repaired
        ]

    monkeypatch.setattr(server.ner_recognizer, "analyze", fake_ner)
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
    pytest.importorskip("presidio_analyzer")
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_NER

    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    source = r'{"\u0077orkdir":"\/Users\/dev\/cases\/61967\/87180033dc8e40ce866830b6271c144a"}'
    fragment = "40ce866830b6271c144a"
    expected = "87180033dc8e40ce866830b6271c144a"

    def fake_ner(text, **kwargs):
        if fragment not in text:
            return []
        start = text.index(fragment)
        ctx = kwargs.get("boundary_context")
        field_name = ctx.field_name if ctx is not None else None
        repaired = postprocess_spans(
            text, [(start, start + len(fragment), "SECRET_KEY", 0.95)], "secrets-contracts",
            field_name=field_name,
        )
        return [
            RecognizerResult(
                entity_type=ent_label,
                start=ent_start,
                end=ent_end,
                score=ent_score,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER},
            )
            for ent_start, ent_end, ent_label, ent_score in repaired
        ]

    monkeypatch.setattr(server.ner_recognizer, "analyze", fake_ner)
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
    pytest.importorskip("presidio_analyzer")
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_NER, SOURCE_STRUCTURAL

    full_path = "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"
    source = f'{{"workdir":"{full_path}"}}'
    fragment = "40ce866830b6271c144a"

    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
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

    def fake_ner(text, **kwargs):
        if fragment not in text:
            return []
        start = text.index(fragment)
        ctx = kwargs.get("boundary_context")
        field_name = (
            ctx.field_name
            if ctx is not None and ctx.offset == 0 and len(text) == len(ctx.values.text)
            else None
        )
        repaired = postprocess_spans(
            text, [(start, start + len(fragment), "SECRET_KEY", 0.9)], "secrets-contracts",
            field_name=field_name,
        )
        return [
            RecognizerResult(
                entity_type=ent_label,
                start=ent_start,
                end=ent_end,
                score=ent_score,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER},
            )
            for ent_start, ent_end, ent_label, ent_score in repaired
        ]

    monkeypatch.setattr(server.analyzer, "analyze", fake_deterministic)
    monkeypatch.setattr(server.ner_recognizer, "analyze", fake_ner)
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
