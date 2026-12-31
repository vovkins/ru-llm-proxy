import asyncio
import json
import sys
import time
import tracemalloc
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from litellm_guardrails import nolim_sync as sync
from litellm_guardrails import nolim_admin
from litellm_guardrails.nolim_config import check_database, configure


BASE = "https://provider.example/v1"
SLOT = "nolim-003"


def row(slot=SLOT, name="example"):
    result = sync.deployment(slot, name, BASE, "1", {})
    result["model_info"]["db_model"] = True
    return result


def test_partition_uses_explicit_ownership_not_a_masked_setting():
    managed, _ = sync.partition([row()])
    assert managed == {SLOT: {"example": row()}}
    for key, value in (("ru_managed_by", None), ("id", "manual"),
                       ("access_groups", ["other"]), ("db_model", False)):
        manual = row()
        manual["model_info"][key] = value
        managed, occupied = sync.partition([manual])
        assert not managed and "example" in occupied


def test_opt_in_profile_disables_stock_refresh_without_client_key_flag():
    other = {"model_name": "legacy", "litellm_params": {"model": "openai/legacy"}}
    config = configure({"model_list": [other], "general_settings": {},
                        "litellm_settings": {"callbacks": ["existing"]}})
    assert config["general_settings"] == {"store_model_in_db": True, "disable_model_info_refresh": True}
    assert config["model_list"][0]["model_name"] == "legacy"
    assert config["litellm_settings"]["callbacks"] == ["litellm_guardrails.nolim.guard", "existing"]
    assert "use_clientside_credentials" not in row()["litellm_params"]


@pytest.mark.parametrize("keys,records,allow", [
    ([], [], True),
    ([("auto_router_tuning_baseline_v3",)], [], True),
    ([("router_settings",)], [], False),
    ([("guardrails",)], [], False),
    ([], [("private", "other", {})], False),
    ([], [("example", SLOT + "-example", {"ru_managed_by": sync.OWNER})], True),
    ([], [("reserved", SLOT + "-reserved", {"ru_managed_by": sync.OWNER})], False),
])
def test_preflight_does_not_activate_foreign_db_routes_or_settings(monkeypatch, keys, records, allow):
    driver = MagicMock()
    conn = driver.connect.return_value.__enter__.return_value
    conn.execute.side_effect = [
        [("LiteLLM_ProxyModelTable",), ("LiteLLM_Config",)], keys, records,
    ]
    monkeypatch.setenv("DATABASE_URL", "test-only")
    monkeypatch.setitem(sys.modules, "psycopg", driver)
    config = {"model_list": [{"model_name": "reserved", "litellm_params": {}}]}
    if allow:
        check_database(config, set())
    else:
        with pytest.raises(ValueError, match="Review"):
            check_database(config, set())
    assert conn.read_only is True
    assert all(call.args[0].startswith("SELECT ") for call in conn.execute.call_args_list)


def test_confirm_disappearance():
    keep, pending = sync.inventory({"old", "existing"}, {"existing", "new"}, [])
    assert keep == {"old", "existing", "new"} and pending == ["old"]
    assert sync.inventory(keep, {"new", "existing"}, pending) == ({"new", "existing"}, [])
    assert sync.inventory(keep, keep, pending) == (keep, [])


def test_only_confirmed_names_move_to_nolim():
    def legacy(name):
        return {"model_name": name, "litellm_params": {"model": "openai/" + name,
                "api_key": "os.environ/CODEX_LB_API_KEY", "api_base": "os.environ/CODEX_LB_BASE_URL"},
                "model_info": {"id": "old-" + name, "access_groups": ["openai", "standard"]}}

    data = {"model_list": [legacy("first"), legacy("second")], "general_settings": {},
            "litellm_settings": {"callbacks": []}}
    configured = configure(data, {"first"})
    items = {row["model_name"]: row for row in configured["model_list"]}
    assert set(items) == {"clb-first", "clb-second", "second"}
    assert items["clb-first"]["litellm_params"]["model"] == "openai/first"
    assert items["clb-first"]["model_info"]["access_groups"] == ["openai-clb", "standard"]
    assert "openai" in items["second"]["model_info"]["access_groups"]
    assert "openai" in sync.deployment(SLOT, "first", BASE, "1", {}, True)["model_info"]["access_groups"]
    assert "openai" not in sync.deployment(SLOT, "new", BASE, "1", {})["model_info"]["access_groups"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2, 3, 100])
