"""Session hints are not authorization; continuation ownership is mandatory."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from litellm_guardrails import nolim, session_affinity as affinity
from litellm_guardrails.nolim_config import configure
from litellm_guardrails.responses_state import ResponsesStateError


A = "nolim-001:" + "1" * 64 + ":" + "b" * 64
B = "nolim-002:" + "2" * 64 + ":" + "b" * 64
CODEX = (b"user-agent", b"codex_cli_rs/0.151.0")


@pytest.mark.parametrize("headers,metadata,expected", [
    ([], {"session_id": "explicit"}, "explicit"),
    ([(b"X-OpenCode-Session", b"child")], {}, "child"),
    ([(b"X-Session-Id", b"child"), (b"x-session-affinity", b"child"),
      (b"x-parent-session-id", b"shared-parent")], {"session_id": "shared-parent"}, "child"),
    ([(b"x-parent-session-id", b"shared-parent")], {"session_id": "shared-parent"}, None),
    ([(b"x-litellm-trace-id", b"trace")], {"session_id": "trace"}, None),
    ([CODEX, (b"session-id", b"shared"), (b"thread-id", b"child")], {"session_id": "shared"}, "child"),
    ([CODEX, (b"session_id", b"direct")], {}, "direct"),
    ([(b"thread-id", b"unrelated")], {}, None),
    ([CODEX, (b"thread-id", b"a"), (b"thread-id", b"b")], {}, None),
    ([(b"x-session-id", b"a"), (b"x-session-affinity", b"b")], {}, None),
    ([(b"x-session-id", b"a, b")], {}, None),
    ([(b"x-session-id", b"")], {}, None),
    ([(b"x-session-id", b"a" * 257)], {}, None),
    ([(b"x-client-request-id", b"turn")], {"prompt_cache_key": "prefix"}, None),
    ([], {"session_id": ["x"]}, None),
])
def test_session_hints(headers, metadata, expected):
    assert affinity.session_id(headers, metadata) == expected


@pytest.mark.parametrize("agent", ["codex", "opencode"])
def test_cli_resume_and_child_session_keys(agent):
    """Use the header combinations emitted through Nginx, never a recorded client ID."""
    def key(thread, child=False):
        if agent == "codex":
            headers = [CODEX, (b"session-id", b"root"), (b"thread-id", thread)]
            if child:
                headers.append((b"x-codex-parent-thread-id", b"root"))
        else:
            headers = [(b"x-session-id", thread), (b"x-session-affinity", thread)]
            if child:
                headers.append((b"x-parent-session-id", b"root"))
        request = affinity.Session(headers)
        request.bind("consumer", {"model": "example", "prompt_cache_key": "root"},
                     b"salt", AsyncMock())
        return request.key

    root = key(b"root")
    child = key(b"child", child=True)
    assert root and child and root != child
    assert key(b"root") == root
    assert key(b"child", child=True) == child
    assert key(b"sibling", child=True) not in {None, root, child}


def session(identity="consumer", model="model", sid="dialogue"):
    state = affinity.Session([])
    state.bind(identity, {"model": model, "metadata": {"session_id": sid},
                          "user": "not-the-owner"}, b"salt", AsyncMock())
    return state


def test_pin_keys_are_scoped_and_opaque():
    k = session().key
    assert k == session().key
    assert len({k, session("other").key, session(model="other").key, session(sid="other").key}) == 4
    assert all(part not in k for part in ("consumer", "dialogue", "model"))
    assert session(identity=None).key is None
    assert session(sid=None).key is None


def test_caller_affinity_only_for_static_groups():
    config = configure({
        "model_list": [{"model_name": "legacy", "litellm_params": {}}],
        "router_settings": {"optional_pre_call_checks": ["deployment_affinity", "other"],
                            "deployment_affinity_ttl_seconds": 86400},
        "general_settings": {}, "litellm_settings": {"callbacks": []},
    })
    router = config["router_settings"]
    assert router["optional_pre_call_checks"] == ["other"]
    assert router["model_group_affinity_config"] == {"legacy": ["deployment_affinity"]}
    assert router["deployment_affinity_ttl_seconds"] == 86400


@pytest.mark.asyncio
async def test_authoritative_removal_not_replica_lag_permits_replacement():
    for removed in (False, True):
        ctx = session()
        ctx.redis.eval.side_effect = [[A, "old"], [B, "fresh"]]
        if removed:
            assert await ctx.choose([B], AsyncMock(return_value=True)) == B
            assert ctx.redis.eval.await_args.args[-2:] == ("old", 3600)
        else:
            with pytest.raises(ResponsesStateError) as failure:
                await ctx.choose([B], AsyncMock(return_value=False))
            assert failure.value.status == 503 and ctx.view_miss
            assert ctx.redis.eval.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("previous", [False, True])
async def test_confirmed_model_withdrawal_on_live_slot(monkeypatch, stale, previous):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    ctx = session()
    if previous:
        ctx.previous, ctx.required = "previous", A
    table = AsyncMock()
    table.find_unique.return_value = SimpleNamespace(credential_name="nolim-001")
    table.find_many.return_value = [table.find_unique.return_value, SimpleNamespace(credential_name="nolim-002")]
    monkeypatch.setattr(nolim, "_registry", lambda: SimpleNamespace(table=table))
    monkeypatch.setattr(nolim, "revision", lambda row: row.credential_name[-1] * 64)
    monkeypatch.setattr(nolim, "origin", lambda: "b" * 64)
    routes = [A, B] if stale else [B]
    rows = [{"model_info": {"id": slot + "-model", "ru_verified": rev},
             "litellm_params": {"litellm_credential_name": slot}}
            for slot, rev, _ in (r.split(":") for r in routes)]
    until = time.time() + 900
    snapshot = {}

    async def read(keys):
        if isinstance(snapshot, Exception):
            raise snapshot
        return [json.dumps(snapshot) if k == "ru:nolim:v1:withdrawn" else None for k in keys]

    ctx.redis.mget.side_effect = read
    select = nolim.guard._select
    slots = [r.split(":")[0] for r in routes]
    if not stale:
        for snapshot in (OSError("no snapshot"), {}, {"other": {A: until}}, {"model": {A: 0}},
                         {"model": {A[:-1] + "a": until}}, {"model": {A.replace("1" * 64, "3" * 64): until}}):
            ctx.redis.eval.side_effect = [[A, "old"]]
            with pytest.raises(nolim.litellm.ServiceUnavailableError):
                await select(ctx, "model", rows, slots)
            assert ctx.view_miss and not ctx.epoch
            ctx.view_miss = False
    snapshot = {"model": {A: until}}
    ctx.redis.eval.reset_mock()
    ctx.redis.eval.side_effect = [[A, "old"], [B, "fresh"]]
    if previous:
        with pytest.raises(HTTPException) as failure:
            await select(ctx, "model", rows, slots)
        assert failure.value.status_code == 409 and not ctx.sent
        ctx.redis.eval.assert_not_awaited()
    else:
        assert await select(ctx, "model", rows, slots) == [rows[-1]]
        assert ctx.selected == B and ctx.redis.eval.await_args.args[-2:] == ("old", 3600)


@pytest.mark.asyncio
async def test_only_an_optional_pin_can_degrade_on_storage_outage():
    ctx = session()
    ctx.redis.eval.side_effect = OSError("private")
    assert await ctx.choose([A, B], AsyncMock()) is None
    ctx.previous, ctx.required = "previous", A
    with pytest.raises(ResponsesStateError) as failure:
        await ctx.choose([A, B], AsyncMock())
    assert failure.value.status == 503 and "private" not in str(failure.value)


@pytest.mark.asyncio
async def test_previous_response_is_stronger_than_ordinary_pin():
    ctx = session()
    ctx.previous, ctx.required = "previous", B
    ctx.redis.eval.return_value = [A, "current"]
    assert await ctx.choose([A, B], AsyncMock()) == B
    assert ctx.epoch is None
    await ctx.finish(True)
    assert ctx.redis.eval.await_count == 1
    for retired, status in ((True, 409), (False, 503)):
        with pytest.raises(ResponsesStateError) as error:
            await ctx.choose([A], AsyncMock(return_value=retired))
        assert error.value.status == status
    ctx.required = None
    with pytest.raises(ResponsesStateError) as error:
        await ctx.choose([A], AsyncMock())
    assert error.value.status == 409


@pytest.mark.asyncio
async def test_old_origin_or_replaced_revision_cannot_continue(monkeypatch):
    monkeypatch.setattr(nolim, "origin", lambda: "b" * 64)
    lookup = AsyncMock(return_value=object())
    monkeypatch.setattr(nolim, "_registry", lambda: SimpleNamespace(table=SimpleNamespace(find_unique=lookup)))
    monkeypatch.setattr(nolim, "revision", lambda row: "1" * 64)
    await nolim.check_history_route(A)
    for bad in (A[:-1] + "a", B, "untrusted"):
        with pytest.raises(ResponsesStateError) as failure:
            await nolim.check_history_route(bad)
        assert failure.value.status == 409
    lookup.side_effect = RuntimeError("db unavailable")
    with pytest.raises(ResponsesStateError) as failure:
        await nolim.check_history_route(A)
    assert failure.value.status == 503


@pytest.mark.asyncio
async def test_dispatch_rechecks_exact_reference_slot_and_revision(monkeypatch):
    base = "https://provider.example/v1"
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", base)
    monkeypatch.setattr(nolim, "origin", lambda: "b" * 64)
    lookup = AsyncMock(return_value="synthetic")
    monkeypatch.setattr(nolim, "active_key", lookup)
    ctx = session()
    ctx.previous, ctx.required, ctx.selected = "confirmed", A, A
    dispatch = nolim.guard.async_pre_call_deployment_hook
    kwargs = {"api_base": base, "previous_response_id": ctx.previous,
              "model_info": {"id": "nolim-001-model", "ru_verified": "1" * 64},
              "litellm_credential_name": "nolim-001"}
    token = affinity.current.set(ctx)
    try:
        for override in ({"previous_response_id": "different"}, {"previous_response_id": None},
                         {"model_info": {**kwargs["model_info"], "ru_verified": "2" * 64}},
                         {"model_info": {"id": "legacy"}, "litellm_credential_name": None}):
            with pytest.raises(HTTPException) as error:
                await dispatch({**kwargs, **override}, "aresponses")
            assert error.value.status_code == 409
        lookup.assert_not_awaited()
        assert ctx.sent is None
        await dispatch(kwargs, "aresponses")
        assert ctx.sent == A
        lookup.assert_awaited_once_with("nolim-001", "1" * 64)
    finally:
        affinity.current.reset(token)


@pytest.mark.asyncio
async def test_preflight_refreshes_only_a_lagging_view(monkeypatch):
    import sys

    state = session()
    row = {"model_info": {"id": "nolim-001-model"},
           "litellm_params": {"litellm_credential_name": "nolim-001"}}

    async def select(model, kwargs, *, kind):
        assert kind == "healthy" and model == "model" and kwargs == {}
        if router.select.await_count == 1:
            state.view_miss = True
            raise nolim._unavailable()
        return [row]

    router = SimpleNamespace(select=AsyncMock(side_effect=select),
                             registry=lambda: SimpleNamespace(deployments=lambda *a, **kw: [row]))
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", SimpleNamespace(llm_router=router))
    await nolim.reserve_session(state)
    assert router.select.await_count == 2
    router.select = AsyncMock(side_effect=RuntimeError("other failure"))
    with pytest.raises(RuntimeError):
        await nolim.reserve_session(state)
    router.select.assert_awaited_once()
