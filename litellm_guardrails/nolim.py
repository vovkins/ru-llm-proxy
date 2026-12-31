"""OpenAI-compatible pool: server-owned slots, independent of worker credential caches."""

import hashlib
import hmac
import json
import os
import random
import re
import time
from collections.abc import Mapping

import httpx
import litellm
from litellm.integrations.custom_logger import CustomLogger
from litellm_guardrails.metrics import NOLIM_ROUTING, NOLIM_SELECTION
from litellm_guardrails.session_affinity import current, reserve_candidates, valid_route
from litellm_guardrails.nolim_config import origin, valid_base
from litellm_guardrails.nolim_policy import (
    Budget, backoff_keys, estimated_tokens, exhausted, policy, retry_delay, unavailable_routes,
)
from litellm_guardrails.responses_state import ResponsesStateError, missing_state, unavailable_state


SLOT = re.compile(r"nolim-[0-9]{3,}")
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,191}")
CATALOG_LIMIT = 2 * 1024 * 1024
LIMIT_FIELDS = ("max_tokens", "max_input_tokens", "max_output_tokens")
ENDPOINTS = {"/v1/chat/completions", "/v1/responses", "/v1/images/generations"}


def _registry():
    from litellm.proxy.db.routing_prisma_wrapper import WriterPinnedClient
    from litellm.proxy.proxy_server import prisma_client
    from litellm.repositories.credentials_repository import CredentialsRepository

    return CredentialsRepository(WriterPinnedClient(prisma_client.db))


def _unavailable():
    return litellm.ServiceUnavailableError(
        message="nolim_credentials_unavailable", model="nolim", llm_provider="openai"
    )


def _slot(info, params):
    deployment = str((info or {}).get("id", ""))
    name = params.get("litellm_credential_name") or ""
    if not (deployment.startswith("nolim-") or str(name).startswith("nolim-")):
        return None
    if (not isinstance(name, str) or not SLOT.fullmatch(name)
            or not deployment.startswith(name + "-")):
        raise _unavailable()
    return name


def _credential_key(row):
    from litellm.proxy.common_utils.encrypt_decrypt_utils import decrypt_value_helper

    if row is None:
        return None
    provider = (row.credential_info or {}).get("custom_llm_provider", "")
    values = row.credential_values
    if provider.lower() != "openai" or set(values) != {"api_key"}:
        return None
    key = decrypt_value_helper(value=values["api_key"], key="api_key")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        return None
    if key.startswith(("os.environ/", "oidc/")):
        return None
    return key


def revision(row):
    # Metadata-only PATCH changes updated_at too. Bind history to this row and
    # its encrypted envelope; never use a public hash of a provider key.
    envelope = json.dumps([row.credential_id, row.credential_values], sort_keys=True)
    return hmac.new(os.environ["LITELLM_SALT_KEY"].encode(),
                    b"nolim-credential-v1:" + envelope.encode(), hashlib.sha256).hexdigest()


async def active_key(name, expected=None):
    # The usual LiteLLM hydrator falls back to the local cache even on a DB miss.
    if not SLOT.fullmatch(name):
        raise _unavailable()
    try:
        # find_by_name() projects to CredentialItem and drops id/updated_at.
        row = await _registry().table.find_unique(where={"credential_name": name})
        key = _credential_key(row) if expected is None or (row and revision(row) == expected) else None
        session = current.get()
        if key and expected and session and session.pool:
            session.pool.latest = policy(row.credential_info, session.model)
    except Exception:
        key = None
    if not key:
        raise _unavailable()
    return key


async def _revoked(route):
    if not valid_route(route):
        raise missing_state()
    name, expected, provider = route.split(":")
    if provider != origin():
        return True
    try:
        row = await _registry().table.find_unique(where={"credential_name": name})
        return not row or revision(row) != expected
    except Exception:
        raise unavailable_state() from None


async def check_history_route(route):
    if await _revoked(route):
        raise missing_state()


