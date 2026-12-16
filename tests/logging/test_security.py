import json
import logging
import os
import subprocess
import sys
import threading
from uuid import uuid4

import pytest

from ru_llm_logging import Event, Settings, StructuredFormatter, emit
from ru_llm_logging.events import LEVELS
from ru_llm_logging.runtime import Output


@pytest.mark.parametrize("args", [[], ["--num_workers", "1"], ["--num_workers=1"], ["--num_workers", "2"]])
def test_native_subprocess_cannot_bypass_proxy_output(args):
    result = subprocess.run(
        [sys.executable, "-c", """
from ru_llm_logging.runtime import prepare_proxy
import subprocess, sys
prepare_proxy()
subprocess.run([sys.executable, '-c', 'import os; os.write(1,b"PRIVATE"); os.write(2,b"PRIVATE")'])
""", *args], capture_output=True, check=True, timeout=10,
        env={**os.environ, "LOG_FORMAT": "json", "LOG_LEVEL": "INFO"},
    )
    assert not result.stderr
    assert json.loads(result.stdout)["event"]["action"] == "application_starting"


@pytest.mark.parametrize("service", ["litellm", "presidio-analyzer"])
def test_spawned_workers_keep_private_writer(tmp_path, service):
    script = tmp_path / "workers.py"
    script.write_text("""
import logging, multiprocessing, os, sys
from ru_llm_logging.runtime import analyzer_output, prepare_proxy
from ru_llm_logging import emit

def setup():
    if sys.argv[1] == "litellm":
        prepare_proxy()
    else:
        analyzer_output()
    os.write(1, b'PRIVATE')
    os.write(2, b'PRIVATE')

def worker():
    setup()
    emit(logging.getLogger(), logging.INFO, 'application_ready')

if __name__ == '__main__':
    setup()
    children = [multiprocessing.get_context('spawn').Process(target=worker) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join()
        assert child.exitcode == 0
""")
    result = subprocess.run(
        [sys.executable, str(script), service, "--num_workers", "2"], timeout=15,
        env={**os.environ, "PYTHONPATH": os.getcwd(), "PRESIDIO_ANALYZER_WORKERS": "2",
             "LOG_FORMAT": "json", "LOG_LEVEL": "INFO"}, capture_output=True, check=True,
    )
    assert not result.stderr
    events = list(map(json.loads, result.stdout.splitlines()))
    assert sum(row["event"]["action"] == "application_ready" for row in events) == 2
    assert all(row["service"]["name"] == service for row in events)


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
    assert handler.losses["write"] == 1


def test_loss_metrics_are_available_during_backpressure(monkeypatch):
    import prometheus_client as prom

    from ru_llm_logging.metrics import register_metrics

    registry = prom.CollectorRegistry()
    monkeypatch.setattr(prom, "REGISTRY", registry)
    started, release = threading.Event(), threading.Event()
    original_write = os.write

    def blocked_write(fd, data):
        if fd != -1:
            return original_write(fd, data)
        started.set()
        release.wait(timeout=5)
        return len(data)

    monkeypatch.setattr(os, "write", blocked_write)
    handler = Output("litellm", -1)
    register_metrics(handler)
    record = logging.LogRecord("probe", logging.ERROR, "", 0, Event("probe", {}), (), None)
    try:
        handler.handle(record)
        assert started.wait(timeout=2)
        for _ in range(handler.pending.maxsize + 1):
            handler.handle(record)
        monkeypatch.setattr(handler.encoder, "format", lambda _: 1 / 0)
        handler.handle(record)
        labels = {"service": "litellm"}
        for reason in ("queue_full", "serialization"):
            assert registry.get_sample_value("ru_llm_logging_dropped_total", {**labels, "reason": reason}) == 1
        for field in ("size", "capacity"):
            assert registry.get_sample_value("ru_llm_logging_queue_" + field, labels) == handler.pending.maxsize
    finally:
        release.set()
        handler.stop()
    assert not handler.worker.is_alive()
