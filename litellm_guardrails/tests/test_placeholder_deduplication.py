"""Tests for opt-in placeholder deduplication, provenance isolation, and multi-turn stability."""

import json
import re
from unittest.mock import AsyncMock

import pytest

from litellm_guardrails.pii_guardrail import RuPIIGuardrail
from litellm_guardrails.restoration_mapping import RestorationMapping
from litellm_guardrails.streaming_restoration import restore_arguments, restore_text
from litellm_guardrails.tests.test_anthropic_restoration import (
    AUTH,
    chunks,
    collect,
    events,
    guard as make_anthropic_guard,
    message,
)


def _dedup_guard(enabled: bool = True) -> RuPIIGuardrail:
    g = make_anthropic_guard()
    g.dictionary_substitutions_enabled = False
    g.deduplicate_placeholders = enabled
    return g


def test_dedup_disabled_by_default_preserves_distinct_placeholders():
    g = RuPIIGuardrail()
    assert g.deduplicate_placeholders is False
    phone = "+79031234567"
    text = f"Телефоны {phone} и {phone}"
    entities = [
        {"entity_type": "PHONE_NUMBER", "start": m.start(), "end": m.end()}
        for m in re.finditer(re.escape(phone), text)
    ]
    masked, mapping = g._mask_text(text, entities)
    assert masked == "Телефоны <PHONE_NUMBER_1> и <PHONE_NUMBER_2>"
    assert mapping == {"<PHONE_NUMBER_1>": phone, "<PHONE_NUMBER_2>": phone}


def test_dedup_enabled_reuses_placeholder_within_text():
    g = RuPIIGuardrail(deduplicate_placeholders=True)
    assert g.deduplicate_placeholders is True
    phone = "+79031234567"
    text = f"Телефоны {phone}, {phone} и {phone}"
    entities = [
        {"entity_type": "PHONE_NUMBER", "start": m.start(), "end": m.end()}
        for m in re.finditer(re.escape(phone), text)
    ]
    masked, mapping = g._mask_text(text, entities)
    assert masked == "Телефоны <PHONE_NUMBER_1>, <PHONE_NUMBER_1> и <PHONE_NUMBER_1>"
    assert mapping == {"<PHONE_NUMBER_1>": phone}
    assert restore_text(masked, mapping) == text


def test_dedup_isolates_json_number_json_string_and_plain_provenance():
    g = RuPIIGuardrail(deduplicate_placeholders=True)
    counts: dict[str, int] = {}
    v2p: dict[tuple[str, str, str], str] = {}

    # 1) Same digits as JSON number vs plain text MUST stay distinct so quoting is never corrupted.
    json_doc = '{"passport":122648,"other":122648}'
    num_entities = [
        {"entity_type": "RU_PASSPORT", "start": m.start(), "end": m.end()}
        for m in re.finditer("122648", json_doc)
    ]
    masked_json, map_json = g._mask_text(
        json_doc, num_entities, counts, value_to_placeholder=v2p,
    )
    assert masked_json == '{"passport":"<RU_PASSPORT_1>","other":"<RU_PASSPORT_1>"}'
    assert map_json.json_numbers == {"<RU_PASSPORT_1>"}

    plain_doc = "Паспорт 122648"
    plain_entities = [
        {"entity_type": "RU_PASSPORT", "start": plain_doc.index("122648"), "end": len(plain_doc)}
    ]
    masked_plain, map_plain = g._mask_text(
        plain_doc, plain_entities, counts, value_to_placeholder=v2p,
    )
    assert masked_plain == "Паспорт <RU_PASSPORT_2>"
    assert "<RU_PASSPORT_2>" not in map_plain.json_numbers

    combined = RestorationMapping(map_json)
    combined.update(map_plain)
    assert json.loads(restore_arguments(masked_json, combined)) == {"passport": 122648, "other": 122648}
    assert restore_text(masked_plain, combined) == plain_doc

    # 2) Same value with backslash in JSON string vs plain text MUST stay distinct.
    esc_doc = r'{"name":"Ivan\nPetrov"}'
    raw_esc = r'Ivan\nPetrov'
    esc_start = esc_doc.index(raw_esc)
    masked_esc, map_esc = g._mask_text(
        esc_doc,
        [{"entity_type": "PERSON", "start": esc_start, "end": esc_start + len(raw_esc)}],
        counts,
        value_to_placeholder=v2p,
    )
    assert map_esc.json_strings == {"<PERSON_1>"}
    masked_plain_esc, map_plain_esc = g._mask_text(
        raw_esc,
        [{"entity_type": "PERSON", "start": 0, "end": len(raw_esc)}],
        counts,
        value_to_placeholder=v2p,
    )
    assert masked_plain_esc == "<PERSON_2>"
    assert "<PERSON_2>" not in map_plain_esc.json_strings