async def reserve_session(session):
    """Refresh a lagging candidate list before the Router freezes it for inference."""
    from litellm.proxy.proxy_server import llm_router

    if not (session.key or session.required) or not session.model or not llm_router:
        return
    rows = llm_router.registry().deployments(session.model, source="named") or ()
    if not any(_slot(d.get("model_info"), d["litellm_params"]) for d in rows):
        if session.required:
            _refuse_history(missing_state())
        return
    if session.previous and not session.required:
        _refuse_history(missing_state())
    await reserve_candidates(llm_router, session, _unavailable)


def _refuse_history(error):
    from fastapi import HTTPException

    raise HTTPException(status_code=error.status, detail={"error": {
        "message": str(error), "code": error.code, "type": "pii_history_error",
    }}) from None


def token_limits(item):
    """Do not mistake the whole context window for the output allowance."""
    def positive(field):
        value = item.get(field)
        return value if type(value) is int and 0 < value <= 2**31 - 1 else None

    context = positive("max_model_len") or positive("context_length") or positive("context_window")
    limits = {"max_tokens": context} if context else {}
    for field in ("max_input_tokens", "max_output_tokens"):
        value = positive(field)
        if value:
            limits[field] = min(value, context) if context else value
    return limits


async def fetch_catalog(client, name):
    return await catalog_for_key(client, await active_key(name))


async def catalog_for_key(client, key):
    """A missing or dubious listing is not evidence that every model was removed."""
    base = os.environ.get("OPENAI_NOLIM_BASE_URL")
    if not valid_base(base):
        raise _unavailable()
    body = bytearray()
    async with client.stream(
        "GET", base + "/models", headers={"Authorization": "Bearer " + key},
        follow_redirects=False,
    ) as response:
        response.raise_for_status()
        async for part in response.aiter_bytes():
            if len(body) + len(part) > CATALOG_LIMIT:
                raise ValueError("catalog_too_large")
            body.extend(part)
    payload = json.loads(body)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items or payload.get("has_more"):
        raise ValueError("catalog_incomplete")
    models = {}
    for item in items:
        model = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model, str) or not MODEL_NAME.fullmatch(model) or model in models:
            raise ValueError("catalog_invalid_id")
        metadata = token_limits(item)
        endpoints = item.get("supported_endpoints")
        if isinstance(endpoints, list):
            known = ENDPOINTS.intersection(e for e in endpoints if isinstance(e, str))
            if known:
                metadata["ru_advertised_endpoints"] = sorted(known)
        models[model] = metadata
    return models


def _has_uninspected_media(payload):
    if any(payload.get(key) is not None for key in ("image", "images", "mask", "image_url", "input_audio")):
        return True
    stack = [payload.get(key) for key in ("input", "messages", "instructions", "system")]
    while stack:
        item = stack.pop()
        if isinstance(item, (list, tuple)):
            stack.extend(item)
        elif isinstance(item, Mapping):
            if item.get("type") in ("input_image", "image_url", "image", "input_audio", "input_video", "video_url"):
                return True
            stack.extend((item.get("content"), item.get("output")))
    return False


