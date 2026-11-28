"""Register our public ASGI middleware, then run the unmodified LiteLLM CLI."""

if __name__ in {"__main__", "__mp_main__"}:
    from litellm_guardrails.spend_writer import install_spend_writer_retry

    install_spend_writer_retry()

    from litellm.proxy.proxy_server import app

    from litellm_guardrails.attachment_policy import RejectFileUploadsMiddleware
    from litellm_guardrails.request_cancellation import RequestCancellationMiddleware

    # Spawned Uvicorn workers also import the main module before loading app.
    app.add_middleware(RequestCancellationMiddleware)
    app.add_middleware(RejectFileUploadsMiddleware)

if __name__ == "__main__":
    from litellm import run_server

    run_server()
