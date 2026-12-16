"""JSON argument analysis must return source coordinates, not rewritten JSON."""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("presidio_analyzer")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from presidio_analyzer import RecognizerResult

from presidio import analyzer_server as server
from recognizers.json_strings import JsonArgumentView, JsonStringRecognizer
from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_NER


def test_lexical_projection_keeps_duplicates_nested_scalars_and_atomic_escapes():
    raw = r' {"\u006b": [1.2300e-02, "a\ud83d\ude00\n\"\\b", {"k":"\\u0418"}], "k":null}'
    view = JsonArgumentView.parse(raw, lambda: None)
    assert view.text == ' {"k": [1.2300e-02, "a😀\\n\\\"\\\\b", {"k":"\\\\u0418"}], "k":null}'
    assert json.loads(view.text) == json.loads(raw)
    value = next(s for s in view.scalars if s.decoded == 'a😀\n"\\b')
    assert [raw[left:right] for left, right in zip(value.source_offsets, value.source_offsets[1:])] == [
        'a', r'\ud83d\ude00', r'\n', r'\"', r'\\', 'b',
    ]
    newline = view.text.index(r'\n')
    assert [raw[a:b] for a, b in view.project(newline + 1, newline + 2)] == [r'\n']
    number = view.text.index('1.2300')
    assert [raw[a:b] for a, b in view.project(number + 1, number + 2)] == ['1.2300e-02']


@pytest.mark.parametrize("source", ['"top-level scalar"', '{"x":NaN}', '["bad\\q"]',
                                   '["\\ud800"]', '{"x":1} trailing', '{"x":1,}'])
def test_non_container_invalid_and_unpaired_json_stay_on_legacy_path(source):
    assert JsonArgumentView.parse(source, lambda: None) is None


def test_crossing_finding_preserves_touched_values_without_masking_json_syntax():
    raw = r'["left\ud83d\ude00","\u0418van"]'
    view = JsonArgumentView.parse(raw, lambda: None)
    spans = view.project(view.text.index("😀"), view.text.index("И") + 1)
    assert [raw[a:b] for a, b in spans] == [r'\ud83d\ude00', r'\u0418']


def test_large_escape_projection_checks_cancellation_during_mapping():
    class Cancelled(Exception):
        pass

    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 5:
            raise Cancelled

    with pytest.raises(Cancelled):
        JsonArgumentView.parse('["' + r'\u0418' * 2000 + '"]', check)


@pytest.mark.parametrize("words", [8000, 32000])
def test_large_argument_reaches_ner_as_same_logical_value_and_returns_source_offsets(monkeypatch, words):
    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])
    analyzed = []
    name = "Иван Петров"

    def inference(text, **_):
        analyzed.append(text)
        if name not in text:
            return []
        start = text.index(name)
        return [RecognizerResult("PERSON", start, start + len(name), 0.99,
                                 recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER})]

    monkeypatch.setattr(server.ner_recognizer, "analyze", inference)
    # Leave enough overlap to exercise chunking in the 32k-word case.
    document = {"report": "запись " * words + name, "other": ["not joined", "other value"]}
    visits = []
    for ascii_only in (False, True):
        source = json.dumps(document, ensure_ascii=ascii_only)
        result = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
        assert result.text == source
        assert len(result.entities) == 1
        entity = result.entities[0]
        assert entity["entity_type"] == "PERSON"
        assert json.loads('"' + source[entity['start']:entity['end']] + '"') == name
        assert "not joined" in analyzed and "other value" in analyzed
        visits.append(analyzed[:])
        analyzed.clear()
    assert visits[0] == visits[1]


@pytest.mark.parametrize("ascii_only", [True, False])
def test_account_login_uses_full_source_escapes_despite_partial_ner(monkeypatch, ascii_only):
    login = "марина.орлова"
    source = json.dumps(
        {"note": f"Учётная запись:\u202f{login}!\nУчётная запись:\n`{login}`.", "count": 42},
        ensure_ascii=ascii_only,
    )

    def partial_person(text, **kwargs):
        if login not in text:
            return []
        start = text.index(login)
        return [RecognizerResult(
            "PERSON", start, start + 5, 0.99,
            recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER},
        )]

    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(server.ner_recognizer, "analyze", partial_person)
    result = server._analyze_sync(server.AnalyzeRequest(
        text=source, input_kind="json_arguments", entities=["PERSON", "LOGIN"],
    ))
    encoded = json.dumps(login, ensure_ascii=ascii_only)[1:-1]
    assert result.text == source
    assert sorted((r["entity_type"], r["start"], r["end"]) for r in result.entities) == [
        ("LOGIN", start, start + len(encoded)) for start in (source.index(encoded), source.rindex(encoded))
    ]