async def test_simulated_catalog_scale_and_successor_after_lease_loss(monkeypatch, count):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    versions = {f"nolim-{i:03}": "1" for i in range(count)}
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value=versions))
    listing = {f"model-{i}": {"max_tokens": 128000} for i in range(21)}
    fetch = AsyncMock(return_value=listing)
    monkeypatch.setattr(sync, "fetch_catalog", fetch)
    records = {}
    redis = AsyncMock()
    redis.get.return_value = None
    added = 0

    class Lease:
        lost = False

        async def reacquire(self):
            if self.lost:
                raise RuntimeError("lost")

    lease = Lease()

    def serve(request):
        nonlocal added
        if request.method == "GET":
            return httpx.Response(200, json={"data": list(records.values())})
        if added == 2 and not lease.lost:
            lease.lost = True
        assert request.method == "POST" and request.url.path == "/model/new"
        data = json.loads(request.content)
        info = data["model_info"]
        assert info["id"] not in records
        info["db_model"] = True
        records[info["id"]] = data
        added += 1
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(RuntimeError, match="lost"):
            await sync.Reconciler(redis, client, None).reconcile(lease)
        assert added == 3
        redis.mset.assert_not_called()
        redis.set.assert_not_called()
        successor = sync.Reconciler(redis, client, None)
        start = time.monotonic()
        tracemalloc.start()
        try:
            await successor.reconcile(Lease())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        print(f"{count} slots, {added} routes, {time.monotonic()-start:.3f}s, {peak/2**20:.2f} MiB Python")
        assert added == len(records) == count * 21
        redis.get.return_value = redis.mset.await_args.args[0][sync.PREFIX + "schedule"]
        await successor.reconcile(Lease())
        assert added == count * 21 and fetch.await_count == count * 2


@pytest.mark.asyncio
async def test_reconcile_uses_difference_and_removes_only_revoked_slots(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    records = {}
    versions = {SLOT: "1"}
    async def slots():
        return versions.copy()

    listing = AsyncMock(return_value={"example": {}, "image": {}})
    monkeypatch.setattr(sync, "slots", slots)
    monkeypatch.setattr(sync, "fetch_catalog", listing)
    redis = AsyncMock()
    redis.get.return_value = None
    requests = []

    def serve(request):
        if request.url.path == "/v1/model/info":
            return httpx.Response(200, json={"data": list(records.values())})
        data = json.loads(request.content)
        requests.append(request.url.path)
        if request.url.path == "/model/new":
            assert data["model_info"]["id"] not in records
            data["model_info"]["db_model"] = True
            records[data["model_info"]["id"]] = data
        elif request.method == "PATCH":
            record = records[data["model_info"]["id"]]
            record["model_info"].update(data["model_info"])
        else:
            assert request.url.path == "/model/delete"
            del records[data["id"]]
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(serve)) as client:
        worker = sync.Reconciler(redis, client, None)

        async def tick():
            await worker.reconcile(AsyncMock())
            redis.get.return_value = redis.mset.await_args.args[0][sync.PREFIX + "schedule"]

        await tick()
        await tick()
        assert requests == ["/model/new"] * 2 and listing.await_count == 1
        version = SLOT + "-example"
        for limit in (9000, 9000, 4000, None):
            listing.return_value["example"] = {"max_tokens": limit} if limit else {}
            redis.get.return_value = None
            await tick()
        assert records[version]["model_info"]["max_tokens"] == 4000
        assert requests == ["/model/new"] * 2 + [f"/model/{version}/update"] * 2
        requests.clear()
        versions["nolim-005"] = "2"
        listing.return_value = {"image": {}}
        await tick()
        assert len(records) == 3
        versions[SLOT] = "rotated"
        listing.side_effect = TimeoutError
        await tick()
        assert len(records) == 3
        del versions[SLOT]
        await tick()
        assert list(records) == ["nolim-005-image"]
        assert requests == ["/model/new"] + ["/model/delete"] * 2


@pytest.mark.asyncio
async def test_withdraw_only_after_two_distinct_listings_and_successful_delete(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value={SLOT: "1"}))
    listing = AsyncMock(return_value={"image": {}})
    monkeypatch.setattr(sync, "fetch_catalog", listing)
    redis, admin = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    rows = [row(), row(name="image")]
    admin.get.return_value = httpx.Response(200, json={"data": rows}, request=httpx.Request("GET", BASE))
    worker = sync.Reconciler(redis, admin, None)

    async def tick(refresh=True):
        await worker.reconcile(AsyncMock())
        values = redis.mset.await_args.args[0]
        state = json.loads(values[sync.PREFIX + "schedule"])
        if refresh:
            state[SLOT]["next"] = 0
        redis.get.return_value = json.dumps(state)
        return json.loads(values[sync.PREFIX + "withdrawn"])

    assert await tick(refresh=False) == {}
    worker.claimed = ["image"]
    assert await tick() == {}
    listing.assert_awaited_once()
    admin.post.assert_not_awaited()
    admin.post.side_effect = OSError("delete failed")
    with pytest.raises(OSError):
        await tick()
    assert redis.mset.await_count == 2
    admin.post.side_effect = None
    admin.post.return_value = httpx.Response(200, request=httpx.Request("POST", BASE))
    withdrawn = await tick(refresh=False)
    route = f"{SLOT}:1:{sync.origin()}"
    assert withdrawn["example"][route] > time.time()
    assert set(withdrawn) == {"example"}
    admin.get.return_value = httpx.Response(200, json={"data": rows[1:]}, request=httpx.Request("GET", BASE))
    worker.claimed = []
    assert await tick() == withdrawn
    listing.return_value = {"image": {}, "example": {}}
    assert await tick() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["conflict", "other_origin", "other_version"])
