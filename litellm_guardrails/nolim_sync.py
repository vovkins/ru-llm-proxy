"""Reconcile operator-owned credentials and the provider's model inventory."""

import asyncio
import contextlib
import json
import logging
import os
import time
import zlib

import httpx
from redis.asyncio import Redis

from litellm_guardrails.nolim import SLOT, _registry, fetch_catalog, revision
from litellm_guardrails.nolim_config import OWNER, PREFIX, SELECTION, legacy_names, origin, selection


logger = logging.getLogger(__name__)
INTERVAL = 30
REFRESH = 6 * 3600
CATALOG_CONCURRENCY = 4
RESERVED = {"standard", "openai", "zai", "openai-nolim", "openai-clb", "all-proxy-models"}


def deployment(slot, name, base, version, limits, legacy=False):
    return {
        "model_name": name,
        "litellm_params": {
            "model": "openai/" + name,
            "api_base": base,
            "litellm_credential_name": slot,
        },
        "model_info": {
            "id": slot + "-" + name,
            "ru_managed_by": OWNER,
            "base_model": name,
            "ru_verified": version,
            "access_groups": ["openai-nolim", "standard"] + (["openai"] if legacy else []),
            **limits,
        },
    }


def partition(rows):
    managed, occupied = {}, set(RESERVED)
    for row in rows:
        params = row["litellm_params"]
        slot = params.get("litellm_credential_name") or ""
        info = row["model_info"]
        name = row["model_name"]
        # /v1/model/info masks sensitive parameters even for proxy_admin.
        if (info.get("ru_managed_by") == OWNER and info.get("db_model") is True
                and SLOT.fullmatch(slot) and info["id"] == slot + "-" + name
                and "openai-nolim" in (info.get("access_groups") or [])):
            managed.setdefault(slot, {})[name] = row
        else:
            occupied.add(name)
    return managed, occupied


def inventory(previous, listing, missing):
    """Confirm a disappearance on two successful, nonempty listings."""
    candidates = previous - listing
    keep = candidates - set(missing)
    return listing | keep, sorted(keep)