def test_long_json_credential_members_keep_context_beyond_legacy_cap():
    source = json.dumps({"filler": " " * 66_000, "password": "!?$", "comment": "!?$"})
    view = JsonArgumentView.parse(source, lambda: None)
    findings = JsonStringRecognizer().analyze_arguments(view, ["PASSWORD"], lambda: None)
    assert [(r.entity_type, source[r.start:r.end]) for r in findings] == [("PASSWORD", "!?$")]
    assert findings[0].start == source.index("!?$")


def test_confirmed_value_may_resolve_to_whole_value_without_allowing_whole_document():
    text = "an ambiguous single line"
    assert server.BoundaryValues(text).resolve(3, 10) is None
    assert server.BoundaryValues(text, confirmed_value=True).resolve(3, 10) == (0, len(text))


def _make_fake_triton_recognizer(batch_size: int = 4):
    import re
    import threading
    from ner.triton_recognizer import (
        NER_STATE_READY,
        TokenPrediction,
        TritonNERRecognizer,
    )

    recognizer = TritonNERRecognizer.__new__(TritonNERRecognizer)
    recognizer._state_lock = threading.Lock()
    recognizer._generation = 0
    recognizer._state = NER_STATE_READY
    recognizer._warmed_up = True
    recognizer._inference_batch_size = batch_size
    recognizer._profile = server.ACTIVE_PROFILE
    recognizer._span_postprocessing = server.ACTIVE_PROFILE.span_postprocessing
    recognizer._boundary_recheck = "off"
    recognizer._o_logit_bias = 0.0
    recognizer._failure_phase = None
    recognizer._failure_class = None
    recognizer._model = object()
    recognizer._manifest = object()

    vocab: dict[str, int] = {}
    id_to_word: dict[int, str] = {}

    class FakeTokenizer:
        def __call__(self, text, **_kwargs):
            ids = []
            offsets = []
            for match in re.finditer(r"\S+", text):
                word = match.group(0)
                if word not in vocab:
                    tok_id = len(vocab) + 10
                    vocab[word] = tok_id
                    id_to_word[tok_id] = word
                ids.append(vocab[word])
                offsets.append((match.start(), match.end()))
            return {"input_ids": ids, "offset_mapping": offsets}

    recognizer._tokenizer = FakeTokenizer()
    recognizer.is_ready = lambda: recognizer._state == NER_STATE_READY
    recognizer.require_ready = lambda: None
    recognizer.load_model = lambda: None

    calls: list[int] = []
    person_words = {"Иван", "Петров", "Анна", "Сидорова", "Alice"}

    def fake_infer_window_batch(id_batches, offset_batches):
        calls.append(len(id_batches))
        out = []
        for ids, offsets in zip(id_batches, offset_batches):
            preds = []
            prev_person = False
            for tok_id, (start, end) in zip(ids, offsets):
                word = id_to_word[tok_id].strip(",.;:")
                if word in person_words:
                    label = "I-PERSON" if prev_person else "B-PERSON"
                    preds.append(TokenPrediction(label=label, start=start, end=end, score=0.96))
                    prev_person = True
                else:
                    preds.append(TokenPrediction(label="O", start=start, end=end, score=0.99))
                    prev_person = False
            out.append(preds)
        return out

    recognizer._infer_window_batch = fake_infer_window_batch
    return recognizer, calls


