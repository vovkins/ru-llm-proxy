"""The operator must be able to restart, never restart a partially applied batch blindly."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from litellm_guardrails import nolim, nolim_rotate as rotation


@pytest.fixture
def rows(monkeypatch):
    monkeypatch.setenv("LITELLM_SALT_KEY", "synthetic")
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://provider.example/v1")
    db = {f"nolim-{i:03}": SimpleNamespace(
        credential_id=str(i), credential_values={"api_key": f"old-{i}"},
        updated_at=1, credential_info={"ru_weight": 3}, display_name="operator",
    ) for i in range(1, 121)}
    monkeypatch.setattr(rotation, "snapshot", lambda: deepcopy(db))
    monkeypatch.setattr(nolim, "_credential_key", lambda row: row.credential_values["api_key"])
    return db


@pytest.mark.asyncio
async def test_full_preflight_rejects_bad_last_key_and_lost_model(rows, monkeypatch):
    redis = AsyncMock()
    redis.get.return_value = json.dumps({name: {"catalog": {"example": {}}} for name in rows})
    admin = AsyncMock()
    admin.get.return_value = httpx.Response(200, request=httpx.Request("GET", "http://internal"),
                                           json={"data": []})
    desired = {name: "replacement-" + name for name in reversed(rows)}
    request = dict(action="preview", keys=desired, require_all=True)
    for reason in ("catalog_loss", "catalog_failed"):
        async def catalog(client, key):
            if key.endswith("120"):
                if reason == "catalog_loss":
                    return {"other": {}}
                raise ValueError(key)
            return {"example": {}}
        monkeypatch.setattr(nolim, "catalog_for_key", catalog)
        with pytest.raises(rotation.Refused, match=reason + ": nolim-120") as error:
            await rotation.execute(request, redis, admin)
        assert "replacement" not in str(error.value)
    admin.patch.assert_not_called()


def test_invalid_slot_duplicate_and_foreign_credentials(rows, monkeypatch):
    for desired, strict in [
        ({"nolim-001": "next"}, True), ({"nolim-121": "next"}, False),
        ({"nolim-001": "old-2"}, False), ({"nolim-001": "dup", "nolim-002": "dup"}, False),
        ({}, False),
    ]:
        with pytest.raises(rotation.Refused):
            rotation.verify(rows, desired, strict)
    assert rotation.verify(rows, {"nolim-001": "old-1"}, False) == []
    monkeypatch.setattr(nolim, "_credential_key", lambda row: None)
    with pytest.raises(rotation.Refused, match="invalid"):
        rotation.verify(rows, {"nolim-001": "next"}, False)


@pytest.mark.asyncio
async def test_sealed_plan_and_operator_changes(rows, monkeypatch):
    desired = {"nolim-002": "new-value"}
    preflight = AsyncMock(return_value={"nolim-002": ["example"]})
    monkeypatch.setattr(rotation, "preflight", preflight)
    request = dict(keys=desired, require_all=False)
    state = await rotation.execute(dict(action="preview", **request), None, None)
    assert not any(value in json.dumps(state) for value in ("new-value", "old-", "operator"))
    for changed in ({"keys": {"nolim-002": "different"}}, {"require_all": True},
                    {"state": dict(state, changed=[])}):
        attempt = dict(action="begin", state=deepcopy(state), **request)
        with pytest.raises(rotation.Refused, match="preview"):
            await rotation.execute({**attempt, **changed}, None, None)
    rows["nolim-001"].updated_at += 1
    with pytest.raises(rotation.Refused, match="credential_changed"):
        await rotation.execute(dict(action="begin", state=state, **request), None, None)
    preflight.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmed_on_both_sides_of_an_ambiguous_write(rows, monkeypatch):
    desired = {name: "next-" + name for name in rows}
    monkeypatch.setattr(rotation, "preflight", AsyncMock(return_value={n: ["example"] for n in rows}))
    redis = AsyncMock()
    lock = AsyncMock()
    redis.lock = lambda *a, **kw: lock
    admin = AsyncMock()
    sent = []
    async def patch(url, json):
        name = url.rsplit("/", 1)[-1]
        sent.append(name)
        assert json["credential_info"] == rows[name].credential_info
        rows[name].credential_values = json["credential_values"]
        rows[name].updated_at += 1
        raise httpx.ReadTimeout("unknown outcome")

    admin.patch.side_effect = patch
    async def act(action, state=None):
        return await rotation.execute(dict(action=action, state=deepcopy(state), keys=desired,
                                           require_all=True), redis, admin)
    first = await act("begin", await act("preview"))
    assert first["batch"] == ["nolim-001"]
    await act("write", first)
    resumed = await act("write", await act("begin", first))
    assert sent == ["nolim-001"]
    monkeypatch.setattr(rotation, "visible", AsyncMock(return_value=False))
    with pytest.raises(rotation.Refused, match="pending"):
        await act("confirm", resumed)
    monkeypatch.setattr(rotation, "visible", AsyncMock(return_value=True))
    second = await act("confirm", resumed)
    assert second["batch"] == [f"nolim-{i:03}" for i in range(2, 6)]
    rows["nolim-003"].display_name = "manual"
    with pytest.raises(rotation.Refused, match="changed"):
        await act("write", second)
    assert sent == ["nolim-001"]


@pytest.mark.asyncio
async def test_publication_requires_the_live_revision_and_entire_catalog(rows):
    state = {"routes": {"nolim-001": "current"}, "catalogs": {"nolim-001": ["example", "other"]}}
    redis, admin = AsyncMock(), AsyncMock()
    redis.get.return_value = json.dumps({"nolim-001": dict(
        origin=rotation.origin(), version="current", catalog={"example": {}, "other": {}},
    )})
    for version, expected in (("old", False), ("current", True)):
        data = [{"model_info": {"id": "nolim-001-example", "ru_verified": "current"}},
                {"model_info": {"id": "nolim-001-other", "ru_verified": version}}]
        admin.get.return_value = httpx.Response(200, request=httpx.Request("GET", "http://internal"),
                                               json={"data": data})
        assert await rotation.visible(redis, admin, state) is expected


def test_batch_sizes_leave_a_slot_available():
    for slots, expected in [(2, [1, 1]), (6, [1, 4, 1]), (120, [1] + [4]*29 + [3])]:
        state = {"changed": list(range(slots)), "versions": list(range(slots)), "done": []}
        sizes = []
        while True:
            rotation.next_batch(state)
            if state["phase"] == "complete":
                break
            sizes.append(len(state["batch"]))
            state["done"].extend(state["batch"])
        assert sizes == expected
