"""Register our public ASGI middleware, then run the unmodified LiteLLM CLI."""

if __name__ in {"__main__", "__mp_main__"}:
    from litellm.proxy.proxy_server import app
    from ru_llm_logging.runtime import install

    install("litellm")

    from litellm_guardrails.attachment_policy import RejectFileUploadsMiddleware
    from litellm_guardrails.request_cancellation import RequestCancellationMiddleware
    from litellm_guardrails.request_id import RequestIdMiddleware

    # Spawned Uvicorn workers also import the main module before loading app.
    app.add_middleware(RequestCancellationMiddleware)
    app.add_middleware(RejectFileUploadsMiddleware)
    app.add_middleware(RequestIdMiddleware)

if __name__ == "__main__":
    from litellm import run_server

    run_server()