def test_json_arguments_batches_and_deduplicates_scalar_ner_windows(monkeypatch):
    recognizer, calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    records = [
        {
            "user_id": i,
            "status": "active",
            "role": "engineer",
            "owner": f"Иван Петров #{i}" if i % 5 == 0 else f"record_{i}",
        }
        for i in range(40)
    ]
    source = json.dumps({"items": records}, ensure_ascii=False)

    batched = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    batched_calls = calls[:]
    assert len(batched_calls) > 0
    assert max(batched_calls) == 4
    # 40 records x 8 scalars (~320 scalars), but repeating keys/values deduplicate and batch at 4.
    assert len(batched_calls) < 35
    assert sum(batched_calls) < 130

    # Compare 1-to-1 against unbatched per-scalar analyze() execution.
    calls.clear()
    original_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: original_analyze(text, **kw))
    sequential = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    sequential_calls = calls[:]
    assert len(sequential_calls) > 250
    assert all(size == 1 for size in sequential_calls)

    assert batched.entities == sequential.entities
    assert len(batched.entities) == 8


def test_json_arguments_batch_parity_with_escapes_keys_and_multiwindow_scalars(monkeypatch):
    recognizer, calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    payload = {
        "Alice": "текст " * 450 + "Анна Сидорова " + "конец " * 50,
        "escaped": "Иван Петров",
        "number": 123456,
        "nested": [{"author": "Иван Петров"}, {"author": "Alice"}],
    }
    for ascii_only in (False, True):
        source = json.dumps(payload, ensure_ascii=ascii_only)
        calls.clear()
        batched = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
        assert max(calls) > 1

        original_analyze = recognizer.analyze
        monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: original_analyze(text, **kw))
        sequential = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
        monkeypatch.delattr(recognizer, "analyze")

        assert batched.entities == sequential.entities
        assert len(batched.entities) == 5


def test_analyze_batch_respects_cancellation_and_errors():
    import threading
    from ner.triton_recognizer import NERBatchItem, NERInferenceCancelled, NERUnavailableError

    recognizer, calls = _make_fake_triton_recognizer(batch_size=4)
    assert recognizer.analyze_batch([]) == []

    telemetries = []
    skipped = recognizer.analyze_batch(
        [NERBatchItem("Иван Петров")],
        entities=["PHONE_NUMBER"],
        telemetry_callback=telemetries.append,
    )
    assert skipped == [[]]
    assert telemetries[0].outcome == "skipped"

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(NERInferenceCancelled):
        recognizer.analyze_batch([NERBatchItem("Иван Петров")], cancellation_event=cancel)

    def fail_infer(_ids, _offsets):
        raise NERUnavailableError(phase="inference", failure_class="triton_unavailable")

    recognizer._infer_window_batch = fail_infer
    telemetries.clear()
    with pytest.raises(NERUnavailableError):
        recognizer.analyze_batch(
            [NERBatchItem("Иван Петров"), NERBatchItem("Анна Сидорова")],
            telemetry_callback=telemetries.append,
        )
    assert telemetries[0].outcome == "unavailable"
    assert telemetries[0].failure_class == "triton_unavailable"


def test_chunked_batch_bounds_working_set_preserves_offsets_and_handles_oversized_scalar(monkeypatch):
    recognizer, calls = _make_fake_triton_recognizer(batch_size=4)
    recognizer._batch_max_logical_windows = 6
    recognizer._batch_max_tokens = 40
    recognizer._batch_window_cache_max_entries = 16
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])
    monkeypatch.setattr(server, "ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS", 8)

    # Track live prepared windows between prepare and finalize to confirm bounded working set.
    live_windows = 0
    max_live_windows = 0
    orig_prepare = recognizer._prepare_window_input
    orig_finalize = recognizer._finalize_item_predictions

    def tracked_prepare(text):
        nonlocal live_windows, max_live_windows
        ids, offsets, windows = orig_prepare(text)
        live_windows += len(windows)
        max_live_windows = max(max_live_windows, live_windows)
        return ids, offsets, windows

    def tracked_finalize(*args, **kwargs):
        nonlocal live_windows
        window_input = kwargs.get("window_input")
        if window_input is not None:
            live_windows = max(0, live_windows - len(window_input[2]))
        return orig_finalize(*args, **kwargs)

    monkeypatch.setattr(recognizer, "_prepare_window_input", tracked_prepare)
    monkeypatch.setattr(recognizer, "_finalize_item_predictions", tracked_finalize)

    # Mix: many repeats, many unique scalars, findings across chunk boundaries,
    # identical window with different leading padding (must never reuse offsets),
    # an oversized single multi-window scalar (> 40 tokens), and a finding in the very last scalar.
    items = []
    for i in range(18):
        items.append({"tag": "repeat_val", "uniq": f"u_{i}", "who": "Иван Петров" if i in (0, 7, 8, 17) else f"ok_{i}"})
    oversized = "слово " * 45 + "Анна Сидорова " + "хвост " * 10
    payload = {
        "rows": items,
        "offset_check_a": "Alice",
        "offset_check_b": "   Alice",
        "oversized": oversized,
        "last_scalar": "Финальный Иван Петров",
    }
    source = json.dumps(payload, ensure_ascii=False)

    batched = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    # Peak live windows stays strictly bounded by chunk cap (or single oversized item).
    assert max_live_windows <= 6 + 2

    # Compare 1-to-1 with sequential analyze().
    original_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: original_analyze(text, **kw))
    sequential = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    monkeypatch.delattr(recognizer, "analyze")

    assert batched.entities == sequential.entities
    # Verify last scalar and both offset-distinct Alice occurrences are covered accurately.
    extracted = [source[e["start"]:e["end"]] for e in batched.entities]
    assert extracted.count("Иван Петров") == 5
    assert extracted.count("Alice") == 2
    assert "Анна Сидорова" in extracted


