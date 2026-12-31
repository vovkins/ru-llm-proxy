"""Weighted assignment, quota scope, retries and identity on metadata edits."""

from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from litellm_guardrails import nolim
from litellm_guardrails.nolim_policy import (
    Budget, Limits, Policy, estimated_tokens, policy, retry_delay, scopes,
)
from litellm_guardrails.session_affinity import Session, current, preferred_route


def test_credential_metadata_is_not_a_secret_rotation(monkeypatch):
    monkeypatch.setenv("LITELLM_SALT_KEY", "test-salt")
    row = SimpleNamespace(credential_id="id", credential_values={"api_key": "encrypted"})
    original = nolim.revision(row)
    row.credential_info = {"ru_weight": 4}
    row.updated_at = 100
    assert nolim.revision(row) == original
    row.credential_values["api_key"] = "new"
    assert nolim.revision(row) != original
    row.credential_values["api_key"] = "encrypted"
    row.credential_id = "recreated"
    assert nolim.revision(row) != original


def test_assignment_distribution_and_order_invariance():
    slots = [f"nolim-{i:03}:any" for i in range(1, 121)]
    weights = dict.fromkeys(slots, 1)
    pair = {slots[0]: 1, slots[1]: 3}
    counts, split = Counter(), Counter()
    for n in range(12000):
        key = f"dialogue-{n}"
        slot = preferred_route(key, slots)
        counts[slot] += 1
        if n < 100:
            assert preferred_route(key, reversed(slots), weights) == slot
        split[preferred_route(key, pair, pair)] += 1
    assert len(counts) == 120
    assert 0.22 <= split[slots[0]] / 12000 <= 0.28
    print("120-slot min/max and 1:3", min(counts.values()), max(counts.values()), list(split.values()))


def test_policy_limits_are_optional_and_scoped(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    assert policy({}, "example") == Policy()
    assert not scopes("slot", "example", Policy())
    params = {"ru_rpm": 4, "ru_weight": 2, "ru_tpm": 80,
              "ru_model_limits": {"example": {"rpm": 1}}}
    assert policy(params, "example") == Policy(2, False, Limits(4, 80), Limits(1))
    assert policy(params, "other").model == Limits()
    assert len(scopes("slot", "example", policy(params, "example"))) == 2
    assert estimated_tokens({"input": "hello", "max_output_tokens": 20}) == (
        estimated_tokens({"input": "hello"}) + 20)


@pytest.mark.parametrize("bad", [
    {"ru_weight": 0}, {"ru_weight": False}, {"ru_tpm": -1},
    {"ru_model_limits": {"model": {"unknown": 1}}}, {"ru_drain": "false"},
])
def test_invalid_policy_never_defaults_to_unlimited(bad):
    with pytest.raises(ValueError):
        policy(bad, "model")


@pytest.mark.asyncio
async def test_quota_denial_is_not_a_generation(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    budget = Budget(estimate=10)
    redis = AsyncMock()
    redis.eval.side_effect = [-1, 5, 1]
    rules = Policy(slot=Limits(1, 100))
    assert not await budget.admit(redis, "slot", "model", rules)
    assert budget.attempts == 0 and budget.denied == {"slot"}
    assert await budget.admit(redis, "other", "model", rules)
    budget.usage({"total_tokens": 7})
    await budget.settle(redis, budget.actual)
    await budget.settle(redis, budget.actual)
    assert redis.eval.await_count == 3
    assert redis.eval.await_args.args[-2:] == (5, -3)


def test_retry_after_and_failure_classification():
    assert retry_delay("300") == 300
    assert retry_delay("9" * 64) == 60
    assert retry_delay("invalid") == retry_delay(None) == 60
    assert nolim._safe_retry(httpx.ConnectTimeout("before send"))
    assert not nolim._safe_retry(httpx.ReadTimeout("after send"))
    for status in [401, 403, 429, 500, 502, 504]:
        error = RuntimeError()
        error.status_code = status
        assert nolim._safe_retry(error) == (status in (401, 403, 429))


@pytest.mark.asyncio
async def test_nolim_never_falls_through_to_a_static_pool_on_failure():
    token = current.set(Session([], model="example", pool=Budget(attempts=1)))
    try:
        params = {"api_key": "other"}
        with pytest.raises(nolim.litellm.ServiceUnavailableError):
            await nolim.guard.async_filter_deployments("example", [{"litellm_params": params}])
        with pytest.raises(nolim.litellm.ServiceUnavailableError):
            await nolim.guard.async_pre_call_deployment_hook(params, "acompletion")
    finally:
        current.reset(token)


@pytest.mark.asyncio
async def test_second_failure_is_excluded_once_and_only_for_its_scope(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    ctx = Session([], model="example", pool=Budget(), redis=AsyncMock())
    token = current.set(ctx)
    try:
        ctx.sent = "nolim-001:old:origin"
        await ctx.pool.admit(ctx.redis, "nolim-001", ctx.model, Policy())
        first = RuntimeError("first")
        first.status_code = 429
        first.response = SimpleNamespace(headers={"retry-after": "17"})
        await nolim.guard.async_log_failure_event({"exception": first}, None, None, None)
        assert ctx.redis.set.await_args.kwargs == {"ex": 17}
        assert ctx.redis.set.await_args.args[0].endswith(ctx.sent)
        ctx.sent = "nolim-002:new:origin"
        await ctx.pool.admit(ctx.redis, "nolim-002", ctx.model, Policy())
        await nolim.guard.async_log_failure_event({"exception": first}, None, None, None)
        assert ctx.pool.error is None
        second = RuntimeError("second")
        second.status_code = 403
        for _ in range(2):
            await nolim.guard.async_post_call_failure_hook({}, second, None)
        assert ctx.redis.set.await_count == 2
        assert ctx.redis.set.await_args.args[0].endswith(ctx.sent + ":example")
        with pytest.raises(RuntimeError, match="second"):
            await nolim.guard._select(ctx, ctx.model, [], [])
    finally:
        current.reset(token)


@pytest.mark.asyncio
async def test_unavailable_admission_storage_never_allows_a_limited_request(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    budget = Budget(estimate=1)
    redis = AsyncMock()
    redis.eval.side_effect = OSError()
    with pytest.raises(OSError):
        await budget.admit(redis, "nolim-001", "example", Policy(slot=Limits(1)))
    assert not budget.attempts and not budget.charged


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,previous,code", [
    ("aimage_generation", None, 429), ("aresponses", "prior", 429),
    ("acompletion", None, 500), ("acompletion", None, 408),
])
async def test_unsafe_second_dispatch_never_reads_a_new_key(monkeypatch, kind, previous, code):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    lookup = AsyncMock()
    monkeypatch.setattr(nolim, "active_key", lookup)
    error = RuntimeError("refused")
    error.status_code = code
    ctx = Session([], model="example", previous=previous, sent="nolim-001:old:origin",
                  pool=Budget(attempts=1, error=error))
    if previous:
        ctx.required = "nolim-002:current:" + nolim.origin()
    token = current.set(ctx)
    try:
        with pytest.raises(RuntimeError, match="refused"):
            await nolim.guard.async_pre_call_deployment_hook({
                "api_base": "https://provider.example/v1", "previous_response_id": previous,
                "model_info": {"id": "nolim-002-example", "ru_verified": "current"},
                "litellm_credential_name": "nolim-002",
            }, kind)
        lookup.assert_not_awaited()
    finally:
        current.reset(token)