class NolimGuard(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        session = current.get()
        model = data.get("model")
        if not session or not isinstance(model, str):
            return data
        from litellm.proxy.proxy_server import llm_router

        rows = llm_router.registry().deployments(model, source="named") if llm_router else ()
        if any(_slot(row.get("model_info"), row["litellm_params"]) for row in rows or ()):
            if session.pool is None:
                session.pool = Budget()
            session.pool.estimate = estimated_tokens(data)
            limit = 0 if data.get("previous_response_id") or "image" in str(call_type) else 1
            if data.get("num_retries") == 0:
                limit = 0
            data["num_retries"] = limit
        return data

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        info = (kwargs.get("litellm_params") or {}).get("model_info") or {}
        await self._failure(kwargs.get("exception"), info.get("id"))

    async def async_post_call_failure_hook(self, request_data, original_exception,
                                           user_api_key_dict, traceback_str=None):
        # The Router may emit a log event for the first refusal only. The
        # final proxy hook also sees an exhausted retry, before ASGI cleanup.
        await self._failure(original_exception)

    async def _failure(self, error, deployment=None):
        session = current.get()
        if not (session and session.pool and session.sent and isinstance(error, Exception)):
            return
        budget = session.pool
        if not budget.attempts or budget.error is not None or error is budget.previous_error:
            return
        if deployment and deployment != session.sent.split(":")[0] + "-" + session.model:
            return
        budget.error = error
        code = getattr(error, "status_code", None)
        if code in (401, 403, 429):
            slot, model = backoff_keys(session.sent, session.model)
            headers = getattr(getattr(error, "response", None), "headers", {}) or {}
            delay = retry_delay(headers.get("retry-after")) if code == 429 else 60
            # A generic 403 is evidence for this model only.
            account = code != 403 or getattr(error, "code", "") in ("invalid_api_key", "account_deactivated")
            try:
                await session.redis.set(slot if account else model, "1", ex=delay)
                NOLIM_ROUTING.labels("exclude_key" if account else "exclude_model").inc()
            except Exception:
                NOLIM_ROUTING.labels("backoff_error").inc()

    async def async_filter_deployments(self, model, healthy_deployments, **kwargs):
        session = current.get()
        names = [_slot(d.get("model_info"), d["litellm_params"]) for d in healthy_deployments]
        if not any(names):
            if session and session.required:
                _refuse_history(missing_state())
            if session and session.pool and healthy_deployments:
                raise _unavailable()
            return healthy_deployments
        if not all(names):
            raise _unavailable()
        started = time.perf_counter()
        try:
            return await self._select(session, model, healthy_deployments, names)
        finally:
            NOLIM_SELECTION.observe(time.perf_counter() - started)

    async def _select(self, session, model, healthy_deployments, names):
        if session and session.pool is None:
            session.pool = Budget()
        pool = session.pool if session else None
        if pool and pool.attempts and (pool.attempts >= 2 or session.previous or not _safe_retry(pool.error)):
            raise pool.error or _unavailable()
        # The preflight reservation and Router share one request. Cache only
        # eligibility metadata, never values; reread the selected key at dispatch.
        cached = pool.candidates.pop(model, None) if pool and not pool.attempts else None
        try:
            if cached and set(names) <= cached[0].keys():
                available, policies = cached
            else:
                rows = await _registry().table.find_many(where={"credential_name": {"in": names}})
                available = {row.credential_name: revision(row) for row in rows}
                policies = {}
                for row in rows:
                    try:
                        policies[row.credential_name] = policy(getattr(row, "credential_info", {}) or {}, model)
                    except ValueError:
                        available.pop(row.credential_name)
                        NOLIM_ROUTING.labels("invalid_policy").inc()
                if pool and session.key and not session.epoch and not session.view_miss:
                    pool.candidates[model] = (available, policies)
        except Exception:
            raise _unavailable() from None
        selected = [d for d, name in zip(healthy_deployments, names)
                    if name in available and d["model_info"].get("ru_verified") == available[name]]
        if session:
            provider = origin()
            routes = {}
            weights = {}
            pinned = session.required
            if session.key and not pinned and any(p.drain for p in policies.values()):
                try:
                    pinned = await session.redis.hget(session.key, "route")
                except Exception:
                    pinned = None
            try:
                full = await exhausted(session.redis, model, policies, pool.estimate)
            except Exception:
                raise _unavailable() from None
            excluded = set()
            for deployment in selected:
                name = deployment["litellm_params"]["litellm_credential_name"]
                route = f"{name}:{available[name]}:{provider}"
                rules = policies[name]
                if name in full or name in pool.denied or (rules.drain and route != pinned):
                    excluded.add(route)
                    continue
                weights[route] = rules.weight
                routes[route] = deployment
            paused, withdrawn = await unavailable_routes(session.redis, routes, model)
            for route in paused | withdrawn:
                excluded.add(route)
                routes.pop(route, None)
            if session.sent:
                excluded.add(session.sent)
                routes.pop(session.sent, None)
            if not routes:
                if pool.error:
                    raise pool.error
                if (full or pool.denied) and not session.previous:
                    NOLIM_ROUTING.labels("quota").inc()
                    raise _limited(model)
                if not session.required:
                    raise _unavailable()
            if not (session.key or session.previous):
                if len(set(weights.values())) <= 1:
                    return list(routes.values())
                return random.choices(list(routes.values()), weights=[weights[r] for r in routes])

            async def retired(route):
                if route in withdrawn or (not session.previous and route in excluded):
                    return True
                return await _revoked(route)

            try:
                return await session.narrow(routes, retired, weights)
            except ResponsesStateError as error:
                if error.status == 409:
                    _refuse_history(error)
                raise _unavailable() from None
        if not selected:
            raise _unavailable()
        return selected

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        session = current.get()
        name = _slot(kwargs.get("model_info"), kwargs)
        if name is None:
            if session and session.required:
                _refuse_history(missing_state())
            if session and session.pool:
                raise _unavailable()
            return kwargs

        extra = kwargs.get("extra_body")
        envelopes = (kwargs, extra) if isinstance(extra, Mapping) else (kwargs,)
        if (any(e.get("conversation") is not None for e in envelopes)
                or (isinstance(extra, Mapping) and "previous_response_id" in extra)
                or (kwargs.get("previous_response_id") is not None and not (session and session.required))):
            raise litellm.BadRequestError(
                message="nolim_continuation_requires_full_history", model="nolim", llm_provider="openai"
            )
        if (any(_has_uninspected_media(e) for e in envelopes)
                or getattr(call_type, "value", call_type) in ("aimage_edit", "image_edit", "image_variation")
                or (isinstance(extra, Mapping) and "prompt" in extra)):
            raise litellm.BadRequestError(
                message="nolim_uninspected_media", model="nolim", llm_provider="openai"
            )

        base = os.environ.get("OPENAI_NOLIM_BASE_URL")
        if not valid_base(base) or kwargs.get("api_base") != base or kwargs.get("client") is not None:
            raise _unavailable()
        for field in ("headers", "extra_headers"):
            headers = kwargs.get(field)
            if isinstance(headers, Mapping) and any(str(k).lower() == "authorization" for k in headers):
                raise _unavailable()
        # LiteLLM reads named credentials *after* this hook. Pin the checked
        # value to this attempt instead of letting a stale worker replace it.
        checked = dict(kwargs)
        checked["max_retries"] = 0
        checked.pop("litellm_credential_name")
        version = kwargs["model_info"].get("ru_verified")
        if not version:
            raise _unavailable()
        route = f"{name}:{version}:{origin()}"
        if session:
            if session.previous and (
                session.required != route or kwargs.get("previous_response_id") != session.previous
            ):
                _refuse_history(missing_state())
            if session.selected and session.selected != route:
                raise _unavailable()
            if session.model and kwargs["model_info"].get("id") != name + "-" + session.model:
                raise _unavailable()
        if session and session.pool:
            budget = session.pool
            if budget.attempts:
                failure = budget.error
                if (budget.attempts >= 2 or session.previous or "image" in str(call_type)
                        or not _safe_retry(failure) or (session.sent or "").startswith(name + ":")):
                    raise failure or _unavailable()
            budget.latest = None
        checked["api_key"] = await active_key(name, version)
        if session and session.pool:
            if budget.latest is None:
                raise _unavailable()
            try:
                admitted = await budget.admit(session.redis, name, session.model, budget.latest)
            except Exception:
                raise _unavailable() from None
            if not admitted:
                NOLIM_ROUTING.labels("quota_race").inc()
                raise _limited(session.model)
            NOLIM_ROUTING.labels("retry" if budget.attempts > 1 else "initial").inc()
        if session:
            session.sent = route
        return checked


def _limited(model):
    return litellm.RateLimitError(message="nolim_quota_exceeded", model=model, llm_provider="openai")


def _safe_retry(error):
    if getattr(error, "status_code", None) in (401, 403, 429):
        return True
    for _ in range(5):
        if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        error = getattr(error, "__cause__", None)
    return False


guard = NolimGuard()