def test_cancellation_before_first_batch_during_infer_and_during_projection_leaves_service_healthy(monkeypatch):
    import threading
    from ner.triton_recognizer import NERInferenceCancelled

    recognizer, calls = _make_fake_triton_recognizer(batch_size=2)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    source = json.dumps([{"who": f"Иван Петров #{i}"} for i in range(60)], ensure_ascii=False)

    merge_calls = 0
    orig_merge = server.merge_results

    def spy_merge(*args, **kwargs):
        nonlocal merge_calls
        merge_calls += 1
        return orig_merge(*args, **kwargs)

    monkeypatch.setattr(server, "merge_results", spy_merge)

    def run_cancelled(cancel_event):
        token = server._ANALYZER_CANCELLATION_CONTEXT.set(cancel_event)
        try:
            return server._analyze_sync(
                server.AnalyzeRequest(text=source, input_kind="json_arguments")
            )
        finally:
            server._ANALYZER_CANCELLATION_CONTEXT.reset(token)

    cancel_errors = (server.AnalyzerWorkCancelled, NERInferenceCancelled)

    # 1) Cancel before first batch -> 0 infer calls, 0 merge calls.
    cancel = threading.Event()
    cancel.set()
    calls.clear()
    merge_calls = 0
    with pytest.raises(cancel_errors):
        run_cancelled(cancel)
    assert calls == []
    assert merge_calls == 0

    # 2) Cancel during first Triton batch -> exactly 1 infer call, no second batch, 0 merge calls.
    cancel = threading.Event()
    calls.clear()
    merge_calls = 0
    orig_infer = recognizer._infer_window_batch

    def cancel_on_first_infer(id_batches, offset_batches):
        out = orig_infer(id_batches, offset_batches)
        cancel.set()
        return out

    monkeypatch.setattr(recognizer, "_infer_window_batch", cancel_on_first_infer)
    with pytest.raises(cancel_errors):
        run_cancelled(cancel)
    assert len(calls) == 1
    assert merge_calls == 0
    monkeypatch.setattr(recognizer, "_infer_window_batch", orig_infer)

    # 3) Cancel at start of coordinate projection after receiving 60 findings -> stops after 1 shift, 0 merge calls.
    cancel = threading.Event()
    merge_calls = 0
    shift_calls = 0
    orig_shift = server._shift_recognizer_result

    def cancel_on_first_shift(result, offset):
        nonlocal shift_calls
        shift_calls += 1
        cancel.set()
        return orig_shift(result, offset)

    monkeypatch.setattr(server, "_shift_recognizer_result", cancel_on_first_shift)
    with pytest.raises(cancel_errors):
        run_cancelled(cancel)
    assert shift_calls == 1
    assert merge_calls == 0
    monkeypatch.setattr(server, "_shift_recognizer_result", orig_shift)

    # 4) Next clean request succeeds normally (service stays healthy).
    assert recognizer.is_ready() is True
    ok = server._analyze_sync(
        server.AnalyzeRequest(text=json.dumps({"owner": "Иван Петров"}, ensure_ascii=False), input_kind="json_arguments")
    )
    assert len(ok.entities) == 1
    assert ok.entities[0]["text"] == "Иван Петров"


