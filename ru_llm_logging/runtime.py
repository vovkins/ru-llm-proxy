"""Install a single output path for controlled Python service processes."""

import atexit
import logging
import os
from queue import Full, Queue
import threading

from .events import StructuredFormatter


class Output(logging.Handler):
    """Serialize in the caller's context; never wait for the pipe reader."""

    def __init__(self, service: str, fd: int = 1) -> None:
        super().__init__()
        self.encoder = StructuredFormatter(service)
        self.fd = fd
        self.pending: Queue[bytes | None] = Queue(maxsize=512)
        self.dropped = 0
        self.worker = threading.Thread(target=self._write, daemon=True)
        self.worker.start()
        atexit.register(self.stop)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.encoder.enabled(record):
                line = self.encoder.format(record)
                self.pending.put_nowait((line + "\n").encode())
        except Exception:  # noqa: BLE001 - never emit logging diagnostics recursively
            self.dropped += 1

    def _write(self) -> None:
        while (line := self.pending.get()) is not None:
            try:
                rest = memoryview(line)
                while rest:
                    rest = rest[os.write(self.fd, rest):]
            except OSError:
                self.dropped += 1

    def stop(self) -> None:
        try:
            self.pending.put(None, timeout=0.25)
        except Full:
            return
        self.worker.join(timeout=1)


_output: Output | None = None


def install(service: str) -> Output:
    """Install only inside a dedicated service entrypoint, never on import."""
    global _output
    if _output is None:
        _output = Output(service)
    root = logging.getLogger()
    root.handlers[:] = [_output]
    root.setLevel(_output.encoder.settings.level)
    for name in ("litellm_guardrails", "ru_llm_events", "analyzer_server", "ner"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        logger.handlers.clear()
        logger.propagate = True
    return _output
