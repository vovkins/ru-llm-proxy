"""Own correlation before auth, file rejection and cancellation processing."""

from typing import Any
from uuid import uuid4

from ru_llm_logging import request_id

CALL_ID = b"x-litellm-call-id"
PUBLIC_ID = b"x-ru-llm-proxy-request-id"
RESERVED = {CALL_ID, PUBLIC_ID, b"x-ru-llm-request-id"}


class RequestIdMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        uid = str(uuid4())
        encoded = uid.encode("ascii")
        headers = [(k, v) for k, v in scope.get("headers", ()) if k.lower() not in RESERVED]
        headers.append((CALL_ID, encoded))

        async def respond(message: dict) -> None:
            if message["type"] == "http.response.start":
                outgoing = [(k, v) for k, v in message.get("headers", ()) if k.lower() != PUBLIC_ID]
                outgoing.append((PUBLIC_ID, encoded))
                message = {**message, "headers": outgoing}
            await send(message)

        token = request_id.set(uid)
        try:
            await self.app({**scope, "headers": headers}, receive, respond)
        finally:
            request_id.reset(token)
