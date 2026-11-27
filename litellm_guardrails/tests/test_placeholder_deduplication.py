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
