"""Operator-only local commands run inside LiteLLM, not public HTTP endpoints."""

import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack

import httpx
from redis.asyncio import Redis

from litellm_guardrails.nolim import LIMIT_FIELDS, SLOT, revision
from litellm_guardrails.nolim_config import SELECTION, legacy_names, origin, selection
from litellm_guardrails.nolim_rotate import snapshot
from litellm_guardrails.nolim_sync import PREFIX, partition


async def inspect(redis, admin, rows, versions=None):
    schedule = json.loads(await redis.get(PREFIX + "schedule") or "{}")
    report = json.loads(await redis.get(PREFIX + "report") or "{}")
    response = await admin.get("/credentials")
    response.raise_for_status()
    slots = {r["credential_name"] for r in response.json()["credentials"]
             if SLOT.fullmatch(r["credential_name"])}
    managed, occupied = partition(rows)
    original = legacy_names()
    previous = selection()
    confirmed = {slot: entry for slot, entry in schedule.items() if entry.get("origin") == origin()
                 and entry.get("catalog") and not entry.get("failed") and entry["next"] > time.time()}
    listed = {name for entry in confirmed.values() for name in entry["catalog"]}
    aliases = {name for name in original if "clb-" + name in occupied}
    matched = aliases & listed
    conflicts = {name for name in listed if name.startswith(("clb-", "nolim-"))
                 or name in occupied and name not in aliases}
    ready = bool(slots) and slots == set(schedule) == set(confirmed)
    if versions is not None:
        ready = ready and versions == {slot: entry["version"] for slot, entry in confirmed.items()}
    expected = {(slot, name) for slot, entry in confirmed.items() for name in entry["catalog"]
                if name not in occupied}
    active = {(slot, name) for slot, models in managed.items() for name, row in models.items()
              if row["model_info"].get("ru_verified") == confirmed.get(slot, {}).get("version")}
    # OAuth aliases identify new overlaps only. Already transferred names
    # must still work when the operator removes the entire legacy pool.
    available = {name for slot, name in active & expected
                 if versions is None or versions.get(slot) == confirmed[slot]["version"]}
    unavailable = previous - available
    ready = (ready and not unavailable and not conflicts and active == expected and not previous.intersection(occupied)
             and all(entry.get("claimed") == sorted(previous) for entry in confirmed.values()))
    provided = {name for entry in confirmed.values() for name, info in entry["catalog"].items()
                if any(field in info for field in LIMIT_FIELDS)}
    methods = {name: sorted({method for entry in confirmed.values()
                             for method in entry["catalog"].get(name, {}).get("ru_advertised_endpoints", [])})
               for name in listed}
    return {
        "origin": origin(), "ready": ready, "slots": len(slots), "routes": len(active),
        "catalog_models": len(listed), "claimed": sorted(previous | matched),
        "pending": sorted(matched - previous), "legacy_only": sorted(aliases - matched - previous),
        "name_conflicts": sorted(conflicts), "models_with_limits": len(provided),
        "advertised_methods": methods,
        "unavailable": sorted(unavailable), "last_sync": report,
    }


async def operate(action):
    if os.getenv("OPENAI_NOLIM_ENABLED", "").lower() != "true":
        raise ValueError("NOLIM disabled")
    async with (
        Redis.from_url(os.environ["REDIS_URL"], socket_timeout=5) as redis,
        httpx.AsyncClient(base_url="http://127.0.0.1:4000", trust_env=False, timeout=15,
                          headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]}) as admin,
        AsyncExitStack() as stack,
    ):
        # A large sync may renew its lease for minutes. Only the operator
        # running the cutover knows the remaining budget across all replicas.
        lock = redis.lock(PREFIX + "leader", timeout=90, blocking=action != "status", blocking_timeout=60)
        if not await lock.acquire():
            if action == "status":
                return {"ready": False, "sync_in_progress": True}
            raise RuntimeError("Cannot acquire NOLIM drain lock")
        stack.push_async_callback(lock.release)
        result = await admin.get("/v1/model/info")
        result.raise_for_status()
        rows = result.json()["data"]
        if action == "status":
            return await inspect(redis, admin, rows, {n: revision(row) for n, row in snapshot().items()})
        if action != "drain" or not SELECTION.with_name("drain").is_file():
            raise ValueError("Drain requires a local stop marker")
        managed, _ = partition(rows)
        for models in managed.values():
            for row in models.values():
                await lock.reacquire()
                result = await admin.post("/model/delete", json={"id": row["model_info"]["id"]})
                result.raise_for_status()
        # Never switch the profile back on the basis of a stale router view.
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=8) as db:
            db.read_only = True
            if db.execute('SELECT 1 FROM "LiteLLM_ProxyModelTable" LIMIT 1').fetchone():
                raise ValueError("Review remaining database routes before rollback")
        await lock.reacquire()
        await redis.delete(PREFIX + "schedule", PREFIX + "withdrawn", PREFIX + "report")
        return {"removed": sum(map(len, managed.values()))}


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(operate(sys.argv[1]))))
    except Exception as exc:
        sys.exit("NOLIM control failed: " + type(exc).__name__)
