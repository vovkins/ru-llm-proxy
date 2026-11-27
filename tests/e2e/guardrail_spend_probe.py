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
_PENDING_WRITE: tuple | None = None
_STATE: dict[str, Any] = {
    "armed": False,
    "barrier_entered": False,
    "barrier_timed_out": False,
    "events": [],
    "writes": [],
    "hook_entries": [],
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
        if self.path not in {"/arm", "/release", "/reset"}:
            _json_response(self, 404, {"error": "not_found"})
            return
        with _LOCK:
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


def install() -> None:
    from litellm.proxy import utils as proxy_utils
    from litellm.proxy.guardrails import guardrail_registry

    original_enqueue = proxy_utils.enqueue_spend_logs

    async def observed_enqueue(prisma_client, logs, *args, **kwargs):
        events = [_event(row) for row in logs]
        with _LOCK:
            _STATE["events"].extend(events)
            del _STATE["events"][:-MAX_EVENTS]
        return await original_enqueue(prisma_client, logs, *args, **kwargs)

    proxy_utils.enqueue_spend_logs = observed_enqueue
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
    install()
    runpy.run_module("litellm_guardrails.server", run_name="__main__")