async def test_first_absence_is_not_proof_of_withdrawal(monkeypatch, before):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value={SLOT: "1"}))
    monkeypatch.setattr(sync, "fetch_catalog", AsyncMock(return_value={"image": {}}))
    old = {"version": "1", "next": 0, "origin": sync.origin(), "catalog": {"image": {}},
           "missing": ["example"], "claimed": []}
    if before == "conflict":
        old["catalog"]["example"] = {}
    elif before == "other_origin":
        old["origin"] = "old"
    else:
        old["version"] = "old"
    redis, admin = AsyncMock(), AsyncMock()
    redis.get.return_value = json.dumps({SLOT: old})
    admin.get.return_value = httpx.Response(200, json={"data": [row(), row(name="image")]},
                                           request=httpx.Request("GET", BASE))
    await sync.Reconciler(redis, admin, None).reconcile(AsyncMock())
    admin.post.assert_not_awaited()
    values = redis.mset.await_args.args[0]
    assert json.loads(values[sync.PREFIX + "schedule"])[SLOT]["missing"] == ["example"]
    assert json.loads(values[sync.PREFIX + "withdrawn"]) == {}


@pytest.mark.asyncio
async def test_lease_loss_aborts_mutations_and_does_not_commit_schedule(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value={SLOT: "1"}))
    monkeypatch.setattr(sync, "fetch_catalog", AsyncMock(return_value={"example": {}}))
    redis, admin, lock = AsyncMock(), AsyncMock(), AsyncMock()
    redis.get.return_value = None
    admin.get.return_value = httpx.Response(200, json={"data": []}, request=httpx.Request("GET", BASE))
    lock.reacquire.side_effect = [True, RuntimeError("lost")]
    with pytest.raises(RuntimeError, match="lost"):
        await sync.Reconciler(redis, admin, None).reconcile(lock)
    admin.post.assert_not_called()
    redis.mset.assert_not_called()
    redis.set.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
