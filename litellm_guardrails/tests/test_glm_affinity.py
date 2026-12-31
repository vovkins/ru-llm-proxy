"""The Z.AI pools share a reservation protocol, not account or session state."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest
import yaml

from litellm_guardrails import glm_affinity as glm, session_affinity as affinity
from litellm_guardrails.nolim_config import configure


@pytest.mark.parametrize("filename", ("litellm-config.yaml", "litellm-config.codex-lb.yaml"))
def test_glm_is_excluded_from_caller_pins_with_and_without_nolim(filename):
    path = Path(__file__).resolve().parents[2] / filename
    config = yaml.safe_load(path.read_text())
    for enabled in (False, True):
        if enabled:
            config = configure(config)
        settings = config["router_settings"]
        groups = settings["model_group_affinity_config"]
        for model, allowed in affinity.GLM_ROUTES.items():
            assert groups[model] == []
            assert {d["model_info"]["id"] for d in config["model_list"]
                    if d["model_name"] == model} == allowed
        for d in config["model_list"]:
            name = d["model_name"]
            if name not in affinity.GLM_ROUTES:
                assert groups.get(name, settings["optional_pre_call_checks"]) == ["deployment_affinity"]
        assert settings["deployment_affinity_ttl_seconds"] == 86400
        assert config["litellm_settings"]["callbacks"].count("litellm_guardrails.glm_affinity.guard") == 1


def bound(model, user="owner", sid="conversation"):
    ctx = affinity.Session([])
    ctx.bind(user, {"model": model, "metadata": {"session_id": sid}}, b"salt", AsyncMock())
    return ctx


def test_zai_scope_is_opaque_and_distinct_from_nolim_and_other_users():
    first, second = affinity.GLM_ROUTES
    key = bound(first).key
    assert key.startswith(affinity.ZAI_PREFIX)
    assert key == bound(first).key
    assert all(part not in key for part in ("owner", "conversation", first))
    assert bound("dynamic").key.startswith(affinity.PREFIX)
    assert len({key, bound(second).key, bound(first, "other").key,
                bound(first, sid="child").key}) == 4


@pytest.fixture(params=affinity.GLM_ROUTES)
def context(request):
    ctx = bound(request.param)
    token = affinity.current.set(ctx)
    try:
        yield ctx
    finally:
        affinity.current.reset(token)


def deployments(ctx):
    return [{"model_info": {"id": name}} for name in sorted(affinity.GLM_ROUTES[ctx.model])]


@pytest.mark.asyncio
async def test_no_hint_and_optional_storage_failure_leave_healthy_set(context):
    rows = deployments(context)
    context.redis.eval.side_effect = OSError()
    select = glm.guard.async_filter_deployments
    assert await select(context.model, rows) == rows
    assert not context.epoch
    context.key = None
    assert await select(context.model, rows) is rows
    context.redis.eval.assert_awaited_once()


@pytest.mark.asyncio
async def test_preflight_is_not_an_attempt_and_dispatch_is_verified(context):
    a, b = deployments(context)
    primary, secondary = [row["model_info"]["id"] for row in (a, b)]
    context.redis.eval.side_effect = [[primary, "old"], [primary, "old"]]
    select = glm.guard.async_filter_deployments
    dispatch = glm.guard.async_pre_call_deployment_hook
    for _ in range(2):
        assert await select(context.model, [a, b]) == [a]
    assert context.sent is None
    with pytest.raises(litellm.ServiceUnavailableError):
        await dispatch(b, "acompletion")
    with pytest.raises(litellm.ServiceUnavailableError):
        await select(context.model, [a, {"model_info": {"id": "foreign"}}])
    with pytest.raises(litellm.ServiceUnavailableError):
        await select("other", [a])
    assert await dispatch(a, "acompletion") is a
    context.redis.eval.side_effect = [1, [secondary, "new"]]
    assert await select(context.model, [a, b]) == [b]
    assert context.sent == primary
    await dispatch(b, "acompletion")
    assert context.sent == context.selected == secondary


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", [True, False])
async def test_only_confirmed_cooldown_replaces_missing_route(context, monkeypatch, retired):
    a, b = deployments(context)
    old, new = [row["model_info"]["id"] for row in (a, b)]
    context.redis.eval.side_effect = [[old, "previous"], [new, "fresh"]]
    query = AsyncMock(return_value=[(old, {})] if retired else [])
    api = SimpleNamespace(async_get_active_cooldowns=query)
    router = SimpleNamespace(health=lambda: SimpleNamespace(cooldowns=api))
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", SimpleNamespace(llm_router=router))
    if retired:
        assert await glm.guard.async_filter_deployments(context.model, [b]) == [b]
        assert context.redis.eval.await_args.args[-2:] == ("previous", 3600)
    else:
        with pytest.raises(litellm.ServiceUnavailableError):
            await glm.guard.async_filter_deployments(context.model, [b])
        assert context.view_miss and not context.sent
        context.redis.eval.assert_awaited_once()
    query.assert_awaited_once_with(model_ids=[old], parent_otel_span=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ("ok", "incomplete", "mismatch", "cancel"))
async def test_request_boundary_releases_only_its_reservation(outcome):
    finish = AsyncMock()

    async def app(scope, receive, send):
        ctx = affinity.current.get()
        assert not ctx.nolim_enabled and ctx.headers == scope["headers"]
        ctx.epoch = "started"
        ctx.selected = "route"
        ctx.sent = "other" if outcome == "mismatch" else "route"
        ctx.completed = outcome != "incomplete"
        ctx.finish = finish
        if outcome == "cancel":
            raise asyncio.CancelledError

    run = affinity.SessionMiddleware(app)({"type": "http", "headers": []}, None, None)
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        await run
    assert affinity.current.get() is None
    finish.assert_awaited_once_with(outcome == "ok")
