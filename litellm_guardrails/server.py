"""Register our public ASGI middleware, then run the unmodified LiteLLM CLI."""

import os
from contextlib import nullcontext

_nolim = os.environ.get("OPENAI_NOLIM_ENABLED", "false").lower() == "true"

if __name__ in {"__main__", "__mp_main__"}:
    from litellm.proxy.proxy_server import app

    from litellm_guardrails.attachment_policy import RejectFileUploadsMiddleware
    from litellm_guardrails.request_cancellation import RequestCancellationMiddleware
    from litellm_guardrails.session_affinity import SessionMiddleware

    # Spawned Uvicorn workers also import the main module before loading app.
    app.add_middleware(RequestCancellationMiddleware)
    app.add_middleware(RejectFileUploadsMiddleware)
    app.add_middleware(SessionMiddleware, nolim_enabled=_nolim)
    if _nolim:
        from litellm_guardrails.nolim_sync import NolimLifespan

        app.add_middleware(NolimLifespan)

if __name__ == "__main__":
    from litellm import run_server

    from litellm_guardrails.nolim_config import cli_config

    with cli_config() if _nolim else nullcontext():
        run_server()