async def test_catalogue_failure_neither_creates_slot_nor_removes_working_models(monkeypatch, status):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value={SLOT: "1", "nolim-004": "2"}))
    redis, admin = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    admin.get.return_value = httpx.Response(200, json={"data": [row()]}, request=httpx.Request("GET", BASE))
    monkeypatch.setattr("litellm_guardrails.nolim.active_key", AsyncMock(return_value="synthetic"))
    transport = httpx.MockTransport(lambda _: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as client:
        await sync.Reconciler(redis, admin, client).reconcile(AsyncMock())
    assert json.loads(redis.set.call_args.args[1])["failures"] == 2
    admin.post.assert_not_called()
    admin.patch.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_batches_reuse_catalog_without_advancing_removal(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    versions = {f"nolim-{i:03}": "1" for i in range(10)}
    active = peak = 0

    async def read(client, slot):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if slot == SLOT:
            raise AssertionError("cached slot must not be polled")
        return {"new": {}}

    monkeypatch.setattr(sync, "fetch_catalog", read)
    state = {SLOT: {"version": "1", "origin": sync.origin(), "next": time.time() + 900,
                    "claimed": [], "catalog": {"new": {}}, "missing": ["example"]}}
    monkeypatch.setattr(sync, "slots", AsyncMock(return_value=versions))
    redis, admin = AsyncMock(), AsyncMock()
    redis.get.return_value = json.dumps(state)
    admin.get.return_value = httpx.Response(200, json={"data": [row()]}, request=httpx.Request("GET", BASE))
    admin.post.return_value = httpx.Response(200, request=httpx.Request("POST", BASE))
    await sync.Reconciler(redis, admin, None, claimed={"new"}).reconcile(AsyncMock())
    assert peak == 4
    assert [c.args[0] for c in admin.post.call_args_list] == ["/model/new"] * 10
    saved = json.loads(redis.mset.await_args.args[0][sync.PREFIX + "schedule"])
    assert saved[SLOT]["missing"] == ["example"]
    assert saved[SLOT]["next"] == state[SLOT]["next"]


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_operator_status_only_proposes_real_overlap(monkeypatch, oauth):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(nolim_admin, "legacy_names", lambda: {"example", "other"})
    monkeypatch.setattr(nolim_admin, "selection", set)
    redis, admin = AsyncMock(), AsyncMock()
    admin.get.return_value = httpx.Response(
        200, json={"credentials": [{"credential_name": SLOT}]}, request=httpx.Request("GET", BASE))
    state = {SLOT: {"version": "1", "origin": sync.origin(), "next": time.time() + 900,
                    "claimed": [], "catalog": {"example": {"max_tokens": 4096}}}}
    redis.get.side_effect = [json.dumps(state), None]
    data = [row()]
    if oauth:
        data = [{"model_name": n, "model_info": {}, "litellm_params": {}}
                for n in ("example", "other", "clb-example", "clb-other")]
    result = await nolim_admin.inspect(redis, admin, data)
    assert result["ready"] and result["models_with_limits"] == 1
    assert result["pending"] == (["example"] if oauth else [])
    assert result["legacy_only"] == (["other"] if oauth else [])
    assert result["advertised_methods"] == {"example": []}
    redis.get.side_effect = [json.dumps(state), None]
    stale = await nolim_admin.inspect(redis, admin, data, {SLOT: "rotated"})
    assert not stale["ready"]


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize("present", [False, True])
async def test_claimed_name_requires_verified_route_not_oauth_alias(monkeypatch, oauth, present):
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", BASE)
    monkeypatch.setattr(nolim_admin, "legacy_names", lambda: {"example"})
    monkeypatch.setattr(nolim_admin, "selection", lambda: {"example"})
    redis, admin = AsyncMock(), AsyncMock()
    admin.get.return_value = httpx.Response(
        200, json={"credentials": [{"credential_name": SLOT}]}, request=httpx.Request("GET", BASE))
    name = "example" if present else "other"
    state = {SLOT: {"version": "1", "origin": sync.origin(), "next": time.time() + 900,
                    "claimed": ["example"], "catalog": {name: {}}}}
    data = [row(name=name)]
    if oauth:
        data.append({"model_name": "clb-example", "model_info": {}, "litellm_params": {}})
    redis.get.side_effect = [json.dumps(state), None] * 2
    result = await nolim_admin.inspect(redis, admin, data, {SLOT: "1"})
    assert result["claimed"] == ["example"] and not result["pending"]
    assert result["ready"] is present
    assert result["unavailable"] == ([] if present else ["example"])
    data[0]["model_info"]["ru_verified"] = "old"
    stale = await nolim_admin.inspect(redis, admin, data, {SLOT: "1"})
    assert not stale["ready"] and stale["unavailable"] == ["example"]


@pytest.mark.asyncio
async def test_status_reports_busy_without_waiting_or_swallowing_lock_errors(monkeypatch):
    monkeypatch.setenv("OPENAI_NOLIM_ENABLED", "true")
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test")
    redis = MagicMock()
    redis.__aenter__.return_value = redis
    lock = redis.lock.return_value = AsyncMock()
    monkeypatch.setattr(nolim_admin.Redis, "from_url", lambda *a, **kw: redis)
    client = MagicMock()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client)
    lock.acquire.return_value = False
    assert await nolim_admin.operate("status") == {"ready": False, "sync_in_progress": True}
    assert redis.lock.call_args.kwargs["blocking"] is False
    client.__aenter__.return_value.get.assert_not_called()
    lock.release.assert_not_awaited()
    lock.acquire.side_effect = OSError("redis failed")
    with pytest.raises(OSError, match="redis failed"):
        await nolim_admin.operate("status")
    lock.acquire.side_effect = None
    lock.acquire.return_value = True
    client.__aenter__.return_value.get = AsyncMock(side_effect=OSError("admin failed"))
    with pytest.raises(OSError, match="admin failed"):
        await nolim_admin.operate("status")
    lock.release.assert_awaited_once()


@pytest.mark.asyncio
async def test_standard_lifespan_and_shutdown(monkeypatch):
    events = []
    started = asyncio.Event()

    async def background():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("stopped")

    async def app(scope, receive, send):
        await send({"type": "lifespan.startup.complete"})
        await asyncio.wait_for(started.wait(), timeout=2)
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    async def emit(message):
        events.append(message["type"])

    monkeypatch.setattr(sync, "run", background)
    await sync.NolimLifespan(app)(
        {"type": "lifespan"}, AsyncMock(return_value={"type": "lifespan.shutdown"}), emit)
    assert events == ["lifespan.startup.complete", "stopped", "lifespan.shutdown.complete"]
