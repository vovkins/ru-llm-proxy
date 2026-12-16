import json
import logging
from uuid import uuid4

import pytest

from ru_llm_logging import Event, Settings, StructuredFormatter, request_id


def record(message, level=logging.INFO):
    return logging.LogRecord("test", level, "", 0, message, (), None)


def test_context_beats_client_fields_and_no_implicit_extra():
    uid = str(uuid4())
    token = request_id.set(uid)
    try:
        row = record(
            Event(
                "gateway_guardrail_audit",
                {
                    "request_id": str(uuid4()),
                    "model": "USER_INPUT",
                    "message": "USER_INPUT",
                    "latency_ms": 1.23,
                    "status": "blocked",
                    "entity_counts": {"USER_INPUT": 1},
                },
            )
        )
        row.color_message = "\x1b[31mUSER_INPUT"
        line = StructuredFormatter("litellm").format(row)
        data = json.loads(line)
        assert data["request_id"] == uid
        assert data["event"]["duration"] == 1230000
        assert data["guardrail"]["entity_counts"] == {"PII": 1}
        assert "USER_INPUT" not in line
    finally:
        request_id.reset(token)


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_opaque_external_messages(fmt):
    formatter = StructuredFormatter("litellm", Settings(format=fmt))
    for msg in ("IP 192.0.2.1\nПДн", '{"event":"PII"}', "\x1b[31msecret", object()):
        line = formatter.format(record(msg))
        assert len(line.splitlines()) == 1
        assert "application_log" in line
        assert all(
            value not in line
            for value in ("192.0", "ПДн", "PII", "secret", "object at")
        )


def test_limit_and_mandatory_fields():
    uid = str(uuid4())
    fields = dict.fromkeys(
        [
            "message_count",
            "input_tokens",
            "masked_count",
            "input_item_count",
            "mapping_size",
            "mapping_ttl_seconds",
            "attachment_count",
            "text_target_count",
            "text_character_count",
        ],
        123456789,
    )
    fields.update(request_id=uid, prompt="я🌎" * 1000)
    formatter = StructuredFormatter("presidio-analyzer", Settings(limit=512))
    line = formatter.format(record(Event("presidio_analyzer_request", fields)))
    assert len(line.encode()) <= 512
    assert json.loads(line)["truncated"] is True
    assert json.loads(line)["request_id"] == uid


def test_audit_has_separate_level(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    audit = record(Event("gateway_guardrail_audit", {}))
    formatter = StructuredFormatter("litellm")
    assert formatter.enabled(audit)
    assert not formatter.enabled(record("info"))
    monkeypatch.setenv("AUDIT_LOG_ENABLED", "false")
    assert not StructuredFormatter("litellm").enabled(audit)