@pytest.mark.asyncio
async def test_dedup_across_multi_turn_request_and_streaming_restore():
    g = _dedup_guard(enabled=True)

    async def analyze(text):
        found = []
        for name in ("Иван Петров", "Анна Сидорова"):
            for m in re.finditer(re.escape(name), text):
                found.append({"start": m.start(), "end": m.end(), "entity_type": "PERSON"})
        return found

    g._analyze_text = AsyncMock(side_effect=analyze)

    # Turn 1
    turn1 = {"messages": [{"role": "user", "content": "Напиши Иван Петров про проект."}]}
    await g.async_pre_call_hook(AUTH, None, turn1, "anthropic_messages")
    assert turn1["messages"][0]["content"] == "Напиши <PERSON_1> про проект."

    # Turn 2: full stateless history with repeated mentions of Иван Петров
    turn2 = {
        "stream": True,
        "messages": [
            {"role": "user", "content": "Напиши Иван Петров про проект."},
            {"role": "assistant", "content": "Хорошо, свяжусь с Иван Петров."},
            {"role": "user", "content": "Добавь в копию Анна Сидорова и снова Иван Петров."},
        ],
    }
    await g.async_pre_call_hook(AUTH, None, turn2, "anthropic_messages")
    # Prefix from Turn 1 stays byte-identical -> KV-cache friendly!
    assert turn2["messages"][0]["content"] == turn1["messages"][0]["content"]
    assert turn2["messages"][1]["content"] == "Хорошо, свяжусь с <PERSON_1>."
    assert turn2["messages"][2]["content"] == "Добавь в копию <PERSON_2> и снова <PERSON_1>."

    # Stored Redis mapping for turn2 has only 2 entries instead of 4.
    turn2_req_id = turn2["metadata"]["pii_request_id"]
    stored = json.loads(g._redis.values[f"pii_mapping:{turn2_req_id}"])
    assert stored == {"<PERSON_1>": "Иван Петров", "<PERSON_2>": "Анна Сидорова"}

    # Streaming restoration restores all repeated placeholders cleanly.
    reply_wire = "Письмо для <PERSON_1> и <PERSON_2> (повтор: <PERSON_1>)."
    output = [
        e async for e in g.async_post_call_streaming_iterator_hook(
            AUTH, chunks(events(reply_wire, {"owner": "<PERSON_1>"}, split=5)), turn2,
        )
    ]
    text_out, tool_out = collect(output)
    assert text_out == "Письмо для Иван Петров и Анна Сидорова (повтор: Иван Петров)."
    assert tool_out == {"owner": "Иван Петров"}


