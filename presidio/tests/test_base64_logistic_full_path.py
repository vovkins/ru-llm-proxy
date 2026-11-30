"""Full Analyzer API with every deterministic recognizer and the document-level cascade.

The DKB corpus, its JSON projection and selective entity filters are compared
between the content and logistic policies. The transformer forward is stubbed.
"""
import base64
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from presidio_analyzer import AnalyzerEngine, RecognizerRegistry

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from presidio import analyzer_server
from recognizers import ALL_RECOGNIZERS
from recognizers.base64_data import Base64DataRecognizer
from text_chunking import plan_text_chunks

CORPUS = Path(__file__).resolve().parents[2] / "tests/fixtures/dkb"
TYPED = {"PASSWORD", "SECRET_KEY", "LOGIN", "AUTH_TOKEN"}


def client(monkeypatch, policy):
    monkeypatch.setenv("PRESIDIO_ANALYZER_BASE64_POLICY", policy)
    registry = RecognizerRegistry(supported_languages=["ru"])
    for recognizer_cls in ALL_RECOGNIZERS:
        registry.add_recognizer(recognizer_cls())
    engine = AnalyzerEngine(registry=registry, nlp_engine=analyzer_server.nlp_engine, supported_languages=["ru"])
    monkeypatch.setattr(analyzer_server, "analyzer", engine)
    monkeypatch.setattr(analyzer_server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(analyzer_server.ner_recognizer, "analyze", lambda *_a, **_k: [])
    return TestClient(analyzer_server.app)


def analyze(api, text, entities=None):
    response = api.post("/api/v1/analyze", json={"text": text, "entities": entities, "score_threshold": 0.35})
    assert response.status_code == 200
    return [(e["entity_type"], e["start"], e["end"]) for e in response.json()["entities"]]


VALUE = "U3ludGhldGljLVBhc3N3b3JkLTIwMjY="  # synthetic "Synthetic-Password-2026"
OTHER = "b3JkaW5hcnkgdGV4dCB3aXRob3V0IHNlY3JldHM="  # synthetic ordinary text
DECLARED_KEYS = ["password_base64", "secret_key_base64", "login_base64", "auth_token_base64", "api_key_base64"]
DECLARED_TYPES = [
    ("password_base64", "PASSWORD"),
    ("secret_key_base64", "SECRET_KEY"),
    ("login_base64", "LOGIN"),
    ("auth_token_base64", "AUTH_TOKEN"),
    ("api_key_base64", "SECRET_KEY"),
]


def declared_documents():
    """Synthetic declared credentials: plain and JSON-escaped keys, nesting, arrays, text."""
    for key in DECLARED_KEYS:
        escaped = key.replace("base64", "b\\u0061se64")
        for spelling in (key, escaped):
            yield f"{key}:{spelling == key}:flat", '{"%s":"%s","note":"%s"}' % (spelling, VALUE, OTHER)
            yield f"{key}:{spelling == key}:nested", '{"a":{"b":[{"%s":"%s"}]},"c":"%s"}' % (spelling, VALUE, OTHER)
        yield f"{key}:text", f"{key}={VALUE}\n{OTHER}"


def corpus():
    for path in sorted(CORPUS.glob("*.txt"), key=lambda p: int(p.stem)):
        text = path.read_bytes().decode("utf-8")
        yield path.stem, text
        yield path.stem + ".json", json.dumps({"source": text}, ensure_ascii=False)
    yield from declared_documents()


@pytest.fixture(scope="module")
def results():
    monkeypatch = pytest.MonkeyPatch()
    try:
        out = {}
        for policy in ("content", "logistic"):
            api = client(monkeypatch, policy)
            for name, text in corpus():
                out[policy, name] = analyze(api, text)
                if policy == "logistic":
                    out["filtered", name] = analyze(api, text, ["BASE64_DATA"])
        return out
    finally:
        monkeypatch.undo()


def test_content_finds_undeclared_base64_at_end_of_multichunk_code(monkeypatch):
    block = (
        "def normalize_response_payload(request_context, previous_state):\n"
        "    runtime_configuration = resolve_service_configuration(request_context)\n"
        "    return format_response_payload(runtime_configuration, previous_state)\n\n"
    )
    clean = block * (256_000 // len(block))
    value = base64.b64encode(b'password="Synthetic-Review-2026!"').decode()
    source = clean + f'payload = "{value}"\n'
    chunks = plan_text_chunks(source)
    start = len(clean) + len('payload = "')
    assert len(chunks) > 1
    assert chunks[-1].start < start < start + len(value) < chunks[-1].end

    api = client(monkeypatch, "content")
    assert analyze(api, clean, ["BASE64_DATA"]) == []
    assert analyze(api, source, ["BASE64_DATA"]) == [
        ("BASE64_DATA", start, start + len(value)),
    ]


@pytest.mark.parametrize("name", [name for name, _ in corpus()])
def test_logistic_keeps_every_content_range_and_type(results, name):
    content, logistic = set(results["content", name]), results["logistic", name]
    assert content <= set(logistic)
    assert all(a[2] <= b[1] for a, b in zip(sorted(logistic, key=lambda r: r[1]), sorted(logistic, key=lambda r: r[1])[1:]))


@pytest.mark.parametrize("name,text", list(corpus()))
def test_excluded_declared_types_are_not_reclassified(results, name, text):
    declared = [
        (r.start, r.end)
        for r in Base64DataRecognizer(policy="logistic").analyze_document(text, None)
        if r.entity_type in TYPED
    ]
    for _, start, end in results["filtered", name]:
        assert not any(a < end and start < b for a, b in declared)
    if name.startswith(tuple(DECLARED_KEYS)):
        assert declared, "synthetic documents must contain a declared credential"
        assert any(start <= text.index(OTHER) < end for _, start, end in results["filtered", name])


@pytest.mark.parametrize("key,kind", DECLARED_TYPES)
@pytest.mark.parametrize("escaped_position", [None, 0, -1])
@pytest.mark.parametrize("left,right", [
    ("", ""), (" ", " "), (r"\n", r"\n"),
    (r"\u0020", r"\u0020"), (r"\t", r"\r\n"),
])
def test_json_member_owns_escaped_whitespace_and_keeps_filter(
    monkeypatch, key, kind, escaped_position, left, right,
):
    api = client(monkeypatch, "logistic")
    if escaped_position is not None:
        index = key.index("base64") if escaped_position == -1 else escaped_position
        key = key[:index] + r"\u%04x" % ord(key[index]) + key[index + 1:]
    member = '"%s":"%s%s%s"' % (key, left, VALUE, right)
    for text in (
        '{%s,"note":"%s"}' % (member, OTHER),
        '{"outer":{"items":[{%s}]},"note":"%s"}' % (member, OTHER),
        '[{"note":"%s"},{%s}]' % (OTHER, member),
    ):
        json.loads(text)
        start, end = text.index(VALUE), text.index(VALUE) + len(VALUE)
        other = ("BASE64_DATA", text.index(OTHER), text.index(OTHER) + len(OTHER))
        assert analyze(api, text, ["BASE64_DATA"]) == [other]
        for entities in (["BASE64_DATA", kind], [kind], None):
            found = analyze(api, text, entities)
            matching = [(t, s, e) for t, s, e in found if s < end and start < e]
            assert len(matching) == 1
            assert matching[0][0] == kind
            assert matching[0][1] <= start and end <= matching[0][2]
            if entities != [kind]:
                assert other in found
