"""Normalize vendor processes with no configurable safe output handler."""

import json
import logging
import os
import signal
import subprocess
import sys
from typing import Any

from .events import LEVELS, emit
from .runtime import install


def classify(line: bytes) -> tuple[int, str, dict[str, Any]]:
    """Keep only fixed severity, numeric status and validated IDs, never free text."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        level = data.get("level")
        severity = LEVELS.get(level, logging.INFO) if isinstance(level, str) else logging.INFO
        action = "http_access" if data.get("type") == "access" else "vendor_log"
        return severity, action, {"status_code": data.get("status"), "request_id": data.get("request_id")}
    # Triton's native severity prefix, or unstructured migration diagnostics.
    level = {b"W": logging.WARNING, b"E": logging.ERROR, b"F": logging.CRITICAL}.get(line[:1], logging.INFO)
    return level, "vendor_log", {}


def main(service: str, command: list[str]) -> int:
    """Keep the original entrypoint and exit status; forward container signals."""
    install(service)
    logger = logging.getLogger("ru_llm_events")
    emit(logger, logging.INFO, "application_starting")
    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    except OSError:
        emit(logger, logging.CRITICAL, "application_start_failed")
        return 1

    def forward(signum: int, frame: Any) -> None:
        try:
            os.killpg(child.pid, signum)
        except ProcessLookupError:
            pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)
    assert child.stdout is not None
    with child.stdout as stream:
        while line := stream.readline(65536):
            level, action, fields = classify(line)
            while line and not line.endswith(b"\n"):
                line = stream.readline(65536)
            emit(logger, level, action, **fields)
    code = child.wait()
    emit(logger, logging.ERROR if code else logging.INFO, "application_exited")
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