@pytest.mark.asyncio
async def test_dedup_preserves_json_key_provenance_when_reused_as_plain_value():
    g = _dedup_guard(enabled=True)

    async def analyze(text):
        return [
            {"start": m.start(), "end": m.end(), "entity_type": "PERSON"}
            for m in re.finditer("Alice", text)
        ]

    g._analyze_text = AsyncMock(side_effect=analyze)
    block = {
        "type": "tool_use",
        "id": "call_1",
        "name": "Write",
        "input": {"Alice": {"nested": [{"Alice": 42}]}, "value": "Alice"},
    }
    request = {
        "messages": [
            {"role": "assistant", "content": [block]},
            {"role": "user", "content": "Привет, Alice!"},
        ]
    }
    await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")
    assert block["input"] == {"<PERSON_1>": {"nested": [{"<PERSON_1>": 42}]}, "value": "<PERSON_1>"}
    assert request["messages"][1]["content"] == "Привет, <PERSON_1>!"

    reply = message("Ок, <PERSON_1>", block["input"])
    await g.async_post_call_success_hook(request, AUTH, reply)
    assert reply["content"][0]["text"] == "Ок, Alice"
    assert reply["content"][1]["input"] == {"Alice": {"nested": [{"Alice": 42}]}, "value": "Alice"}


@pytest.mark.asyncio
async def test_dedup_reuses_inherited_mapping_in_stateful_history():
    g = _dedup_guard(enabled=True)
    inherited = RestorationMapping({"<PERSON_1>": "Alice"}, json_keys={"<PERSON_1>"})
    g._prepare_responses_state = AsyncMock(return_value=inherited)

    async def analyze(text):
        return [
            {"start": m.start(), "end": m.end(), "entity_type": "PERSON"}
            for m in re.finditer("Alice", text)
        ]

    g._analyze_text = AsyncMock(side_effect=analyze)
    request = {"messages": [{"role": "user", "content": "Снова Alice"}]}
    await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")
    assert request["messages"][0]["content"] == "Снова <PERSON_1>"

    reply = message("Ответ для <PERSON_1>", {"<PERSON_1>": 7})
    await g.async_post_call_success_hook(request, AUTH, reply)
    assert reply["content"][0]["text"] == "Ответ для Alice"
    assert reply["content"][1]["input"] == {"Alice": 7}


@pytest.mark.asyncio
async def test_dedup_still_respects_literal_reserved_placeholders():
    g = _dedup_guard(enabled=True)

    async def analyze(text):
        return [
            {"start": m.start(), "end": m.end(), "entity_type": "PERSON"}
            for m in re.finditer("Alice", text)
        ]

    g._analyze_text = AsyncMock(side_effect=analyze)
    request = {
        "messages": [
            {"role": "user", "content": "Alice и Alice"},
            {"role": "user", "content": "Пример <PERSON_1>"},
        ]
    }
    await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")
    assert request["messages"][0]["content"] == "<PERSON_2> и <PERSON_2>"
    assert request["messages"][1]["content"] == "Пример <PERSON_1>"

    wire = "\n".join(m["content"] for m in request["messages"])
    reply = message(wire)
    await g.async_post_call_success_hook(request, AUTH, reply)
    assert reply["content"][0]["text"] == "Alice и Alice\nПример <PERSON_1>"