async def catalogues(lock, client, due, versions, state, now):
    """Bound both work in flight and elapsed time between lease renewals."""
    async def load(slot):
        old = state.get(slot, {})
        if (old.get("version") == versions[slot] and old.get("origin") == origin()
                and old.get("catalog") and old["next"] > now):
            return old["catalog"], True
        return await asyncio.wait_for(fetch_catalog(client, slot), timeout=15), False

    ordered = sorted(due)
    for i in range(0, len(ordered), CATALOG_CONCURRENCY):
        await lock.reacquire()
        batch = ordered[i:i + CATALOG_CONCURRENCY]
        results = await asyncio.gather(*(load(slot) for slot in batch), return_exceptions=True)
        for slot, result in zip(batch, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            yield slot, result


async def slots():
    rows = await _registry().table.find_many(where={"credential_name": {"startsWith": "nolim-"}})
    return {r.credential_name: revision(r)
            for r in rows if SLOT.fullmatch(r.credential_name)}


class Reconciler:
    def __init__(self, redis, admin, provider, legacy=(), claimed=()):
        self.redis = redis
        self.admin = admin
        self.provider = provider
        self.base = os.environ["OPENAI_NOLIM_BASE_URL"]
        self.legacy = frozenset(legacy)
        self.claimed = sorted(claimed)

    async def tick(self):
        lock = self.redis.lock(PREFIX + "leader", timeout=90, blocking=False)
        if not await lock.acquire():
            return
        try:
            if SELECTION.with_name("drain").exists():
                return
            await self.reconcile(lock)
        finally:
            if await lock.owned():
                await lock.release()

    async def reconcile(self, lock):
        versions = await slots()
        raw = await self.redis.get(PREFIX + "schedule")
        state = json.loads(raw) if raw else {}
        now = time.time()
        due = {name for name, version in versions.items()
               if state.get(name, {}).get("version") != version or state[name]["next"] <= now
               or state[name].get("origin") != origin() or state[name].get("claimed") != self.claimed}
        if raw and not due and set(state) == set(versions):
            return
        response = await self.admin.get("/v1/model/info")
        response.raise_for_status()
        current, occupied = partition(response.json()["data"])
        desired = {name: set(current.get(name, ())) for name in versions}
        updates = {}
        schedule = {name: entry for name, entry in state.items() if name in versions}
        failures = conflicts = added = removed = updated = 0

        async for slot, result in catalogues(lock, self.provider, due, versions, state, now):
            old = state.get(slot, {})
            if old.get("version") != versions[slot] or old.get("origin") != origin():
                old = {}
            # A name blocked by a local conflict can also be in "missing",
            # but the provider still listed it. It is not evidence of withdrawal.
            absent = set(old.get("missing", ())) - old.get("catalog", {}).keys()
            if isinstance(result, Exception):
                # Do not log the provider body or an exception containing a URL.
                logger.warning("nolim_listing_failed slot=%s error=%s", slot, type(result).__name__)
                failures += 1
                schedule[slot] = {"origin": origin(), "version": versions[slot], "claimed": self.claimed,
                                  "next": now + 300, "failed": True, "missing": sorted(absent)}
                continue
            listing, cached = result
            blocked = {name for name in listing if name in occupied or name.startswith(("clb-", "nolim-"))}
            conflicts += len(blocked)
            accepted = set(listing) - blocked
            # Replaying the same snapshot on cutover is not a second listing.
            pending = () if cached else absent | blocked.intersection(old.get("missing", ()))
            desired[slot], missing = inventory(desired[slot], accepted, pending)
            withdrawn = old.get("withdrawn", []) if cached else sorted(absent - listing.keys())
            for name in accepted:
                updates[slot, name] = deployment(slot, name, self.base, versions[slot],
                                                 listing[name], name in self.legacy)
            schedule[slot] = {
                "version": versions[slot], "missing": missing, "withdrawn": withdrawn, "catalog": listing,
                "origin": origin(), "claimed": self.claimed,
                "next": old["next"] if cached else now + REFRESH + zlib.crc32(slot.encode()) % 900,
            }

        # A credential may have changed while the upstream request was in flight.
        if versions != await slots():
            return
        for slot in sorted(set(current) | set(desired)):
            before, after = set(current.get(slot, {})), desired.get(slot, set())
            for name in sorted(after - before):
                await lock.reacquire()
                result = await self.admin.post("/model/new", json=updates[slot, name])
                result.raise_for_status()
                added += 1
            for name in sorted(after & before):
                target = updates.get((slot, name))
                if not target:
                    continue
                row = current[slot][name]
                info = target["model_info"]
                # PATCH only supplied fields: missing metadata must not erase a
                # previously verified limit or unrelated operator settings.
                change = {k: v for k, v in info.items() if row["model_info"].get(k) != v}
                params = {k: v for k, v in target["litellm_params"].items()
                          if row["litellm_params"].get(k) != v}
                if not change and not params:
                    continue
                await lock.reacquire()
                patch = {"model_info": {"id": info["id"], **change}}
                if params:
                    patch["litellm_params"] = params
                result = await self.admin.patch(f"/model/{info['id']}/update", json=patch)
                result.raise_for_status()
                updated += 1
            for name in sorted(before - after):
                await lock.reacquire()
                result = await self.admin.post("/model/delete", json={"id": slot + "-" + name})
                result.raise_for_status()
                removed += 1
        # Publish only after all mutations succeeded. Routing needs the small
        # withdrawal index, not a copy of the whole catalogue on every call.
        withdrawn_routes = {}
        for slot, entry in schedule.items():
            for name in entry.get("withdrawn", ()):
                route = f"{slot}:{entry['version']}:{entry['origin']}"
                withdrawn_routes.setdefault(name, {})[route] = entry["next"]
        await lock.reacquire()
        await self.redis.mset({PREFIX + "schedule": json.dumps(schedule),
                               PREFIX + "withdrawn": json.dumps(withdrawn_routes)})
        await self.redis.set(PREFIX + "report", json.dumps({
            "time": int(time.time()), "slots": len(versions), "added": added, "updated": updated,
            "removed": removed, "conflicts": conflicts, "failures": failures,
            "seconds": round(time.time() - now, 3),
        }))
        logger.info("nolim_sync slots=%d added=%d updated=%d removed=%d failures=%d conflicts=%d seconds=%.2f",
                    len(versions), added, updated, removed, failures, conflicts, time.time() - now)


async def run():
    async with (
        Redis.from_url(os.environ["REDIS_URL"], socket_timeout=5, socket_connect_timeout=5) as redis,
        Redis.from_url(os.environ["REDIS_URL"], socket_timeout=INTERVAL + 5,
                       socket_connect_timeout=5) as signals,
        httpx.AsyncClient(base_url="http://127.0.0.1:4000", trust_env=False, timeout=15,
                          headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]}) as admin,
        httpx.AsyncClient(timeout=10, follow_redirects=False) as provider,
    ):
        sync = Reconciler(redis, admin, provider, legacy_names(), selection())
        # The CLI starts listening only after the lifespan handshake returns.
        await asyncio.sleep(2)
        while True:
            try:
                await sync.tick()
            except Exception as exc:
                logger.warning("nolim_sync_failed error=%s", type(exc).__name__)
            # A rotation can request the next tick without waiting a full period.
            # The leader lock and ordinary periodic reconciliation still apply.
            try:
                await signals.blpop(PREFIX + "wake", timeout=INTERVAL)
            except Exception:
                await asyncio.sleep(INTERVAL)


class NolimLifespan:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            return await self.app(scope, receive, send)
        task = None

        async def emit(message):
            nonlocal task
            await send(message)
            if message["type"] == "lifespan.startup.complete":
                task = asyncio.create_task(run(), name="nolim-sync")

        async def stop():
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        async def incoming():
            message = await receive()
            if message["type"] == "lifespan.shutdown":
                await stop()
            return message

        try:
            await self.app(scope, incoming, emit)
        finally:
            await stop()
