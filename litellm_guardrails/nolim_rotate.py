"""Operator-only rotation. Credentials enter via stdin and never leave this process."""

import asyncio
import hashlib
import hmac
import json
import os
import sys
from types import SimpleNamespace

import httpx
from redis.asyncio import Redis

from .nolim_config import origin


class Refused(Exception):
    """Only static diagnostics and canonical managed slot names may be returned."""


def digest(*args):
    body = json.dumps(args, separators=(",", ":"), sort_keys=True).encode()
    return hmac.new(os.environ["LITELLM_SALT_KEY"].encode(),
                    b"nolim-rotate-v1:" + body, hashlib.sha256).hexdigest()


def snapshot():
    import psycopg
    from psycopg.rows import class_row

    from .nolim import SLOT

    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=8,
                         row_factory=class_row(SimpleNamespace)) as db:
        db.read_only = True
        rows = db.execute("""
            SELECT credential_name, credential_id, display_name, credential_info,
                   credential_values, updated_at
            FROM "LiteLLM_CredentialsTable" WHERE credential_name LIKE 'nolim-%'
        """)
        return {row.credential_name: row for row in rows if SLOT.fullmatch(row.credential_name)}


def stamp(row):
    return digest(row.credential_id, row.display_name, row.credential_info)


def version(row):
    return digest(stamp(row), str(row.updated_at), row.credential_values)


def verify(rows, desired, require_all, state=None):
    from .nolim import _credential_key

    if not desired or not desired.keys() <= rows.keys() or (require_all and rows.keys() != desired.keys()):
        raise Refused("slot_set_mismatch")
    existing = {}
    for name, row in rows.items():
        value = _credential_key(row)
        if not value or value in existing:
            raise Refused("invalid_or_duplicate_credential: " + name)
        existing[value] = name
    if len(set(desired.values())) != len(desired):
        raise Refused("duplicate_input")
    for name, value in desired.items():
        if existing.get(value, name) != name:
            raise Refused("already_used: " + name)
    changed = sorted(name for name, value in desired.items() if value not in existing)
    if state is not None:
        if rows.keys() != state["versions"].keys():
            raise Refused("pool_changed")
        for name, row in rows.items():
            if version(row) == state["versions"][name]:
                continue
            # A killed invocation may have committed a PATCH but not its checkpoint.
            if (state["phase"] != "writing" or name not in state["batch"]
                    or name in changed or stamp(row) != state["owners"][name]):
                raise Refused("credential_changed: " + name)
    return changed


async def preflight(redis, admin, desired, changed):
    from .nolim import catalog_for_key
    from .nolim_sync import CATALOG_CONCURRENCY, PREFIX, partition

    schedule = json.loads(await redis.get(PREFIX + "schedule") or "{}")
    result = await admin.get("/v1/model/info")
    result.raise_for_status()
    managed, occupied = partition(result.json()["data"])
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as provider:
        async def inspect(name):
            entry = schedule.get(name, {})
            known = set(entry.get("catalog", {})) | set(entry.get("missing", ()))
            known.update(managed.get(name, {}))
            if not known or entry.get("origin", origin()) != origin():
                raise Refused("catalog_unconfirmed: " + name)
            try:
                listing = await asyncio.wait_for(catalog_for_key(provider, desired[name]), 15)
            except Exception:
                raise Refused("catalog_failed: " + name) from None
            if not known <= listing.keys():
                raise Refused("catalog_loss: " + name)
            if any(model in occupied or model.startswith(("clb-", "nolim-")) for model in listing):
                raise Refused("catalog_conflict: " + name)
            return name, sorted(listing)

        catalogs = {}
        for i in range(0, len(changed), CATALOG_CONCURRENCY):
            catalogs.update(await asyncio.gather(*(inspect(n) for n in changed[i:i + CATALOG_CONCURRENCY])))
        return catalogs


def next_batch(state):
    remaining = [n for n in state["changed"] if n not in state["done"]]
    count = min(4, max(1, len(state["versions"]) - 1)) if state["done"] else 1
    state["batch"] = remaining[:count]
    state["phase"] = "writing" if remaining else "complete"