def _make_stateful_harness(monkeypatch, *, dedup: bool = True, dictionary_rules=None):
    from types import SimpleNamespace
    from litellm_guardrails import pii_guardrail as module
    from litellm_guardrails.dictionary_policy import DictionarySubstitutionPolicy
    from litellm_guardrails.tests.test_responses_history import MemoryStore

    monkeypatch.setattr(module, "LITELLM_SALT_KEY", "test-only-state-salt")
    guardrail = RuPIIGuardrail(
        pre_egress_policy_mode="off",
        final_payload_leak_check_mode="off",
        synthetic_pii_allowlist_enabled=False,
        deduplicate_placeholders=dedup,
        dictionary_substitutions_enabled=bool(dictionary_rules),
        dictionary_substitutions_file="",
    )
    if dictionary_rules:
        guardrail.dictionary_substitution_policy = DictionarySubstitutionPolicy.from_config(
            dictionary_rules
        )
    store = MemoryStore()
    guardrail._analysis_cache_secret = None
    guardrail._responses_state_store = AsyncMock(return_value=store)
    temporary: dict[str, RestorationMapping] = {}

    async def save(request_id, mapping):
        temporary[request_id] = mapping.copy()

    async def load(request_id):
        return temporary.get(request_id, RestorationMapping()).copy()

    async def delete(request_id):
        temporary.pop(request_id, None)

    async def analyze(text, *_args):
        return [
            {"entity_type": "EMAIL_ADDRESS", "start": m.start(), "end": m.end(), "score": 1.0}
            for m in re.finditer(r"[a-z]+@example\.test", text)
        ]

    guardrail._save_mapping = AsyncMock(side_effect=save)
    guardrail._load_mapping = AsyncMock(side_effect=load)
    guardrail._delete_mapping = AsyncMock(side_effect=delete)
    guardrail._analyze_text_with_cache = AsyncMock(side_effect=analyze)
    return guardrail, store, temporary, SimpleNamespace(token="trusted-key-hash")


