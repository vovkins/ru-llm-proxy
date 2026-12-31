"""The process-wide OpenAI default must not become an alternative pool key."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import litellm
import pytest

from litellm_guardrails import nolim


BASE = "https://provider.example/v1"
FIRST = "nolim-001"
SECOND = "nolim-002"


def route(slot):
    return {
        "model_info": {"id": slot + "-example", "ru_verified": "current"},
        "litellm_params": {"api_base": BASE, "litellm_credential_name": slot},
    }


def chosen(slot=FIRST):
    item = route(slot)
    return {"model_info": item["model_info"], **item["litellm_params"]}


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(nolim, "revision", lambda row: "current")
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setenv("OPENAI_API_KEY", "wrong-system-value")
    registry = SimpleNamespace(table=SimpleNamespace(find_many=AsyncMock(), find_unique=AsyncMock()))
    monkeypatch.setattr(nolim, "_registry", lambda: registry)
    return registry


@pytest.mark.asyncio
async def test_filter_preserves_other_pools(registry):
    other = [{"model_info": {"id": "legacy"}, "litellm_params": {"api_key": "legacy"}}]
    assert await nolim.guard.async_filter_deployments("legacy", other) is other
    assert await nolim.guard.async_pre_call_deployment_hook(other[0], None) is other[0]
    registry.table.find_many.assert_not_called()
    registry.table.find_unique.assert_not_called()


@pytest.mark.asyncio
async def test_revoked_slot_and_loss_between_selection_and_send(registry):
    registry.table.find_many.return_value = [SimpleNamespace(credential_name=SECOND)]
    assert await nolim.guard.async_filter_deployments(
        "example", [route(FIRST), route(SECOND)]
    ) == [route(SECOND)]
    registry.table.find_unique.return_value = None
    with pytest.raises(litellm.ServiceUnavailableError, match="nolim_credentials_unavailable"):
        await nolim.guard.async_pre_call_deployment_hook(chosen(SECOND), None)
    registry.table.find_many.return_value = []
    with pytest.raises(litellm.ServiceUnavailableError):
        await nolim.guard.async_filter_deployments("example", [route(SECOND)])


@pytest.mark.asyncio
async def test_loss_of_database_is_not_a_fallback(registry):
    registry.table.find_many.side_effect = registry.table.find_unique.side_effect = OSError("private")
    with pytest.raises(litellm.ServiceUnavailableError) as first:
        await nolim.guard.async_filter_deployments("example", [route(FIRST)])
    with pytest.raises(litellm.ServiceUnavailableError) as final:
        await nolim.guard.async_pre_call_deployment_hook(chosen(), None)
    assert "private" not in str(first.value) + str(final.value)


@pytest.mark.asyncio
async def test_rotation_binds_the_current_value_not_worker_cache(monkeypatch, registry):
    monkeypatch.setattr(nolim, "_credential_key", lambda x: x)
    registry.table.find_unique.side_effect = ["first", "rotated"]
    original = chosen()
    for value in ("first", "rotated"):
        checked = await nolim.guard.async_pre_call_deployment_hook(original, None)
        assert "litellm_credential_name" not in checked
        assert checked["api_key"] == value
        assert "api_key" not in original
        registry.table.find_unique.assert_awaited_with(where={"credential_name": FIRST})


@pytest.mark.asyncio
async def test_unverified_rotation_rejected_even_on_already_selected_slot(registry, monkeypatch):
    registry.table.find_many.return_value = [SimpleNamespace(credential_name=n) for n in (FIRST, SECOND)]
    monkeypatch.setattr(nolim, "revision", lambda row: "pending" if row.credential_name == FIRST else "current")
    registry.table.find_unique.return_value = SimpleNamespace(credential_name=FIRST)
    assert await nolim.guard.async_filter_deployments(
        "example", [route(FIRST), route(SECOND)]
    ) == [route(SECOND)]
    with pytest.raises(litellm.ServiceUnavailableError):
        await nolim.guard.async_pre_call_deployment_hook(chosen(), None)


def test_catalog_context_is_not_an_output_limit():
    assert nolim.token_limits({"context_length": 8192, "max_input_tokens": 10000}) == {
        "max_tokens": 8192, "max_input_tokens": 8192}
    assert nolim.token_limits({"context_window": True, "max_output_tokens": "128",
                               "max_input_tokens": -1, "max_model_len": 0}) == {}
    assert nolim.token_limits({"max_model_len": 65536, "max_output_tokens": 512}) == {
        "max_tokens": 65536, "max_output_tokens": 512}


@pytest.mark.parametrize("override", [
    {"api_base": "https://other.example/v1"}, {"client": object()},
    {"headers": {"Authorization": "other"}}, {"extra_headers": {"AUTHORIZATION": "other"}},
    {"litellm_credential_name": SECOND}, {"litellm_credential_name": None}, {"model_info": {}},
])
@pytest.mark.asyncio
async def test_mismatched_route_rejected_before_secret_read(registry, override):
    with pytest.raises(litellm.ServiceUnavailableError):
        await nolim.guard.async_pre_call_deployment_hook({**chosen(), **override}, None)
    registry.table.find_unique.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"previous_response_id": "old-oauth-id"},
    {"extra_body": {"conversation": "old"}},
    {"image": "file"},
    {"extra_body": {"prompt": "uninspected override"}},
    {"input": [{"role": "user", "content": [{"type": "input_image"}]}]},
    {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
    {"extra_body": {"input": [{"type": "input_audio"}]}},
])
async def test_nolim_refuses_unknown_state_or_uninspected_media_before_key_lookup(registry, extra):
    with pytest.raises(litellm.BadRequestError):
        await nolim.guard.async_pre_call_deployment_hook({**chosen(), **extra}, None)
    registry.table.find_unique.assert_not_called()


def test_text_image_prompt_and_inspected_text_attachment_still_allowed():
    assert not nolim._has_uninspected_media({"prompt": "draw a tree"})
    assert not nolim._has_uninspected_media({"messages": [
        {"role": "user", "content": [{"type": "file", "file": {"filename": "ok.txt", "file_data": "YWJj"}}]}]})


@pytest.mark.parametrize("bad", [
    None, "", "http://example.org/v1", "https://user@example.org/v1",
    "https://example.org/v1?token", "https://example.org/v1#", "https://bad host/v1",
    "https://example.org:65536/v1", "https://example.org/v1\n",
])
def test_base_validation(bad):
    assert not nolim.valid_base(bad)
    assert nolim.valid_base(BASE)


@pytest.mark.asyncio
async def test_catalog_rotation_and_revocation_do_not_trust_worker(monkeypatch, registry):
    calls = []

    def upstream(request):
        assert str(request.url) == BASE + "/models"
        calls.append(request.headers["authorization"])
        return httpx.Response(200, json={"data": [{"id": "example"}, {"id": "image-model"}]})

    registry.table.find_unique.side_effect = ["one", "two", None]
    monkeypatch.setattr(nolim, "_credential_key", lambda x: x)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        for _ in range(2):
            assert await nolim.fetch_catalog(client, FIRST) == {"example": {}, "image-model": {}}
        with pytest.raises(litellm.ServiceUnavailableError):
            await nolim.fetch_catalog(client, FIRST)
    assert calls == ["Bearer one", "Bearer two"]


@pytest.mark.parametrize("data", [
    None, [], {"data": []}, {"data": [{"id": "ok"}], "has_more": True},
    {"data": [{"id": "*"}]}, {"data": [{"id": "ok"}] * 2}, {"data": [{"id": "ok"}, {}]},
])
@pytest.mark.asyncio
async def test_bad_catalog_is_not_an_empty_inventory(registry, monkeypatch, data):
    monkeypatch.setattr(nolim, "active_key", AsyncMock(return_value="synthetic"))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=data))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError):
            await nolim.fetch_catalog(client, FIRST)


@pytest.mark.asyncio
async def test_catalog_uses_only_known_fields_and_never_dynamic_origins(registry, monkeypatch):
    monkeypatch.setattr(nolim, "active_key", AsyncMock(return_value="synthetic"))
    data = {"data": [{"id": "demo", "api_base": "https://wrong.example/v1", "max_input_tokens": 42,
                      "supported_endpoints": ["/v1/images/generations", "https://other.example", {}]}]}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=data))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await nolim.fetch_catalog(client, FIRST) == {
            "demo": {"max_input_tokens": 42, "ru_advertised_endpoints": ["/v1/images/generations"]}}


@pytest.mark.asyncio
async def test_catalog_never_follows_redirects(registry, monkeypatch):
    monkeypatch.setattr(nolim, "active_key", AsyncMock(return_value="synthetic"))

    def upstream(request):
        assert str(request.url) == BASE + "/models"
        return httpx.Response(307, headers={"Location": "https://other.example/v1/models"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), follow_redirects=True) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await nolim.fetch_catalog(client, FIRST)
