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