async def _run_responses_turn(
    harness,
    input_payload,
    response_id,
    output_text,
    *,
    previous=None,
    stream=False,
    output_arguments=False,
):
    from litellm_guardrails.tests.test_responses_history import response as make_response

    guardrail, _store, temporary, auth = harness
    data = {"input": input_payload, "model": "gpt-6-luna", "stream": stream, "store": False}
    if previous:
        data["previous_response_id"] = previous
    await guardrail.async_pre_call_hook(auth, None, data, "aresponses")
    captured = data["input"]
    result = make_response(response_id, output_text, arguments=output_arguments)
    if stream:
        field = "function_call_arguments" if output_arguments else "output_text"

        async def events_gen():
            yield {"type": "response.created", "response": make_response(response_id, "", status="in_progress")}
            for start in range(0, len(output_text), 5):
                yield {
                    "type": f"response.{field}.delta",
                    "item_id": "item-test",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": output_text[start:start + 5],
                }
            yield {"type": "response.completed", "response": result}

        received = [
            ev async for ev in guardrail.async_post_call_streaming_iterator_hook(auth, events_gen(), data)
        ]
        deltas = "".join(e.get("delta", "") for e in received)
        final = received[-1]["response"]
    else:
        await guardrail.async_post_call_success_hook(data, auth, result)
        final = result
        deltas = (
            final["output"][0]["arguments"]
            if output_arguments
            else final["output"][0]["content"][0]["text"]
        )
    assert not temporary
    return captured, deltas, final


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case_name,args_json,expected_provider_args,echo_args,expected_restored",
    [
        (
            "escaped_literal_key",
            '{"alpha@example.test":"owner","\\u003cEMAIL_ADDRESS_1\\u003e":"literal"}',
            '{"<EMAIL_ADDRESS_2>":"owner","\\u003cEMAIL_ADDRESS_1\\u003e":"literal"}',
            '{"<EMAIL_ADDRESS_2>":"owner","kept":"ok"}',
            {"alpha@example.test": "owner", "kept": "ok"},
        ),
        (
            "plain_literal_key",
            '{"alpha@example.test":"owner","<EMAIL_ADDRESS_1>":"literal"}',
            '{"<EMAIL_ADDRESS_2>":"owner","<EMAIL_ADDRESS_1>":"literal"}',
            '{"<EMAIL_ADDRESS_2>":"owner","kept":"ok"}',
            {"alpha@example.test": "owner", "kept": "ok"},
        ),
        (
            "escaped_literal_value",
            '{"k":"alpha@example.test","lit":"\\u003cEMAIL_ADDRESS_1\\u003e"}',
            '{"k":"<EMAIL_ADDRESS_2>","lit":"\\u003cEMAIL_ADDRESS_1\\u003e"}',
            '{"k":"<EMAIL_ADDRESS_2>","note":"done"}',
            {"k": "alpha@example.test", "note": "done"},
        ),
        (
            "plain_literal_value",
            '{"k":"alpha@example.test","lit":"<EMAIL_ADDRESS_1>"}',
            '{"k":"<EMAIL_ADDRESS_2>","lit":"<EMAIL_ADDRESS_1>"}',
            '{"k":"<EMAIL_ADDRESS_2>","note":"done"}',
            {"k": "alpha@example.test", "note": "done"},
        ),
        (
            "conflict_free_repeat",
            '{"alpha@example.test":"owner"}',
            '{"<EMAIL_ADDRESS_1>":"owner"}',
            '{"<EMAIL_ADDRESS_1>":"owner"}',
            {"alpha@example.test": "owner"},
        ),
    ],
)
async def test_previous_response_id_reserves_json_argument_literals_without_mutating_parent(
    monkeypatch, stream, case_name, args_json, expected_provider_args, echo_args, expected_restored
):
    harness = _make_stateful_harness(monkeypatch, dedup=True)
    guardrail, store, temporary, auth = harness
    owner = store.owner(auth.token)

    captured_1, out_1, _ = await _run_responses_turn(
        harness,
        "First alpha@example.test",
        "resp-parent",
        "<EMAIL_ADDRESS_1>",
        stream=stream,
    )
    assert captured_1 == "First <EMAIL_ADDRESS_1>"
    assert out_1 == "alpha@example.test"
    parent_before = await store.load(owner, "gpt-6-luna", "resp-parent")
    assert parent_before == {"<EMAIL_ADDRESS_1>": "alpha@example.test"}
    assert parent_before.json_keys == set()

    turn2_input = [
        {
            "type": "function_call",
            "call_id": "call-2",
            "name": "save",
            "arguments": args_json,
        }
    ]
    captured_2, out_2, _ = await _run_responses_turn(
        harness,
        turn2_input,
        f"resp-child-{case_name}",
        echo_args,
        previous="resp-parent",
        stream=stream,
        output_arguments=True,
    )
    assert captured_2[0]["arguments"] == expected_provider_args
    assert json.loads(out_2) == expected_restored

    # Parent snapshot must remain strictly immutable.
    parent_after = await store.load(owner, "gpt-6-luna", "resp-parent")
    assert parent_after == {"<EMAIL_ADDRESS_1>": "alpha@example.test"}
    assert parent_after.json_keys == set()
    assert not temporary


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_previous_response_id_respects_dictionary_reserved_placeholders_before_reuse(
    monkeypatch, stream
):
    # Part 1: Irreversible dictionary output reserving <EMAIL_ADDRESS_1> prevents minting/reusing it.
    harness_irrev = _make_stateful_harness(
        monkeypatch,
        dedup=True,
        dictionary_rules=[
            {"id": "irrev", "source": "InternalTag", "replacement": "<EMAIL_ADDRESS_1>", "restore": False},
        ],
    )
    captured_irrev, out_irrev, _ = await _run_responses_turn(
        harness_irrev,
        "alpha@example.test InternalTag alpha@example.test",
        "resp-irrev",
        "<EMAIL_ADDRESS_2> / <EMAIL_ADDRESS_2>",
        stream=stream,
    )
    assert captured_irrev == "<EMAIL_ADDRESS_2> <EMAIL_ADDRESS_1> <EMAIL_ADDRESS_2>"
    assert out_irrev == "alpha@example.test / alpha@example.test"

    # Part 2: Previous response with both PII and dictionary + escaped key conflict in turn 2.
    harness = _make_stateful_harness(
        monkeypatch,
        dedup=True,
        dictionary_rules=[
            {"id": "company", "source": "Company Alpha", "replacement": "Cedar Studio", "restore": True},
        ],
    )
    guardrail, store, temporary, auth = harness
    owner = store.owner(auth.token)

    await _run_responses_turn(
        harness,
        "Contact alpha@example.test from Company Alpha",
        "resp-dict-parent",
        "<EMAIL_ADDRESS_1> / Cedar Studio",
        stream=stream,
    )
    parent_before = await store.load(owner, "gpt-6-luna", "resp-dict-parent")

    turn2_input = [
        {
            "type": "function_call",
            "call_id": "call-dict",
            "name": "save",
            "arguments": '{"alpha@example.test":"owner","\\u003cEMAIL_ADDRESS_1\\u003e":"literal","org":"Company Alpha","org2":"COMPANY ALPHA"}',
        }
    ]
    captured_2, out_2, _ = await _run_responses_turn(
        harness,
        turn2_input,
        "resp-dict-child",
        '{"<EMAIL_ADDRESS_2>":"owner","org":"Cedar Studio","org2":"<DICT_1>"}',
        previous="resp-dict-parent",
        stream=stream,
        output_arguments=True,
    )
    assert captured_2[0]["arguments"] == (
        '{"<EMAIL_ADDRESS_2>":"owner","\\u003cEMAIL_ADDRESS_1\\u003e":"literal",'
        '"org":"Cedar Studio","org2":"<DICT_1>"}'
    )
    assert json.loads(out_2) == {
        "alpha@example.test": "owner",
        "org": "Company Alpha",
        "org2": "COMPANY ALPHA",
    }
    assert await store.load(owner, "gpt-6-luna", "resp-dict-parent") == parent_before
    assert not temporary


