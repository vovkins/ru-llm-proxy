"""Test-only spend logging probe for the disposable guardrail UI stack.

Run this file as the LiteLLM entrypoint. It exposes only bounded, content-free
spend projections on the explicitly mapped test port; request/response content
is never returned by the control API.
"""

from __future__ import annotations

import asyncio
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import runpy
import threading
from typing import Any


PORT = 8765
MAX_EVENTS = 512
_LOCK = threading.Lock()
_RELEASE = threading.Event()
_WRITER_RELEASE = threading.Event()
_PENDING_WRITE: tuple | None = None
_STATE: dict[str, Any] = {
    "armed": False,
    "barrier_entered": False,
    "barrier_timed_out": False,
    "writer_armed": False,
    "writer_blocked": False,
    "writer_timed_out": False,
    "writer_call_ids": [],
    "events": [],
    "writes": [],
    "hook_entries": [],
    "insert_attempts": [],
}


def _metadata(row: Any) -> dict:
    value = row.get("metadata") if isinstance(row, dict) else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _event(row: dict) -> dict:
    metadata = _metadata(row)
    cards = metadata.get("guardrail_information")
    return {
        "request_id": row.get("request_id"),
        "litellm_call_id": metadata.get("litellm_call_id"),
        "status": row.get("status"),
        "spend": row.get("spend"),
        "prompt_tokens": row.get("prompt_tokens"),
        "completion_tokens": row.get("completion_tokens"),
        "total_tokens": row.get("total_tokens"),
        "startTime": str(row.get("startTime") or ""),
        "endTime": str(row.get("endTime") or ""),
        "accounting_delivery_id": row.get("accounting_delivery_id"),
        "has_charge": "accounting_payload" in row,
        "guardrail_information": copy.deepcopy(cards) if isinstance(cards, list) else [],
    }


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    raw = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path != "/state":
            _json_response(self, 404, {"error": "not_found"})
            return
        with _LOCK:
            payload = copy.deepcopy(_STATE)
        _json_response(self, 200, payload)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        global _PENDING_WRITE
        if self.path not in {"/arm", "/release", "/reset", "/trace-reset", "/writer-arm", "/writer-release"}:
            _json_response(self, 404, {"error": "not_found"})
            return
        with _LOCK:
            if self.path == "/trace-reset":
                _STATE["insert_attempts"] = []
            elif self.path == "/writer-arm":
                _WRITER_RELEASE.clear()
                _STATE["writer_armed"] = True
                _STATE["writer_blocked"] = False
                _STATE["writer_timed_out"] = False
                _STATE["writer_call_ids"] = []
            elif self.path == "/writer-release":
                _STATE["writer_armed"] = False
                _WRITER_RELEASE.set()
            else:
                if self.path in {"/arm", "/reset"}:
                    _PENDING_WRITE = None
                    _STATE["events"] = []
                    _STATE["barrier_entered"] = False
                    _STATE["barrier_timed_out"] = False
                    _RELEASE.clear()
                if self.path == "/arm":
                    _STATE["armed"] = True
                elif self.path == "/reset":
                    _STATE["armed"] = False
                else:
                    _STATE["armed"] = False
                    _RELEASE.set()
        _json_response(self, 200, {"ok": True})


def _append_bounded(name: str, value: Any) -> None:
    _STATE[name].append(value)
    del _STATE[name][:-MAX_EVENTS]


def _patch_guardrail_class(guardrail_class) -> None:
    if getattr(guardrail_class, "_spend_probe_installed", False):
        return
    original_write = guardrail_class._write_guardrail_information
    original_hook = guardrail_class.async_post_call_streaming_iterator_hook

    def observed_write(guardrail, data, mode, decision, started_wall, started_perf):
        global _PENDING_WRITE
        with _LOCK:
            _append_bounded("writes", [guardrail.guardrail_name, mode])
        should_defer = (
            guardrail.guardrail_name == "test-post-secondary" and mode == "post_call"
        )
        if should_defer:
            with _LOCK:
                should_defer = _STATE["armed"] is True
                if should_defer:
                    # Arm for exactly one execution. Keep the original arguments
                    # private: request objects must never reach the control API.
                    _STATE["armed"] = False
                    _PENDING_WRITE = (
                        guardrail, data, mode, decision, started_wall, started_perf,
                    )
                    return None
        return original_write(
            guardrail, data, mode, decision, started_wall, started_perf,
        )

    async def observed_hook(guardrail, user_api_key_dict, response, request_data):
        global _PENDING_WRITE
        with _LOCK:
            _append_bounded("hook_entries", guardrail.guardrail_name)
        try:
            async for item in original_hook(
                guardrail, user_api_key_dict, response, request_data,
            ):
                yield item
        finally:
            with _LOCK:
                pending = _PENDING_WRITE if guardrail.guardrail_name == "test-post-secondary" else None
                if pending is not None:
                    _PENDING_WRITE = None
                    _STATE["barrier_entered"] = True
            if pending is not None:
                # Do not block the event loop: an incorrectly early native
                # logging task must be observable while the final card is held.
                released = await asyncio.to_thread(_RELEASE.wait, 30)
                if not released:
                    with _LOCK:
                        _STATE["barrier_timed_out"] = True
                    raise RuntimeError("guardrail spend probe barrier timed out")
                original_write(*pending)

    guardrail_class._write_guardrail_information = observed_write
    guardrail_class.async_post_call_streaming_iterator_hook = observed_hook
    guardrail_class._spend_probe_installed = True