@pytest.mark.parametrize("mode", ["short", "extra", "mismatch_second_chunk"])
def test_analyze_batch_length_mismatch_raises_request_error_without_marking_triton_unready(monkeypatch, mode):
    from ner.triton_recognizer import NERProcessingError

    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])
    monkeypatch.setattr(server, "ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS", 3)

    orig_analyze_batch = recognizer.analyze_batch
    chunk_num = 0

    def broken_analyze_batch(items, **kwargs):
        nonlocal chunk_num
        chunk_num += 1
        real = orig_analyze_batch(items, **kwargs)
        if mode == "short":
            return real[:-1]
        if mode == "extra":
            return real + [[]]
        # Valid first chunk, mismatched second chunk.
        if chunk_num == 2:
            return real[:-1]
        return real

    monkeypatch.setattr(recognizer, "analyze_batch", broken_analyze_batch)
    source = json.dumps({"a": "Иван Петров", "b": "Анна Сидорова", "c": "Alice", "d": "Иван Петров"}, ensure_ascii=False)

    with pytest.raises(NERProcessingError) as caught:
        server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert caught.value.failure_class == "span_postprocessing_failed"
    assert recognizer.is_ready() is True


def test_analyze_batch_accepts_empty_findings_at_aligned_positions(monkeypatch):
    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    source = json.dumps({"a": "обычный текст", "b": "Иван Петров", "c": "ещё текст"}, ensure_ascii=False)
    response = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert [(e["entity_type"], e["text"]) for e in response.entities] == [("PERSON", "Иван Петров")]


@pytest.mark.parametrize("trigger", ["cancel", "deadline"])
def test_multiwindow_scalar_stops_decoding_immediately_on_cancel_or_deadline(monkeypatch, trigger):
    import threading
    from types import SimpleNamespace
    from ner import triton_recognizer as tr_mod
    from ner import work_budget
    from ner.triton_recognizer import NERInferenceCancelled, NERProcessingError

    recognizer, calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])
    # Keep "tail" in a second chunk so any post-signal Triton work would show up in `calls`.
    monkeypatch.setattr(server, "ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS", 1)

    # ~12 windows inside a single JSON scalar (each window is ~384 tokens with overlap).
    long_scalar = " ".join(f"w{i}" for i in range(3800)) + " Иван Петров"
    source = json.dumps({"payload": long_scalar, "tail": "Анна Сидорова"}, ensure_ascii=False)

    cancel = threading.Event()
    now = [0.0]
    if trigger == "deadline":
        monkeypatch.setattr(work_budget, "time", SimpleNamespace(monotonic=lambda: now[0]))

    decode_calls = 0
    calls_at_signal = None
    orig_decode = tr_mod.decode_bio_predictions

    def spy_decode(token_predictions):
        nonlocal decode_calls, calls_at_signal
        decode_calls += 1
        out = orig_decode(token_predictions)
        if decode_calls == 1:
            calls_at_signal = len(calls)
            if trigger == "cancel":
                cancel.set()
            else:
                now[0] = 10.0
        return out

    window_merge_calls = 0
    orig_window_merge = tr_mod.merge_window_predictions

    def spy_window_merge(*args, **kwargs):
        nonlocal window_merge_calls
        window_merge_calls += 1
        return orig_window_merge(*args, **kwargs)

    merge_calls = 0
    orig_merge = server.merge_results

    def spy_merge(*args, **kwargs):
        nonlocal merge_calls
        merge_calls += 1
        return orig_merge(*args, **kwargs)

    monkeypatch.setattr(tr_mod, "decode_bio_predictions", spy_decode)
    monkeypatch.setattr(tr_mod, "merge_window_predictions", spy_window_merge)
    monkeypatch.setattr(server, "merge_results", spy_merge)

    token = server._ANALYZER_CANCELLATION_CONTEXT.set(cancel if trigger == "cancel" else None)
    try:
        if trigger == "cancel":
            with pytest.raises((server.AnalyzerWorkCancelled, NERInferenceCancelled)):
                server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
        else:
            with work_budget.work_scope(seconds=1.0), pytest.raises(NERProcessingError) as caught:
                server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
            assert caught.value.failure_class == "analysis_deadline_exceeded"
    finally:
        server._ANALYZER_CANCELLATION_CONTEXT.reset(token)

    # Must stop right after decoding window #1: no further Triton calls, no window merge, no final merge.
    assert decode_calls == 1
    assert calls_at_signal is not None
    assert len(calls) == calls_at_signal
    assert window_merge_calls == 0
    assert merge_calls == 0

    # Restore spies and verify next normal request succeeds on the same recognizer instance.
    monkeypatch.setattr(tr_mod, "decode_bio_predictions", orig_decode)
    monkeypatch.setattr(tr_mod, "merge_window_predictions", orig_window_merge)
    monkeypatch.setattr(server, "merge_results", orig_merge)
    now[0] = 0.0
    assert recognizer.is_ready() is True
    ok = server._analyze_sync(
        server.AnalyzeRequest(
            text=json.dumps({"owner": "Иван Петров"}, ensure_ascii=False),
            input_kind="json_arguments",
        )
    )
    assert [(e["entity_type"], e["text"]) for e in ok.entities] == [("PERSON", "Иван Петров")]