@pytest.mark.asyncio
async def test_plain_text_not_parsed_as_json_and_nested_json_strings_not_recursively_decoded(monkeypatch):
    harness = _make_stateful_harness(monkeypatch, dedup=True)
    await _run_responses_turn(harness, "alpha@example.test", "resp-p", "<EMAIL_ADDRESS_1>")

    # Plain content with JSON-like text containing \u003c is NOT parsed as JSON -> reuse stays enabled.
    captured_plain, _, _ = await _run_responses_turn(
        harness,
        'alpha@example.test {"lit":"\\u003cEMAIL_ADDRESS_1\\u003e"}',
        "resp-c1",
        "<EMAIL_ADDRESS_1>",
        previous="resp-p",
    )
    assert captured_plain.startswith("<EMAIL_ADDRESS_1> ")

    # Double-escaped JSON inside a JSON argument value decodes only once (not recursively).
    nested_args = json.dumps({"email": "alpha@example.test", "nested": r'{"k":"\u003cEMAIL_ADDRESS_1\u003e"}'})
    captured_nested, _, _ = await _run_responses_turn(
        harness,
        [{"type": "function_call", "call_id": "c", "name": "f", "arguments": nested_args}],
        "resp-c2",
        '{"email":"<EMAIL_ADDRESS_1>"}',
        previous="resp-p",
        output_arguments=True,
    )
    assert json.loads(captured_nested[0]["arguments"])["email"] == "<EMAIL_ADDRESS_1>"


