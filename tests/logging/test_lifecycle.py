import asyncio
import json
import logging

import pytest

from litellm_guardrails.request_id import RequestIdMiddleware, deployment_attempt, mark_failure
from ru_llm_logging import StructuredFormatter, request_id


@pytest.mark.asyncio
@pytest.mark.parametrize("status, attempts, expected", [
    (401, 0, "auth_error"), (403, 0, "auth_error"), (401, 1, "upstream_failure"),
    (403, 2, "upstream_failure"), (503, 1, "upstream_failure"), (200, 2, "success"),
])
async def test_auth_and_retry_outcomes(caplog, status, attempts, expected):
    async def app(scope, receive, send):
        for _ in range(attempts):
            deployment_attempt()
        await send({"type": "http.response.start", "status": status})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        pass

    with caplog.at_level(logging.INFO):
        await RequestIdMiddleware(app)({"type": "http", "method": "POST"}, None, send)
    completion, = [r.msg for r in caplog.records if getattr(r.msg, "action", "") == "gateway_request_completed"]
    assert completion.fields["outcome"] == expected
    assert completion.fields["deployment_attempts"] == attempts


@pytest.mark.asyncio
async def test_unhandled_failure_returns_one_correlated_500(caplog):
    sent = []

    async def app(scope, receive, send):
        raise RuntimeError("PRIVATE")

    async def send(message):
        sent.append(message)

    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        await RequestIdMiddleware(app)({"type": "http", "method": "GET"}, None, send)
    assert sent[0]["status"] == 500
    assert dict(sent[0]["headers"])[b"x-ru-llm-proxy-request-id"]
    assert request_id.get() is None
    assert "PRIVATE" not in str(sent) + caplog.text


@pytest.mark.asyncio
async def test_parallel_sse_correlation_and_status(caplog):
    observed = {}
    formatter = StructuredFormatter("litellm")

    class Capture(logging.Handler):
        def emit(self, record):
            data = json.loads(formatter.format(record))
            assert data["request_id"] not in observed
            observed[data["request_id"]] = data

    async def run(fail):
        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            await asyncio.sleep(0)
            if fail:
                mark_failure("upstream_failure")
            await send({"type": "http.response.body", "body": b"PRIVATE"})

        async def send(message):
            sent.append(message)

        await RequestIdMiddleware(app)({"type": "http", "method": "POST"}, None, send)
        assert request_id.get() is None
        return dict(sent[0]["headers"])[b"x-ru-llm-proxy-request-id"].decode()

    log = logging.getLogger("litellm_guardrails.request_id")
    handler = Capture()
    log.addHandler(handler)
    try:
        with caplog.at_level(logging.INFO):
            first, second = await asyncio.gather(run(True), run(False))
    finally:
        log.removeHandler(handler)
    assert first != second and len(observed) == 2
    assert observed[first]["http"]["response"]["status_code"] == 200
    assert observed[first]["gateway"]["outcome"] == "upstream_failure"
    assert observed[second]["gateway"]["outcome"] == "success"
    assert "PRIVATE" not in str(observed)