@pytest.mark.parametrize(
    "bad_entry,fail_on_chunk",
    [
        ("", 1),
        ("abc", 1),
        (None, 1),
        ({}, 1),
        ([None], 1),
        ([{"entity_type": "PERSON", "start": 0, "end": 5}], 1),
        ([RecognizerResult("PERSON", True, 5, 0.9)], 1),
        ([RecognizerResult("PERSON", 0, 5, float("nan"))], 1),
        ([RecognizerResult("PERSON", 0, 5, float("inf"))], 1),
        ([RecognizerResult("PERSON", 0, 5, float("-inf"))], 1),
        ([RecognizerResult("PERSON", 0, 5, None)], 1),
        ([RecognizerResult("PERSON", 0, 5, "0.9")], 1),
        ([RecognizerResult("PERSON", 0, 5, True)], 1),
        ([RecognizerResult("PERSON", 0, 5, -0.1)], 1),
        ([RecognizerResult("PERSON", 0, 5, 1.5)], 1),
        ("", 2),
        (None, 2),
        ([RecognizerResult("PERSON", 0, 5, float("nan"))], 2),
    ],
)
def test_analyze_batch_invalid_position_shape_returns_503_via_api_and_keeps_service_ready(
    monkeypatch, bad_entry, fail_on_chunk
):
    from fastapi.testclient import TestClient
    from ner.triton_recognizer import NERProcessingError

    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])
    monkeypatch.setattr(server, "ANALYZER_JSON_SCALAR_CHUNK_MAX_ITEMS", 3)

    orig_analyze_batch = recognizer.analyze_batch
    chunk_num = 0
    inject_fault = True

    def faulty_analyze_batch(items, **kwargs):
        nonlocal chunk_num
        real = orig_analyze_batch(items, **kwargs)
        if not inject_fault:
            return real
        chunk_num += 1
        if chunk_num == fail_on_chunk:
            broken = list(real)
            broken[-1] = bad_entry
            return broken
        return real

    monkeypatch.setattr(recognizer, "analyze_batch", faulty_analyze_batch)
    source = json.dumps(
        {"a": "Иван Петров", "b": "обычный текст", "c": "Анна Сидорова", "d": "Alice"},
        ensure_ascii=False,
    )

    with pytest.raises(NERProcessingError) as caught:
        server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert caught.value.phase == "postprocessing"
    assert caught.value.failure_class == "span_postprocessing_failed"

    chunk_num = 0
    client = TestClient(server.app)
    resp = client.post("/api/v1/analyze", json={"text": source, "input_kind": "json_arguments"})
    assert resp.status_code == 503
    assert recognizer.is_ready() is True

    # Next valid request succeeds and preserves [] between two non-empty positions with exact spans.
    inject_fault = False
    control_source = json.dumps(
        {"first": "Иван Петров", "middle": "обычный текст", "last": "Анна Сидорова"},
        ensure_ascii=False,
    )
    ok_resp = client.post("/api/v1/analyze", json={"text": control_source, "input_kind": "json_arguments"})
    assert ok_resp.status_code == 200
    entities = ok_resp.json()["entities"]
    assert [
        (e["entity_type"], e["start"], e["end"], control_source[e["start"]:e["end"]])
        for e in entities
    ] == [
        ("PERSON", control_source.index("Иван Петров"), control_source.index("Иван Петров") + len("Иван Петров"), "Иван Петров"),
        ("PERSON", control_source.index("Анна Сидорова"), control_source.index("Анна Сидорова") + len("Анна Сидорова"), "Анна Сидорова"),
    ]