@pytest.mark.asyncio
@pytest.mark.parametrize("dedup", [True, False])
async def test_redaction_count_and_entity_metrics_separate_from_mapping_size(dedup):
    from unittest.mock import patch
    from litellm_guardrails import metrics as guardrail_metrics

    g = _dedup_guard(enabled=dedup)
    secrets = [
        ("EMAIL_ADDRESS", "alpha@example.test"),
        ("EMAIL_ADDRESS", "beta@example.test"),
        ("PHONE_NUMBER", "+79031234567"),
        ("PERSON", "Иван Петров"),
        ("ORGANIZATION", "ООО Север"),
    ]

    async def analyze(text):
        found = []
        for etype, val in secrets:
            for m in re.finditer(re.escape(val), text):
                found.append({"start": m.start(), "end": m.end(), "entity_type": etype, "score": 1.0})
        return found

    g._analyze_text = AsyncMock(side_effect=analyze)

    # 20 messages * 9 occurrences = 180 total masked occurrences of 5 distinct values.
    # Each message repeats alpha (2x), beta (2x), phone (2x), person (2x), org (1x) = 9/msg.
    msg_template = (
        "alpha@example.test beta@example.test +79031234567 Иван Петров ООО Север "
        "alpha@example.test beta@example.test +79031234567 Иван Петров"
    )
    request = {"messages": [{"role": "user", "content": msg_template} for _ in range(20)]}

    audits = []
    observed_mapping_sizes = []
    before_counts = {
        etype: guardrail_metrics.PII_ENTITIES_DETECTED.labels(entity_type=etype)._value.get()
        for etype in ("EMAIL_ADDRESS", "PHONE_NUMBER", "PERSON", "ORGANIZATION")
    }
    orig_log = g._log_gateway_audit

    def capture_audit(**kwargs):
        audits.append(kwargs)
        return orig_log(**kwargs)

    with patch.object(g, "_log_gateway_audit", side_effect=capture_audit):
        with patch.object(guardrail_metrics.PII_MAPPING_SIZE, "observe", side_effect=observed_mapping_sizes.append):
            await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")

    audit = audits[-1]
    assert audit["redaction_count"] == 180
    assert audit["entity_counts"] == {
        "EMAIL_ADDRESS": 80,
        "PHONE_NUMBER": 40,
        "PERSON": 40,
        "ORGANIZATION": 20,
    }
    after_counts = {
        etype: guardrail_metrics.PII_ENTITIES_DETECTED.labels(entity_type=etype)._value.get()
        for etype in ("EMAIL_ADDRESS", "PHONE_NUMBER", "PERSON", "ORGANIZATION")
    }
    assert {k: after_counts[k] - before_counts[k] for k in before_counts} == audit["entity_counts"]

    req_id = request["metadata"]["pii_request_id"]
    stored = json.loads(g._redis.values[f"pii_mapping:{req_id}"])
    expected_mapping_size = 5 if dedup else 180
    assert len(stored) == expected_mapping_size
    assert observed_mapping_sizes == [expected_mapping_size]
    # No raw secrets in audit payload.
    serialized_audit = json.dumps(
        {k: v for k, v in audit.items() if k != "data"}, default=str, ensure_ascii=False
    )
    for _, val in secrets:
        assert val not in serialized_audit


@pytest.mark.asyncio
async def test_redaction_count_counts_numeric_literal_once_and_ignores_excluded_spans():
    from unittest.mock import patch
    from litellm_guardrails.dictionary_policy import DictionarySubstitutionPolicy

    g = _dedup_guard(enabled=True)
    g.dictionary_substitutions_enabled = True
    g.dictionary_substitution_policy = DictionarySubstitutionPolicy.from_config([
        {"id": "bank", "source": "Т-Банк", "replacement": "Зетта Групп", "restore": True},
    ])

    async def analyze(text):
        found = []
        # Two overlapping/adjacent findings inside one JSON numeric literal -> must count as 1 redaction.
        if "122648" in text:
            pos = text.index("122648")
            found.append({"start": pos, "end": pos + 4, "entity_type": "RU_PASSPORT", "score": 0.9})
            found.append({"start": pos + 4, "end": pos + 6, "entity_type": "RU_PASSPORT", "score": 0.9})
        # Spurious finding inside dictionary replacement span -> excluded, must count as 0.
        if "Зетта Групп" in text:
            pos = text.index("Зетта Групп")
            found.append({"start": pos, "end": pos + len("Зетта Групп"), "entity_type": "ORGANIZATION", "score": 0.9})
        return found

    g._analyze_text = AsyncMock(side_effect=analyze)
    audits = []
    request = {
        "messages": [
            {"role": "user", "content": '{"bank":"Т-Банк","num":122648}'},
            {"role": "user", "content": '{"num":122648}'},
        ]
    }
    with patch.object(g, "_log_gateway_audit", side_effect=lambda **kw: audits.append(kw)):
        await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")

    audit = audits[-1]
    assert audit["redaction_count"] == 2
    assert audit["entity_counts"] == {"RU_PASSPORT": 2}
    req_id = request["metadata"]["pii_request_id"]
    stored = json.loads(g._redis.values[f"pii_mapping:{req_id}"])
    assert stored["values"]["<RU_PASSPORT_1>"] == "122648"
    assert stored["json_numbers"] == ["<RU_PASSPORT_1>"]


