"""Use separate interpreters: prometheus_client chooses its backend on import."""

import json
import os
import subprocess
import sys

from prometheus_client import CollectorRegistry, multiprocess


def test_worker_replacement_keeps_counters_but_not_stale_capacity(tmp_path):
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
    labels = {"service": "litellm"}
    worker = """
import logging
from ru_llm_logging.runtime import Output
from ru_llm_logging.metrics import register_metrics
handler = Output("litellm", -1)
register_metrics(handler)
handler.handle(logging.LogRecord("test", logging.ERROR, "", 0, "test", (), None))
handler.stop()
assert handler.losses["write"] == 1
print("ready", flush=True)
input()
"""
    for generation in (1, 2):
        with subprocess.Popen(
            [sys.executable, "-c", worker], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, env=env,
        ) as child:
            try:
                assert child.stdout.readline().strip() == "ready"
                assert registry.get_sample_value("ru_llm_logging_queue_capacity", labels) == 512
            finally:
                child.communicate("\n", timeout=10)
            assert child.returncode == 0
        assert registry.get_sample_value("ru_llm_logging_queue_capacity", labels) == 0
        assert registry.get_sample_value(
            "ru_llm_logging_dropped_total", {**labels, "reason": "write"}
        ) == generation
        # Equivalent to LiteLLM's dead worker sweep at replacement startup.
        multiprocess.mark_process_dead(child.pid, path=str(tmp_path))
        assert registry.get_sample_value("ru_llm_logging_queue_capacity", labels) is None


def test_optional_metrics_dependency_and_repeated_configuration():
    result = subprocess.run(
        [sys.executable, "-S", "-c", """
from ru_llm_logging.runtime import analyzer_output
from ru_llm_logging import emit
import logging
assert analyzer_output() is analyzer_output()
emit(logging.getLogger(), logging.ERROR, 'application_error')
"""],
        env={**os.environ, "LOG_FORMAT": "json", "LOG_LEVEL": "INFO"},
        capture_output=True, check=True, timeout=10,
    )
    assert json.loads(result.stdout)["event"]["action"] == "application_error"
    assert not result.stderr