def _patch_writer() -> None:
    from litellm.repositories.table_repositories import SpendLogsRepository

    if getattr(SpendLogsRepository, "_spend_probe_installed", False):
        return
    # Trace native attempts inside the bounded retry adapter when installed.
    original_insert = getattr(
        SpendLogsRepository, "_ru_spend_retry_original", SpendLogsRepository.insert_with_deliveries,
    )

    async def observed_insert(repository, rows, *, write_spend_logs=True):
        from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler
        from litellm.proxy.utils import _is_transient_spend_log_write_error

        attempt = {"rows": [_event(row) for row in rows], "outcome": "started"}
        with _LOCK:
            _append_bounded("insert_attempts", attempt)
            should_block = bool(rows) and write_spend_logs and _STATE["writer_armed"]
            if should_block:
                _STATE["writer_armed"] = False
                _STATE["writer_blocked"] = True
                _STATE["writer_call_ids"] = sorted({
                    call_id for row in rows
                    if isinstance((call_id := _metadata(row).get("litellm_call_id")), str)
                })
        try:
            if should_block:
                # Delay the real INSERT without blocking LiteLLM's event loop or any
                # other Prisma operation. The control API exposes IDs, never content.
                released = await asyncio.to_thread(_WRITER_RELEASE.wait, 30)
                if not released:
                    with _LOCK:
                        _STATE["writer_timed_out"] = True
                    raise RuntimeError("spend writer probe barrier timed out")
            result = await original_insert(repository, rows, write_spend_logs=write_spend_logs)
        except Exception as error:
            # Error messages can contain row values. Expose only structured,
            # content-free diagnostics through this test-only control port.
            with _LOCK:
                attempt.update({
                    "outcome": "failed",
                    "error_type": type(error).__name__,
                    "prisma_code": getattr(error, "code", None),
                    "sqlstate": PrismaDBExceptionHandler.postgres_sqlstate(error),
                    "deadlock": PrismaDBExceptionHandler.is_deadlock_error(error),
                    "rejected_row": PrismaDBExceptionHandler.is_rejected_row_error(error),
                    "transient": _is_transient_spend_log_write_error(error),
                })
            raise
        else:
            with _LOCK:
                attempt["outcome"] = "succeeded"
            return result
        finally:
            with _LOCK:
                _STATE["writer_blocked"] = False

    if hasattr(SpendLogsRepository, "_ru_spend_retry_original"):
        SpendLogsRepository._ru_spend_retry_original = observed_insert
    else:
        SpendLogsRepository.insert_with_deliveries = observed_insert
    SpendLogsRepository._spend_probe_installed = True


def _patch_enqueue() -> None:
    from litellm.proxy import utils as proxy_utils

    original_enqueue = proxy_utils.enqueue_spend_logs

    async def observed_enqueue(prisma_client, logs, *args, **kwargs):
        events = [_event(row) for row in logs]
        with _LOCK:
            _STATE["events"].extend(events)
            del _STATE["events"][:-MAX_EVENTS]
        return await original_enqueue(prisma_client, logs, *args, **kwargs)

    proxy_utils.enqueue_spend_logs = observed_enqueue


def install() -> None:
    from litellm.proxy.guardrails import guardrail_registry

    _patch_writer()
    _patch_enqueue()
    original_loader = guardrail_registry.get_instance_fn

    def observed_loader(value, *args, **kwargs):
        loaded = original_loader(value, *args, **kwargs)
        if getattr(loaded, "__name__", None) == "RuPIIGuardrail":
            _patch_guardrail_class(loaded)
        return loaded

    # The registry imported this helper by value. Patching only its original
    # module would miss the config loader, which also executes our module from
    # a file and therefore creates a distinct RuPIIGuardrail class object.
    guardrail_registry.get_instance_fn = observed_loader
    server = ThreadingHTTPServer(("0.0.0.0", PORT), ControlHandler)
    thread = threading.Thread(target=server.serve_forever, name="spend-probe", daemon=True)
    thread.start()


if __name__ == "__main__":
    from litellm_guardrails import spend_writer

    native_writer_install = spend_writer.install_spend_writer_retry

    def install_writer_then_observe_queue() -> None:
        native_writer_install()
        # The server entrypoint runs after this probe's initial install. Keep
        # the observation wrapper outermost when the native adapter is added.
        _patch_enqueue()

    spend_writer.install_spend_writer_retry = install_writer_then_observe_queue
    install()
    runpy.run_module("litellm_guardrails.server", run_name="__main__")