def test_env_flag_reaches_guardrail_process_and_defaults_to_false_when_unset():
    import os
    import subprocess
    import sys

    base_env = dict(os.environ)
    base_env.pop("PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS", None)
    base_env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

    code = (
        "from litellm_guardrails.pii_guardrail import RuPIIGuardrail; "
        "print(RuPIIGuardrail().deduplicate_placeholders)"
    )
    for flag_value, expected in [(None, "False"), ("false", "False"), ("true", "True")]:
        env = dict(base_env)
        if flag_value is not None:
            env["PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS"] = flag_value
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip().splitlines()[-1] == expected


@pytest.mark.asyncio
async def test_redaction_count_tracks_historical_placeholder_reuse_and_block_mode_unchanged(monkeypatch):
    from unittest.mock import patch
    import litellm
    from litellm_guardrails import metrics as guardrail_metrics

    harness = _make_stateful_harness(monkeypatch, dedup=True)
    guardrail, _store, _temporary, auth = harness
    await _run_responses_turn(harness, "alpha@example.test", "resp-hist-parent", "<EMAIL_ADDRESS_1>")

    audits = []
    mapping_sizes = []
    orig_log = guardrail._log_gateway_audit

    def capture_audit(**kwargs):
        audits.append(kwargs)
        return orig_log(**kwargs)

    with patch.object(guardrail, "_log_gateway_audit", side_effect=capture_audit):
        with patch.object(guardrail_metrics.PII_MAPPING_SIZE, "observe", side_effect=mapping_sizes.append):
            captured, out, _ = await _run_responses_turn(
                harness,
                "Repeat alpha@example.test, alpha@example.test, alpha@example.test",
                "resp-hist-child",
                "<EMAIL_ADDRESS_1> / <EMAIL_ADDRESS_1>",
                previous="resp-hist-parent",
            )
    assert captured == "Repeat <EMAIL_ADDRESS_1>, <EMAIL_ADDRESS_1>, <EMAIL_ADDRESS_1>"
    assert out == "alpha@example.test / alpha@example.test"
    assert audits[-1]["redaction_count"] == 3
    assert audits[-1]["entity_counts"] == {"EMAIL_ADDRESS": 3}
    assert mapping_sizes == [1]

    # BLOCK mode semantics remain identical regardless of deduplicate_placeholders.
    for dedup_flag in (False, True):
        g_block = _dedup_guard(enabled=dedup_flag)
        g_block.pii_mode = "block"
        g_block._analyze_text = AsyncMock(
            side_effect=lambda text: [
                {"start": m.start(), "end": m.end(), "entity_type": "EMAIL_ADDRESS", "score": 1.0}
                for m in re.finditer(r"alpha@example\.test", text)
            ]
        )
        block_audits = []
        with patch.object(g_block, "_log_gateway_audit", side_effect=lambda **kw: block_audits.append(kw)):
            with pytest.raises(litellm.UnprocessableEntityError) as caught:
                await g_block.async_pre_call_hook(
                    AUTH,
                    None,
                    {"messages": [{"role": "user", "content": "alpha@example.test alpha@example.test alpha@example.test"}]},
                    "anthropic_messages",
                )
        assert caught.value.status_code == 422
        assert block_audits[-1]["policy_result"] == "pii_blocked"
        assert block_audits[-1]["entity_counts"] == {"EMAIL_ADDRESS": 3}
        assert block_audits[-1].get("redaction_count", 0) == 0
