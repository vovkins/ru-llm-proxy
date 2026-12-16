"""Install a single output path for controlled Python service processes."""

import atexit
import logging
import multiprocessing
import os
from queue import Full, Queue
import threading
import sys

from .events import Event, StructuredFormatter


class Output(logging.Handler):
    """Serialize in the caller's context; never wait for the pipe reader."""

    def __init__(self, service: str, fd: int = 1) -> None:
        super().__init__()
        self.encoder = StructuredFormatter(service)
        self.fd = fd
        self.pending: Queue[bytes | None] = Queue(maxsize=512)
        self.dropped = 0
        self.start_failed = False
        self.worker = threading.Thread(target=self._write, daemon=True)
        self.worker.start()
        atexit.register(self.stop)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not isinstance(record.msg, Event):
                # Never reparse vendor messages: they can contain user-controlled JSON.
                if record.name == "uvicorn.access":
                    return
                origin = {
                    "uvicorn.error": "asgi",
                    "LiteLLM": "litellm",
                    "LiteLLM Router": "router",
                    "LiteLLM Proxy": "proxy",
                }.get(record.name, "application")
                action = origin + ("_error" if record.levelno >= logging.ERROR else "_log")
                if record.name == "uvicorn.error" and isinstance(record.msg, str):
                    action = {
                        "Application startup complete.": "application_ready",
                        "Application startup failed. Exiting.": "application_start_failed",
                        "Application shutdown complete.": "application_stopped",
                    }.get(record.msg, action)
                fields = {}
                if record.exc_info and record.exc_info[0]:
                    fields["error_type"] = record.exc_info[0].__name__
                record = logging.makeLogRecord({**record.__dict__, "msg": Event(action, fields)})
            if self.encoder.enabled(record):
                if isinstance(record.msg, Event) and record.msg.action == "application_start_failed":
                    if self.start_failed:
                        return
                    self.start_failed = True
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


def proxy_output() -> Output:
    """Factory shared by the entry point and Uvicorn's dictConfig."""
    if _output is None:
        return install("litellm")
    return _output


def isolate_output(handler: Output) -> None:
    """Keep only the structured writer connected to the container's log pipe."""
    if handler.fd == 1:
        handler.fd = os.dup(1)
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)


def prepare_proxy() -> None:
    """Before LiteLLM imports: direct Python writes bypass redaction, so isolate them."""
    handler = install("litellm")
    settings = handler.encoder.settings
    os.environ.update(
        JSON_LOGS="false",  # --log_config owns formatting; avoid a second JSON handler
        LITELLM_LOG=logging.getLevelName(settings.level),
        LITELLM_SUPPRESS_STARTUP_OUTPUT="true",
        LITELLM_DISABLE_REDACT_SECRETS="false",
    )
    # Spawned workers inherit only stdio. Keep the supervisor's fd until
    # spawn, then isolate Prisma and other subprocesses in each worker.
    if multiprocessing.parent_process() is not None or not any(
        arg.startswith("--num_workers") for arg in sys.argv
    ):
        isolate_output(handler)
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    handler.handle(logging.LogRecord("proxy", logging.INFO, "", 0, Event("application_starting", {}), (), None))


def analyzer_output() -> Output:
    """Uvicorn configures the parent and each spawned worker separately."""
    handler = install("presidio-analyzer")
    if multiprocessing.parent_process() is not None or os.getenv("PRESIDIO_ANALYZER_WORKERS", "1") == "1":
        isolate_output(handler)
        sys.excepthook = lambda *_: handler.handle(logging.LogRecord(
            "analyzer", logging.CRITICAL, "", 0, Event("application_start_failed", {}), (), None,
        ))
    return handler