@pytest.mark.parametrize(
    "bad_result",
    [
        RecognizerResult("PERSON", -1, 5, 0.9),
        RecognizerResult("PERSON", 5, 5, 0.9),
        RecognizerResult("PERSON", 6, 4, 0.9),
        RecognizerResult("PERSON", 0, 999999, 0.9),
    ],
)
def test_analyze_batch_invalid_coordinates_in_second_chunk_return_503_before_filtering(
    monkeypatch, bad_result
):
    from fastapi.testclient import TestClient
    from ner.triton_recognizer import NERProcessingError

    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    # Force a single JSON scalar to split into >= 2 text chunks so chunk #2 has chunk.start > 0.
    orig_plan_text_chunks = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan_text_chunks(
            text,
            max_chunk_characters=80,
            overlap_characters=16,
            boundary_search_characters=16,
        ),
    )

    orig_analyze_batch = recognizer.analyze_batch
    inject_fault = True

    def faulty_analyze_batch(items, **kwargs):
        real = orig_analyze_batch(items, **kwargs)
        if not inject_fault:
            return real
        assert len(items) >= 2, "expected multi-chunk scalar to exercise second-chunk boundary filter"
        broken = [list(pos) for pos in real]
        broken[1].append(bad_result)
        return broken

    monkeypatch.setattr(recognizer, "analyze_batch", faulty_analyze_batch)
    long_value = "Иван Петров " + ("обычный текст " * 10) + "Анна Сидорова"
    source = json.dumps({"payload": long_value}, ensure_ascii=False)

    with pytest.raises(NERProcessingError) as caught:
        server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert caught.value.phase == "postprocessing"
    assert caught.value.failure_class == "span_postprocessing_failed"

    client = TestClient(server.app)
    resp = client.post("/api/v1/analyze", json={"text": source, "input_kind": "json_arguments"})
    assert resp.status_code == 503
    assert recognizer.is_ready() is True

    inject_fault = False
    ok_resp = client.post("/api/v1/analyze", json={"text": source, "input_kind": "json_arguments"})
    assert ok_resp.status_code == 200
    assert sorted((e["entity_type"], e["text"]) for e in ok_resp.json()["entities"]) == [
        ("PERSON", "Анна Сидорова"),
        ("PERSON", "Иван Петров"),
    ]


def test_oversized_scalar_prepares_windows_once_and_matches_sequential(monkeypatch):
    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    recognizer._batch_max_tokens = 40
    recognizer._batch_max_logical_windows = 2
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    oversized_text = " ".join(f"tok{i}" for i in range(900)) + " Анна Сидорова " + " ".join(f"end{i}" for i in range(100))
    source = json.dumps(
        {"before": "Иван Петров", "huge": oversized_text, "after": "Alice"},
        ensure_ascii=False,
    )

    prepare_counts: dict[str, int] = {}
    orig_prepare = recognizer._prepare_window_input

    def spy_prepare(text):
        prepare_counts[text] = prepare_counts.get(text, 0) + 1
        return orig_prepare(text)

    monkeypatch.setattr(recognizer, "_prepare_window_input", spy_prepare)
    batched = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert prepare_counts[oversized_text] == 1

    original_analyze = recognizer.analyze
    monkeypatch.setattr(recognizer, "analyze", lambda text, **kw: original_analyze(text, **kw))
    sequential = server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    monkeypatch.delattr(recognizer, "analyze")

    assert batched.entities == sequential.entities
    assert [source[e["start"]:e["end"]] for e in batched.entities] == [
        "Иван Петров",
        "Анна Сидорова",
        "Alice",
    ]


