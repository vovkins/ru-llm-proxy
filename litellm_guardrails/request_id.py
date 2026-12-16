"""Own correlation before auth, file rejection and cancellation processing."""

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from ru_llm_logging import emit, request_id

CALL_ID = b"x-litellm-call-id"
PUBLIC_ID = b"x-ru-llm-proxy-request-id"
RESERVED = {CALL_ID, PUBLIC_ID, b"x-ru-llm-request-id"}
logger = logging.getLogger(__name__)


@dataclass
class Lifecycle:
    status: int | None = None
    complete: bool = False
    stream: bool = False
    failure: str | None = None
    attempts: int = 0

    def outcome(self) -> str:
        if self.failure:
            return self.failure
        if not self.complete:
            return "incomplete"
        if self.status in (401, 403) and not self.attempts:
            return "auth_error"
        if self.status is not None and self.status >= 400 and self.attempts:
            return "upstream_failure"
        if self.status is None or self.status >= 400:
            return "http_error"
        return "success"


# Child ASGI tasks inherit a reference, so failures after response.start remain visible.
_lifecycle: ContextVar[Lifecycle | None] = ContextVar("ru_llm_lifecycle", default=None)


def mark_failure(reason: str) -> None:
    state = _lifecycle.get()
    if state is not None and not state.failure:
        state.failure = reason


def deployment_attempt() -> None:
    state = _lifecycle.get()
    if state is not None:
        state.attempts += 1
        emit(logger, logging.DEBUG, "gateway_deployment_attempt", attempt=state.attempts)


class RequestIdMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        uid = str(uuid4())
        started = time.monotonic_ns()
        state = Lifecycle()
        encoded = uid.encode("ascii")
        headers = [(k, v) for k, v in scope.get("headers", ()) if k.lower() not in RESERVED]
        headers.append((CALL_ID, encoded))

        async def respond(message: dict) -> None:
            if message["type"] == "http.response.start":
                state.status = message["status"]
                outgoing = [(k, v) for k, v in message.get("headers", ()) if k.lower() != PUBLIC_ID]
                state.stream = any(k.lower() == b"content-type" and v.startswith(b"text/event-stream")
                                   for k, v in outgoing)
                outgoing.append((PUBLIC_ID, encoded))
                message = {**message, "headers": outgoing}
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                state.complete = True

        async def watch_receive() -> dict:
            message = await receive()
            if message["type"] == "http.disconnect" and not state.complete:
                mark_failure("client_disconnected")
            return message

        token = request_id.set(uid)
        lifecycle_token = _lifecycle.set(state)
        try:
            await self.app({**scope, "headers": headers}, watch_receive, respond)
        except asyncio.CancelledError:
            mark_failure("cancelled")
            raise
        except Exception:
            mark_failure("internal_error")
            if state.status is None:
                # Starlette's outer ServerErrorMiddleware would otherwise send
                # an uncorrelated 500 after our context had been reset.
                await respond({"type": "http.response.start", "status": 500,
                               "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await respond({"type": "http.response.body", "body": b"Internal Server Error"})
            raise
        finally:
            emit(logger, logging.INFO, "gateway_request_completed",
                 method=scope.get("method"), status_code=state.status, stream=state.stream,
                 deployment_attempts=state.attempts,
                 duration_ms=(time.monotonic_ns() - started) / 1_000_000, outcome=state.outcome())
            _lifecycle.reset(lifecycle_token)
            request_id.reset(token)
