"""Context, boundaries, conservative decoding and the unchanged DKB corpus."""

import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recognizers import ALL_RECOGNIZERS
from recognizers.base64_data import Base64DataRecognizer, MAX_CANDIDATES, decode_candidate
from recognizers.sql_credentials import SqlCredentialRecognizer
from recognizers.json_strings import (
    MAX_JSON_CHARS, JsonStringRecognizer, decoded_string_offsets, iter_json_string_values,
)
from recognizers.credential_rules import AuthTokenRecognizer, LoginRecognizer, PasswordRecognizer
from result_merging import merge_results

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "tests/fixtures/dkb"
CASES = json.loads((CORPUS / "manifest.json").read_text())


def deterministic_entities(text):
    results = []
    for cls in ALL_RECOGNIZERS:
        recognizer = cls()
        results.extend(recognizer.analyze(text, recognizer.supported_entities, None))
    return merge_results(text, results, score_threshold=0.35).results


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["file"])
def test_corpus_bytes_and_deterministic_spans(case):
    raw = (CORPUS / case["file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == case["sha256"]
    text = raw.decode("utf-8")
    results = deterministic_entities(text)
    for expected in case["expected"]:
        if not expected["deterministic"]:
            continue
        assert any(
            result.start <= expected["start"] and result.end >= expected["end"]
            and result.entity_type in expected["entities"] and result.score >= 0.35
            for result in results
        ), (case["file"], expected["start"], expected["entities"])


def test_binary_fixture_preserves_unpadded_base64_scenario():
    text = (CORPUS / "17.txt").read_bytes().decode("utf-8")
    value = text.removeprefix("Base64: ").strip()
    assert len(value) == 44 and "=" not in value
    decoded = base64.b64decode(value, validate=True)
    assert decoded == b"DKB-TEST-017:" + bytes(range(0xE0, 0xF4))
    with pytest.raises(UnicodeDecodeError):
        decoded.decode("utf-8")
    assert Base64DataRecognizer().analyze(value, ["BASE64_DATA"]) == []
    results = Base64DataRecognizer().analyze(text, ["BASE64_DATA"])
    assert [text[result.start:result.end] for result in results] == [value]


@pytest.mark.parametrize("value", ["test", "2026", "AAAA", "bad@encoding", "invalid", "a" * 20000])
@pytest.mark.parametrize("key,entity", [("Base64", "BASE64_DATA"), ("payload_b64", "BASE64_DATA"), ("password_base64", "PASSWORD")])
def test_declared_values_do_not_require_valid_encoding(value, key, entity):
    text = f'{key}: "{value}"; next=ordinary'
    results = Base64DataRecognizer().analyze(text, [entity])
    assert [(r.entity_type, text[r.start:r.end]) for r in results] == [(entity, value)]


@pytest.mark.parametrize("inner", [
    'password="Synthetic-Pass-2026"',
    '{"credentials":"synthetic-credentials-2026"}',
    'Email: person@example.org',
    '-----BEGIN PRIVATE KEY-----\n' + 'A' * 64 + '\n-----END PRIVATE KEY-----',
    'INSERT INTO users (username, password_hash) VALUES (\'demo_user\', \'12c18f9642947bb56ca779b5cbb33ebb\');',
])
@pytest.mark.parametrize("urlsafe", [False, True])
@pytest.mark.parametrize("padding", [False, True])
def test_undeclared_sensitive_content_masks_whole_encoding(inner, urlsafe, padding):
    encode = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    value = encode(inner.encode()).decode()
    if not padding:
        value = value.rstrip("=")
    text = "Передано значение " + value + "."
    results = Base64DataRecognizer().analyze(text, ["BASE64_DATA"])
    assert [text[r.start:r.end] for r in results] == [value]


@pytest.mark.parametrize("value", [
    "test", "2026", "deadbeef", "a" * 32, "a" * 64,
    base64.b64encode(b"ordinary text without secrets").decode(),
    base64.b64encode(b"UnlabelledPassword2026!").decode(),
    base64.b64encode(bytes(range(32))).decode(),
    "ordinary_identifier_2026", "YWJj===", "YR==",
])
def test_unconfirmed_values_are_not_masked(value):
    assert Base64DataRecognizer().analyze(value, ["BASE64_DATA"]) == []


def test_multiline_declared_value_keeps_source_offsets():
    value = "YWJjZGVm\n    Z2hpamts"
    text = "Base64: " + value + "\nnext: ordinary"
    results = Base64DataRecognizer().analyze(text, ["BASE64_DATA"])
    assert [text[r.start:r.end] for r in results] == [value]


def test_decode_budget_never_affects_later_declared_fields():
    text = ("YWJjZGVm " * (MAX_CANDIDATES + 1)) + 'Base64: "test"'
    results = Base64DataRecognizer().analyze(text, ["BASE64_DATA"])
    assert [text[r.start:r.end] for r in results] == ["test"]


def test_ordinary_words_and_code_identifiers_do_not_exhaust_undeclared_base64_budget():
    code_words = [
        "function", "response", "database", "middleware", "configuration",
        "controller", "validation", "repository", "serializer", "connection",
        "request_handler", "user_profile", "getElementById", "ContentType",
        "processing", "monitoring", "deployment", "environment",
    ]
    prefix = " ".join(code_words * 20)  # 360 ordinary code tokens (>> MAX_CANDIDATES=64)
    secret_b64 = base64.b64encode(b"password=Synthetic-Pass-2026!").decode()
    text = f"{prefix}\nconst payload = '{secret_b64}';\n"

    results = Base64DataRecognizer().analyze(text, ["BASE64_DATA"])
    assert [text[r.start:r.end] for r in results] == [secret_b64]


def test_undeclared_base64_content_budget_still_bounds_valid_utf8_candidates(monkeypatch):
    import recognizers.base64_data as module

    recognizer = Base64DataRecognizer()
    inspected = 0
    orig = recognizer._has_sensitive_content

    def counting(inner):
        nonlocal inspected
        inspected += 1
        return orig(inner)

    monkeypatch.setattr(recognizer, "_has_sensitive_content", counting)
    benign_b64 = base64.b64encode(b"ordinary").decode()  # valid printable UTF-8
    secret_b64 = base64.b64encode(b"password=Synthetic-Pass-2026!").decode()
    text = (f"{benign_b64} " * (MAX_CANDIDATES + 5)) + secret_b64

    results = recognizer.analyze(text, ["BASE64_DATA"])
    assert inspected == MAX_CANDIDATES
    assert results == []


@pytest.mark.parametrize("probe_available", [True, False])
def test_decode_probe_limit_preserves_later_declared_value(monkeypatch, probe_available):
    import recognizers.base64_data as module

    original_decode = module.decode_candidate
    probes = 0

    def counted_decode(value):
        nonlocal probes
        probes += 1
        return original_decode(value)

    monkeypatch.setattr(module, "decode_candidate", counted_decode)
    value = base64.b64encode(b'password="Synthetic-Review-2026!"').decode()
    declared = "dGVzdA=="
    # These identifiers reach the decoder but never reach content inspection.
    prefix = "function " * (module.MAX_DECODE_PROBES - int(probe_available))
    text = prefix + f'{value}\npassword_base64: "{declared}"'

    results = Base64DataRecognizer(policy="content").analyze(text, None)

    expected = {("PASSWORD", declared)}
    if probe_available:
        expected.add(("BASE64_DATA", value))
    assert {(r.entity_type, text[r.start:r.end]) for r in results} == expected
    assert probes == module.MAX_DECODE_PROBES


def test_document_declarations_never_decode_or_inspect_contents(monkeypatch):
    import recognizers.base64_data as module

    def forbidden(*_args, **_kwargs):
        raise AssertionError("document declarations must not inspect encoded content")

    recognizer = Base64DataRecognizer()
    monkeypatch.setattr(module, "decode_candidate", forbidden)
    monkeypatch.setattr(recognizer, "_has_sensitive_content", forbidden)
    value = "A" * 140000
    text = f'password_base64="{value}"'
    results = recognizer.analyze_declared(text, ["PASSWORD"])
    assert [(r.entity_type, text[r.start:r.end]) for r in results] == [("PASSWORD", value)]
    assert recognizer.analyze_declared(text, ["BASE64_DATA"]) == []
    assert recognizer.analyze_declared(value, ["BASE64_DATA"]) == []


def test_no_recursive_decode_and_entity_filter_is_respected():
    inner = base64.b64encode(b'password="Synthetic-Pass-2026"')
    value = base64.b64encode(inner).decode()
    assert Base64DataRecognizer().analyze(value, ["BASE64_DATA"]) == []
    assert Base64DataRecognizer().analyze("Base64: dGVzdA==", ["PERSON"]) == []


@pytest.mark.parametrize("value", ["YR==", "YQ===", "YWJj-+/", "invalid!"])
def test_noncanonical_values_are_rejected_without_context(value):
    assert decode_candidate(value) is None


@pytest.mark.parametrize("body", [
    "VALUES ('user', 'hash'), ('other', 'second-hash');",
    "VALUES ('user', 'password,with)paren');",
    "VALUES ('user', 'quote''inside');",
])
def test_sql_literal_mapping_and_offsets(body):
    text = "INSERT INTO users (username, password_hash) " + body
    results = SqlCredentialRecognizer().analyze(text, ["PASSWORD"])
    assert results and all(r.entity_type == "PASSWORD" for r in results)
    assert all(text[r.start - 1] == "'" and text[r.end] == "'" for r in results)


@pytest.mark.parametrize("text", [
    "INSERT INTO users (username, password_hash) VALUES ('user', SHA256('pass'));",
    "INSERT INTO users (username, password_hash) VALUES ('user');",
    "INSERT INTO users (checksum) VALUES ('12c18f9642947bb56ca779b5cbb33ebb');",
    "INSERT INTO users (password_hash) SELECT hash FROM backup;",
])
def test_sql_expressions_and_unrelated_hashes_are_not_inferred(text):
    assert SqlCredentialRecognizer().analyze(text, ["PASSWORD"]) == []


def test_code_references_and_literals_are_distinct():
    text = 'import db\nDB_PASSWORD="Synthetic-Password-2026"\nconn(password=DB_PASSWORD)'
    results = PasswordRecognizer().analyze(text, ["PASSWORD"])
    assert [text[r.start:r.end] for r in results] == ["Synthetic-Password-2026"]
    results = PasswordRecognizer().analyze('password="DB_PASSWORD"', ["PASSWORD"])
    assert len(results) == 1
    assert PasswordRecognizer().analyze("PASSWORD=UNQUOTED_SECRET", ["PASSWORD"])
    text = 'DB_PASSWORD="Synthetic-Password-2026"\nPASSWORD=DB_PASSWORD'
    assert len(PasswordRecognizer().analyze(text, ["PASSWORD"])) == 2


def test_basic_json_and_multiline_curl_cover_full_value():
    value = "ZXh1ZXJuYWw6NXN4QjQyTjI0MzcyUDlk0DY82eA=="
    for text in ('{"authorization": "Basic ' + value + '"}',
                 "curl https://example.org \\\n --header 'Authorization: Basic " + value + "'"):
        results = AuthTokenRecognizer().analyze(text, ["AUTH_TOKEN"])
        assert [text[r.start:r.end] for r in results] == [value]


@pytest.mark.parametrize("key,entity", [("PASSWORD", "PASSWORD"), ("API_SECRET", "SECRET_KEY"), ("credentials", "AUTH_TOKEN"), ("basic_auth", "AUTH_TOKEN")])
@pytest.mark.parametrize("quoted", [False, True])
def test_long_secret_assignments_never_leave_a_tail(key, entity, quoted):
    from recognizers.credential_rules import SecretKeyRecognizer
    value = "A" * 20000
    text = f'{key}="{value}"' if quoted else f"{key}={value}"
    recognizer = {"PASSWORD": PasswordRecognizer, "SECRET_KEY": SecretKeyRecognizer, "AUTH_TOKEN": AuthTokenRecognizer}[entity]()
    results = recognizer.analyze(text, [entity])
    assert [text[r.start:r.end] for r in results] == [value]


def test_malformed_basic_alphabet_is_still_fully_protected():
    text = '{"Authorization": "Basic abcdef@not-base64!"}'
    results = AuthTokenRecognizer().analyze(text, ["AUTH_TOKEN"])
    assert [text[r.start:r.end] for r in results] == ["abcdef@not-base64!"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["file"])
def test_deterministic_corpus_inside_json_string(case):
    source = (CORPUS / case["file"]).read_bytes().decode("utf-8")
    text = json.dumps({"source": source}, ensure_ascii=False)
    start = text.index(': ') + 2
    decoded, offsets = decoded_string_offsets(text, start, len(text) - 1)
    assert decoded == source
    results = deterministic_entities(text)
    for expected in case["expected"]:
        if not expected["deterministic"]:
            continue
        assert any(r.start <= offsets[expected["start"]] and r.end >= offsets[expected["end"]] for r in results), (case["file"], expected["start"])


def test_json_unicode_surrogates_and_escape_boundaries():
    source = '😀 пароль="Synthetic-Pass-2026"\r\n'
    text = json.dumps({"source": source})
    results = JsonStringRecognizer().analyze(text, ["PASSWORD"])
    assert len(results) == 1
    assert text[results[0].start:results[0].end] == "Synthetic-Pass-2026"
    assert JsonStringRecognizer().analyze('{"source": broken}', ["PASSWORD"]) == []


def test_secret_json_field_with_escaped_quotes_is_masked_completely():
    text = json.dumps({"password": 'Synthetic-"Quoted"-Password-2026', "source": "ordinary"})
    results = deterministic_entities(text)
    assert len(results) == 1
    value = text[results[0].start:results[0].end]
    assert json.loads('"' + value + '"') == 'Synthetic-"Quoted"-Password-2026'


@pytest.mark.parametrize("field,entity", [("Base64", "BASE64_DATA"), ("password", "PASSWORD")])
def test_declared_container_does_not_leave_an_inner_key_tail(field, entity):
    value = '-----BEGIN PRIVATE KEY-----\n' + 'A' * 64 + '\n-----END PRIVATE KEY----- suffix'
    text = json.dumps({field: value}) if field == "password" else f'{field}: "{value}"'
    results = deterministic_entities(text)
    assert len(results) == 1
    assert results[0].entity_type == entity
    masked_value = text[results[0].start:results[0].end]
    assert masked_value.endswith("suffix")
    assert "BEGIN PRIVATE KEY" in masked_value


@pytest.mark.parametrize("text", [
    '{"ordinary":"YWJjZGVm","checksum":"deadbeef"}',
    '{"password":"placeholder","source":"ordinary text"}',
    '{"source": broken}',
    json.dumps({"source": "a" * MAX_JSON_CHARS}),
])
def test_json_projection_is_conservative_and_bounded(text):
    assert JsonStringRecognizer().analyze(text, ["PASSWORD", "BASE64_DATA"]) == []


@pytest.mark.parametrize("source", [
    'user: which file is needed?\nassistant: Done.',
    'user: write tests for this feature\nassistant: Done.',
    'user: Where are errors handled?\nassistant: Done.',
])
def test_json_projection_and_raw_login_rules_agree_on_dialogue_roles(source):
    text = json.dumps({"nested": [{"source": source}]})
    assert JsonStringRecognizer().analyze(text, ["LOGIN"]) == []
    assert LoginRecognizer().analyze(text, ["LOGIN"]) == []
    assert not deterministic_entities(text)


def test_json_dialogue_refinement_never_excludes_surrounding_secrets():
    source = (
        'user: which file is needed? LOGIN=dialogue_user_12 PASSWORD=DialoguePass-42 '
        'AUTH_TOKEN=dialogue-auth-token-42 SECRET_KEY=dialogue-secret-key-42\n'
        'assistant: Done.'
    )
    text = json.dumps({"source": source, "user": "outside_user_34"})
    results = deterministic_entities(text)
    assert {(r.entity_type, text[r.start:r.end]) for r in results} == {
        ("LOGIN", "dialogue_user_12"), ("LOGIN", "outside_user_34"),
        ("PASSWORD", "DialoguePass-42"), ("AUTH_TOKEN", "dialogue-auth-token-42"),
        ("SECRET_KEY", "dialogue-secret-key-42"),
    }


def test_json_dialogue_limit_retains_conservative_login_check():
    text = json.dumps({"padding": "a" * MAX_JSON_CHARS, "source": 'user: which file is needed?\nassistant: Done.'})
    results = LoginRecognizer().analyze(text, ["LOGIN"])
    assert [text[r.start:r.end] for r in results] == ["which"]


def test_json_value_iterator_excludes_keys_and_projects_surrogates():
    values = ['user: which file is needed?\r\nassistant: Done.', '😀 quote " slash \\ Ж']
    text = json.dumps({'user: write tests\nassistant: Done.': values})
    views = list(iter_json_string_values(text))
    assert [decoded for decoded, _offsets in views] == values
    for decoded, offsets in views:
        assert len(offsets) == len(decoded) + 1
        assert offsets == sorted(set(offsets))
        for index, character in enumerate(decoded):
            assert json.loads('"' + text[offsets[index]:offsets[index + 1]] + '"') == character


@pytest.mark.parametrize("text", [
    '{"source": broken}',
    '{"source": "ordinary", "number": Infinity}',
    json.dumps({"source": 'a' * MAX_JSON_CHARS}),
    '[' * 2000 + '"ordinary"' + ']' * 2000,
])
def test_json_value_iterator_rejects_invalid_or_excessive_inputs(text):
    assert list(iter_json_string_values(text)) == []


def test_explicit_json_login_field_is_not_exempted_by_dialogue_content():
    source = 'user: which file is needed?\nassistant: Done.'
    text = json.dumps({"user": source})
    results = deterministic_entities(text)
    assert len(results) == 1 and results[0].entity_type == "LOGIN"
    assert json.loads('"' + text[results[0].start:results[0].end] + '"') == source


def test_duplicate_json_fields_keep_all_source_values_protected():
    text = '{"source":"USER=acct_12","source":"user: which file is needed?\\nassistant: Done."}'
    results = deterministic_entities(text)
    assert {(r.entity_type, text[r.start:r.end]) for r in results} == {("LOGIN", "acct_12")}