def test_analyze_batch_accepts_cross_chunk_boundary_container_negative_offset(monkeypatch):
    from fastapi.testclient import TestClient
    from result_merging import (
        DETECTION_SOURCE_METADATA_KEY,
        NER_BOUNDARY_CONTAINER_KEY,
        SOURCE_NER,
    )

    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    orig_plan_text_chunks = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan_text_chunks(
            text,
            max_chunk_characters=80,
            overlap_characters=16,
            boundary_search_characters=16,
        ),
    )

    long_value = "A" * 12 + "\n" + (" " * 120) + "B" * 12
    source = json.dumps({"Base64": long_value}, ensure_ascii=False)
    planned_chunks = server.plan_text_chunks(long_value)
    assert len(planned_chunks) >= 2 and planned_chunks[-1].start > 0

    def boundary_analyze_batch(items, **kwargs):
        last_chunk = planned_chunks[-1]
        assert items[-1].boundary_context.offset == last_chunk.start
        container = RecognizerResult(
            entity_type="ORGANIZATION",
            start=-last_chunk.start,
            end=len(long_value) - last_chunk.start,
            score=0.95,
            recognition_metadata={
                DETECTION_SOURCE_METADATA_KEY: SOURCE_NER,
                NER_BOUNDARY_CONTAINER_KEY: True,
            },
        )
        return [[] for _ in range(len(items) - 1)] + [[container]]

    monkeypatch.setattr(recognizer, "analyze_batch", boundary_analyze_batch)
    client = TestClient(server.app)
    resp = client.post("/api/v1/analyze", json={"text": source, "input_kind": "json_arguments"})
    assert resp.status_code == 200
    encoded_value = json.dumps(long_value, ensure_ascii=False)[1:-1]
    start = source.index(encoded_value)
    assert any(
        e["entity_type"] == "ORGANIZATION"
        and e["start"] == start
        and e["end"] == start + len(encoded_value)
        for e in resp.json()["entities"]
    )


@pytest.mark.parametrize("delta_start,delta_end", [(-1, 0), (0, 1)])
def test_analyze_batch_rejects_out_of_bounds_boundary_container_with_503(
    monkeypatch, delta_start, delta_end
):
    from fastapi.testclient import TestClient
    from ner.triton_recognizer import NERProcessingError
    from result_merging import (
        DETECTION_SOURCE_METADATA_KEY,
        NER_BOUNDARY_CONTAINER_KEY,
        SOURCE_NER,
    )

    recognizer, _calls = _make_fake_triton_recognizer(batch_size=4)
    monkeypatch.setattr(server, "ner_recognizer", recognizer)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    orig_plan_text_chunks = server.plan_text_chunks
    monkeypatch.setattr(
        server,
        "plan_text_chunks",
        lambda text: orig_plan_text_chunks(
            text,
            max_chunk_characters=80,
            overlap_characters=16,
            boundary_search_characters=16,
        ),
    )

    long_value = "A" * 12 + "\n" + (" " * 120) + "B" * 12
    source = json.dumps({"Base64": long_value}, ensure_ascii=False)
    planned_chunks = server.plan_text_chunks(long_value)
    assert len(planned_chunks) >= 2 and planned_chunks[-1].start > 0

    def invalid_boundary_analyze_batch(items, **kwargs):
        last_chunk = planned_chunks[-1]
        assert items[-1].boundary_context.offset == last_chunk.start
        bad_container = RecognizerResult(
            entity_type="ORGANIZATION",
            start=-last_chunk.start + delta_start,
            end=len(long_value) - last_chunk.start + delta_end,
            score=0.95,
            recognition_metadata={
                DETECTION_SOURCE_METADATA_KEY: SOURCE_NER,
                NER_BOUNDARY_CONTAINER_KEY: True,
            },
        )
        return [[] for _ in range(len(items) - 1)] + [[bad_container]]

    monkeypatch.setattr(recognizer, "analyze_batch", invalid_boundary_analyze_batch)
    with pytest.raises(NERProcessingError) as caught:
        server._analyze_sync(server.AnalyzeRequest(text=source, input_kind="json_arguments"))
    assert caught.value.phase == "postprocessing"
    assert caught.value.failure_class == "span_postprocessing_failed"

    client = TestClient(server.app)
    resp = client.post("/api/v1/analyze", json={"text": source, "input_kind": "json_arguments"})
    assert resp.status_code == 503
    assert recognizer.is_ready() is True
