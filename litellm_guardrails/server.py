"""Register our public ASGI middleware, then run the unmodified LiteLLM CLI."""

import logging
import sys
from pathlib import Path

from ru_llm_logging import Event
from ru_llm_logging.runtime import prepare_proxy, proxy_output


def startup_failed() -> None:
    proxy_output().handle(logging.LogRecord(
        "proxy", logging.CRITICAL, "", 0, Event("application_start_failed", {}), (), None,
    ))


if __name__ in {"__main__", "__mp_main__"}:
    prepare_proxy()
    try:
        from litellm.proxy.proxy_server import app
    except Exception:
        startup_failed()
        raise

    from litellm_guardrails.attachment_policy import RejectFileUploadsMiddleware
    from litellm_guardrails.request_cancellation import RequestCancellationMiddleware
    from litellm_guardrails.request_id import RequestIdMiddleware

    # Spawned Uvicorn workers also import the main module before loading app.
    app.add_middleware(RequestCancellationMiddleware)
    app.add_middleware(RejectFileUploadsMiddleware)
    app.add_middleware(RequestIdMiddleware)

if __name__ == "__main__":
    from litellm import run_server

    sys.argv = [*sys.argv, "--log_config", str(Path(__file__).with_name("logging.json"))]
    try:
        run_server()
    except (Exception, SystemExit) as exc:
        if not isinstance(exc, SystemExit) or exc.code:
            startup_failed()
        raise
