import json
import logging
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from ru_llm_logging import Event, Settings, StructuredFormatter, emit
from ru_llm_logging.events import LEVELS
from ru_llm_logging.runtime import Output


def test_native_subprocess_cannot_bypass_proxy_output():
    result = subprocess.run(
        [sys.executable, "-c", """
from ru_llm_logging.runtime import prepare_proxy
import subprocess, sys
prepare_proxy()
subprocess.run([sys.executable, '-c', 'import os; os.write(1,b"PRIVATE"); os.write(2,b"PRIVATE")'])
"""], capture_output=True, check=True, timeout=10,
        env={**os.environ, "LOG_FORMAT": "json", "LOG_LEVEL": "INFO"},
    )
    assert not result.stderr
    assert json.loads(result.stdout)["event"]["action"] == "application_starting"


@pytest.mark.parametrize("level", LEVELS.values())
@pytest.mark.parametrize("fmt", ["json", "text"])
def test_untrusted_fields_never_reach_output(fmt, level):
    marker = "PRIVATE_ПДн_\n\x1b[31m123"
    fields = dict.fromkeys(
        "message model prompt response mapping user_id key_alias key_hash team_id api_key "
        "cookie query user_agent encrypted_content metadata attachment provider_error".split(),
        marker,
    )
    fields.update(rules=[marker], entity_counts={marker: 1}, reason=marker)
    encoder = StructuredFormatter("litellm", Settings(format=fmt, level=level))
    try:
        raise ValueError(marker)
    except ValueError:
        exc = sys.exc_info()
    for msg in (Event("gateway_guardrail_audit", fields), marker, {"message": marker}):
        record = logging.LogRecord("example", level, "", 0, msg, (), exc)
        line = encoder.format(record)
        assert "PRIVATE" not in line and len(line.splitlines()) == 1
        if fmt == "json":
            assert json.loads(line)["log"]["level"] == logging.getLevelName(level)


def test_audit_survives_error_threshold_and_real_stream(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    read, write = os.pipe()
    handler = Output("litellm", write)
    logger = logging.Logger("probe", logging.DEBUG)
    logger.addHandler(handler)
    uid = str(uuid4())
    try:
        emit(logger, logging.INFO, "gateway_guardrail_audit", request_id=uid, status="blocked")
        emit(logger, logging.INFO, "ordinary_event")
    finally:
        handler.stop()
        os.close(write)
    with os.fdopen(read) as reader:
        event = json.load(reader)
    assert event["request_id"] == uid
    assert event["guardrail"]["status"] == "blocked"


def test_sink_failure_does_not_escape():
    handler = Output("litellm", -1)
    logger = logging.Logger("probe")
    logger.addHandler(handler)
    emit(logger, logging.ERROR, "gateway_guardrail_audit")
    handler.stop()
    assert handler.dropped == 1
