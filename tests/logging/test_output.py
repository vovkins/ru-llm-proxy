"""Verify framing across independent Linux writer descriptors."""

import json
import os
import subprocess
import sys

import pytest

from ru_llm_logging.runtime import Output


@pytest.mark.parametrize("workers", [1, 2, 4])
@pytest.mark.parametrize("destination", ["file", "pipe"])
def test_concurrent_records_survive_short_writes(tmp_path, workers, destination):
    script = tmp_path / "writers.py"
    script.write_text("""
import json, os, subprocess, sys
from ru_llm_logging.runtime import analyzer_output

handler = analyzer_output()
children = []
if len(sys.argv) == 2:
    children = [subprocess.Popen([sys.executable, __file__, 'child', str(n)])
                for n in range(1, int(sys.argv[1]) + 1)]
    worker = 0
else:
    worker = int(sys.argv[2])

write = os.write
os.write = lambda fd, data: write(fd, data[:997])
for n in range(24):
    row = {'worker': worker, 'n': n, 'payload': str(worker) * (16384 if n % 2 else 32)}
    handler.pending.put_nowait((json.dumps(row) + '\\n').encode())
for child in children:
    assert child.wait(timeout=15) == 0
handler.stop()
assert not handler.dropped
""")
    target = tmp_path / "events.ndjson"
    with target.open("wb") as stream:
        result = subprocess.run(
            [sys.executable, str(script), str(workers)], check=True, timeout=30,
            stdout=stream if destination == "file" else subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": os.getcwd()},
        )
    assert not result.stderr
    data = target.read_bytes() if destination == "file" else result.stdout
    rows = list(map(json.loads, data.splitlines()))
    assert sorted((r["worker"], r["n"]) for r in rows) == [
        (worker, n) for worker in range(workers + 1) for n in range(24)
    ]
    for row in rows:
        assert row["payload"] == str(row["worker"]) * (16384 if row["n"] % 2 else 32)


def test_write_without_progress_does_not_hang(monkeypatch):
    handler = Output("test", -1)
    monkeypatch.setattr(os, "write", lambda *_: 0)
    handler.pending.put_nowait(b"{}\n")
    handler.stop()
    assert handler.losses["write"] == 1
    assert not handler.worker.is_alive()


def test_missing_parent_descriptor_fails_closed():
    result = subprocess.run(
        [sys.executable, "-c", "from ru_llm_logging.runtime import prepare_proxy; prepare_proxy()"],
        env={**os.environ, "_RU_LLM_SUPERVISOR_LOG_FD": f"{os.getpid()}:999999"},
        capture_output=True, timeout=5, check=False,
    )
    assert result.returncode != 0
    assert not result.stdout and not result.stderr