async def submit(redis, admin, desired, state):
    from .nolim import revision
    from .nolim_sync import PREFIX

    # Serialize PATCH against reconciliation, never against the entire rollout.
    async with redis.lock(PREFIX + "leader", timeout=90, blocking_timeout=60) as lock:
        for name in state["batch"]:
            rows = snapshot()
            if name not in verify(rows, desired, False, state):
                continue
            await lock.reacquire()
            try:
                result = await admin.patch("/credentials/" + name, json={
                    "credential_info": rows[name].credential_info,
                    "credential_values": {"api_key": desired[name]},
                })
                result.raise_for_status()
            except httpx.HTTPError:
                # Never replay an ambiguous write. Read the authoritative record.
                pass
            if name in verify(snapshot(), desired, False, state):
                raise Refused("write_unconfirmed: " + name)
        rows = snapshot()
        if set(verify(rows, desired, False, state)).intersection(state["batch"]):
            raise Refused("batch_incomplete")
        state["versions"].update({n: version(rows[n]) for n in state["batch"]})
        state["routes"] = {n: revision(rows[n]) for n in state["batch"]}
        state["phase"] = "waiting"
    await redis.lpush(PREFIX + "wake", "rotate")
    await redis.expire(PREFIX + "wake", 60)


async def visible(redis, admin, state):
    # Keep this path lightweight: it runs independently on every replica.
    schedule = json.loads(await redis.get("ru:nolim:v1:schedule") or "{}")
    for name, expected in state["routes"].items():
        current = schedule.get(name, {})
        if current.get("version") != expected or current.get("origin") != origin():
            return False
        if current.get("failed") or sorted(current.get("catalog", {})) != state["catalogs"][name]:
            raise Refused("catalog_changed: " + name)
    result = await admin.get("/v1/model/info")
    result.raise_for_status()
    routes = {row["model_info"]["id"]: row["model_info"].get("ru_verified")
              for row in result.json()["data"]}
    return all(routes.get(name + "-" + model) == expected
               for name, expected in state["routes"].items() for model in state["catalogs"][name])


async def execute(request, redis, admin):
    action = request["action"]
    if action == "probe":
        return {"visible": await visible(redis, admin, request["state"])}
    desired, strict = request["keys"], request["require_all"]
    rows = snapshot()
    state = request.get("state")
    if action != "preview":
        if not state or not hmac.compare_digest(
            state.pop("seal"), digest(origin(), desired, strict, state)
        ):
            raise Refused("preview_required_or_changed")
    changed = verify(rows, desired, strict, state)
    if action == "preview":
        state = {
            "versions": {n: version(row) for n, row in rows.items()},
            "owners": {n: stamp(rows[n]) for n in changed},
            "changed": changed, "done": [], "batch": [], "phase": "preview",
            "catalogs": await preflight(redis, admin, desired, changed),
        }
    elif action == "begin":
        catalogs = await preflight(redis, admin, desired, changed)
        if any(state["catalogs"].get(n) != models for n, models in catalogs.items()):
            raise Refused("catalog_changed")
        if state["phase"] == "preview":
            next_batch(state)
    elif action == "write" and state["phase"] == "writing":
        await submit(redis, admin, desired, state)
    elif action == "confirm" and state["phase"] == "waiting":
        if not await visible(redis, admin, state):
            raise Refused("synchronization_pending")
        state["done"].extend(state["batch"])
        state.pop("routes")
        next_batch(state)
    else:
        raise Refused("invalid_phase")
    state["seal"] = digest(origin(), desired, strict, state)
    return state


async def receive():
    if os.getenv("OPENAI_NOLIM_ENABLED", "").lower() != "true":
        raise Refused("disabled")
    async with (
        Redis.from_url(os.environ["REDIS_URL"], socket_timeout=5) as redis,
        httpx.AsyncClient(base_url="http://127.0.0.1:4000", trust_env=False, timeout=15,
                          headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]}) as admin,
    ):
        for line in sys.stdin:
            reply = await execute(json.loads(line), redis, admin)
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(receive())
    except Refused as error:
        print(json.dumps({"error": str(error)}))
    except Exception:
        print(json.dumps({"error": "rotation_failed"}))
