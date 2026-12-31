"""Atomic state contract against an explicitly selected disposable Redis."""

import asyncio
import json
import statistics
import sys
import time
import unittest
import uuid
from unittest.mock import AsyncMock

import redis.asyncio as redis

from litellm_guardrails.session_affinity import GLM_ROUTES, Session, TTL
from litellm_guardrails.nolim_policy import Budget, Limits, Policy, exhausted, scopes
from litellm_guardrails.responses_state import (
    KEY_PREFIX, MAX_MAPPING_BYTES, MAX_OWNER_BYTES, MAX_OWNER_REFERENCES,
    ResponsesStateError, ResponsesStateStore,
)


class StateContract(unittest.IsolatedAsyncioTestCase):
    redis_url = None

    async def asyncSetUp(self):
        self.client = redis.from_url(self.redis_url, decode_responses=True, socket_timeout=2)
        await self.client.ping()
        self.store = ResponsesStateStore(self.client, b"test-only-state-salt", 3600)
        self.owner = self.store.owner("synthetic-key-" + uuid.uuid4().hex)

    async def asyncTearDown(self):
        if hasattr(self, "pin_key"):
            await self.client.delete(self.pin_key)
        await self.client.delete(KEY_PREFIX + self.owner)
        await self.client.aclose()

    async def test_session_race_cancellation_and_late_completion(self):
        routes = [f"nolim-00{i}:" + str(i) * 64 + ":" + "a" * 64 for i in (1, 2)]
        await self.check_session_race("model", routes)

    async def test_glm_race_cancellation_and_late_completion(self):
        for model, routes in GLM_ROUTES.items():
            with self.subTest(model=model):
                await self.check_session_race(model, sorted(routes))

    async def check_session_race(self, model, routes):
        sessions = [Session([]) for _ in range(6)]
        for state in sessions:
            state.bind(self.owner, {"model": model, "metadata": {"session_id": "turn"}},
                       self.store.secret, self.client)
        key = sessions[0].key
        self.pin_key = key
        active = AsyncMock(return_value=False)
        winners = await asyncio.gather(*[
            state.choose(routes if i % 2 else routes[::-1], active) for i, state in enumerate(sessions)
        ])
        self.assertEqual(len(set(winners)), 1)
        self.assertEqual(await self.client.hget(key, "pending"), "6")
        for state in sessions[1:]:
            await state.finish(False)
        self.assertEqual(await self.client.hget(key, "route"), winners[0])
        replacement = next(route for route in routes if route != winners[0])
        await sessions[1].choose([replacement], AsyncMock(return_value=True))
        await sessions[1].finish(True)
        await sessions[0].finish(True)
        self.assertEqual(await self.client.hget(key, "route"), replacement)
        self.assertEqual(await self.client.hget(key, "pending"), "0")
        self.assertTrue(TTL - 2 <= await self.client.ttl(key) <= TTL)
        await self.client.delete(key)
        await sessions[0].choose(routes, active)
        await sessions[0].finish(False)
        self.assertFalse(await self.client.exists(key))

    async def test_concurrent_admission_and_token_correction(self):
        from unittest.mock import patch
        name = "nolim-" + self.owner
        limit = Policy(slot=Limits(4, 40), model=Limits(2, 20))
        with patch("litellm_guardrails.nolim_policy.origin", return_value="isolated"):
            keys = set(scopes(name, "a", limit)) | set(scopes(name, "b", limit))
            try:
                # Avoid straddling two fixed windows at the minute boundary.
                if (await self.client.time())[0] % 60 >= 58:
                    await asyncio.sleep(2)
                wave = [Budget(estimate=10) for _ in range(12)]
                results = await asyncio.gather(*(
                    b.admit(self.client, name, "a", limit) for b in wave))
                self.assertEqual(sum(results), 2)
                self.assertEqual(await exhausted(self.client, "a", {name: limit}, 1), {name})
                winner = wave[results.index(True)]
                await winner.settle(self.client, 18)
                self.assertTrue(await Budget(12).admit(self.client, name, "b", limit))
                self.assertFalse(await Budget(1).admit(self.client, name, "b", limit))
                for key in keys:
                    self.assertTrue(0 < await self.client.pttl(key) <= 60_000)
            finally:
                await self.client.delete(*keys)

    async def test_route_and_mapping_are_one_immutable_snapshot(self):
        for idx, mapping in enumerate(({}, {"<A_1>": "synthetic"})):
            args = self.owner, "model", f"ref-{idx}"
            route = "nolim-001:" + "1" * 64 + ":" + "2" * 64
            await self.store.save(*args, mapping, route=route)
            with self.assertRaises(ResponsesStateError):
                await self.store.save(*args, mapping, route=route.replace("001:", "002:"))
            with self.assertRaises(ResponsesStateError):
                await self.store.load(*args)
            self.assertEqual(await self.store.load_with_route(*args), (mapping, route))

    async def measure(self, case, operation, samples=50):
        before = (await self.client.info("commandstats")).get("cmdstat_eval", {})
        durations = []
        for i in range(samples):
            started = time.perf_counter()
            await operation(i)
            durations.append((time.perf_counter() - started) * 1000)
        after = (await self.client.info("commandstats"))["cmdstat_eval"]
        self.assertEqual(after["calls"] - before.get("calls", 0), samples)
        print(json.dumps({
            "case": case, "samples": samples,
            "client_p50_ms": round(statistics.median(durations), 3),
            "client_p95_ms": round(sorted(durations)[(samples * 95 + 99) // 100 - 1], 3),
            "client_max_ms": round(max(durations), 3),
            "redis_eval_mean_ms": round((after["usec"] - before.get("usec", 0)) / samples / 1000, 3),
        }))

    async def test_roundtrip_idempotence_opaque_keys_and_models(self):
        mapping = {"<EMAIL_ADDRESS_1>": "alpha@example.test"}
        await self.store.save(self.owner, "gpt-6-luna", "resp-public-encoded", mapping)
        await self.store.save(self.owner, "gpt-6-luna", "resp-public-encoded", mapping)
        self.assertEqual(await self.store.load(self.owner, "gpt-6-luna", "resp-public-encoded"), mapping)
        for owner, model in [(self.owner, "gpt-6-sol"), (self.store.owner("foreign-key"), "gpt-6-luna")]:
            with self.assertRaises(ResponsesStateError) as failure:
                await self.store.load(owner, model, "resp-public-encoded")
            self.assertEqual(failure.exception.status, 409)
        fields = await self.client.hkeys(KEY_PREFIX + self.owner)
        self.assertEqual(len(fields), 2)
        self.assertTrue(all("alpha" not in value and "resp-public" not in value for value in fields))

    async def test_clean_turns_deduplicate_and_bound_reference_growth(self):
        self.assertEqual(self.store.max_references, 1024)
        self.assertEqual(self.store.max_owner_bytes, 32 * MAX_MAPPING_BYTES)
        mapping = {"<EMAIL_ADDRESS_1>": "alpha@example.test"}
        turns = MAX_OWNER_REFERENCES + 256
        for i in range(turns):
            model = "gpt-6-luna" if i % 2 else "gpt-6-sol"
            await self.store.save(self.owner, model, f"response-{i}", mapping)
        fields = await self.client.hgetall(KEY_PREFIX + self.owner)
        self.assertEqual(len(fields), 2)
        self.assertEqual(len(json.loads(fields["references"])), MAX_OWNER_REFERENCES)
        self.assertEqual(await self.store.load(self.owner, "gpt-6-luna", f"response-{turns - 1}"), mapping)
        self.assertEqual(await self.store.load(self.owner, "gpt-6-sol", "response-256"), mapping)
        with self.assertRaises(ResponsesStateError):
            await self.store.load(self.owner, "gpt-6-sol", "response-254")
        print(json.dumps({"clean_turns": turns, "references": MAX_OWNER_REFERENCES, "snapshots": 1,
                          "serialized_bytes": sum(len(value.encode()) for value in fields.values())}))

    async def test_full_reference_index_read_write_and_concurrent_branches(self):
        parent = {"<A_1>": "parent"}
        for i in range(MAX_OWNER_REFERENCES):
            await self.store.save(self.owner, "model", f"response-{i}", parent)
        await self.measure("full_index_read", lambda _: self.store.load(
            self.owner, "model", f"response-{MAX_OWNER_REFERENCES - 1}",
        ))
        await self.measure("full_index_save_and_evict", lambda i: self.store.save(
            self.owner, "model", f"new-{i}", parent,
        ))
        other = ResponsesStateStore(self.client, self.store.secret, self.store.ttl)
        await asyncio.gather(*[
            (other if i % 2 else self.store).save(self.owner, "model", f"branch-{i}", {
                **parent, "<A_2>": str(i),
            }) for i in range(64)
        ])
        self.assertEqual(len(json.loads(await self.client.hget(KEY_PREFIX + self.owner, "references"))), MAX_OWNER_REFERENCES)
        self.assertEqual(await other.load(self.owner, "model", f"response-{MAX_OWNER_REFERENCES - 1}"), parent)
        for i in range(64):
            self.assertEqual((await self.store.load(self.owner, "model", f"branch-{i}"))["<A_2>"], str(i))

    async def test_default_byte_budget_with_full_index_and_bulk_eviction(self):
        # One key approaches 32 MiB; no 400-owner memory allocation is needed.
        for i in range(MAX_OWNER_REFERENCES - 31):
            await self.store.save(self.owner, "model", f"shared-{i}", {"<A_1>": "shared"})
        large = "x" * (MAX_MAPPING_BYTES - 64)
        for i in range(31):
            await self.store.save(self.owner, "model", f"large-{i}", {"<A_1>": str(i) + large})
        self.assertEqual(len(json.loads(await self.client.hget(KEY_PREFIX + self.owner, "references"))), MAX_OWNER_REFERENCES)
        await self.measure("full_index_near_byte_budget_read", lambda _: self.store.load(
            self.owner, "model", "large-30",
        ), samples=30)
        await self.measure("bulk_eviction_at_byte_budget", lambda _: self.store.save(
            self.owner, "model", "latest", {"<A_1>": "latest" + large},
        ), samples=1)
        fields = await self.client.hkeys(KEY_PREFIX + self.owner)
        serialized_bytes = sum([await self.client.hstrlen(KEY_PREFIX + self.owner, field) for field in fields])
        self.assertLessEqual(serialized_bytes, MAX_OWNER_BYTES)
        self.assertGreater(serialized_bytes, MAX_OWNER_BYTES - 2 * MAX_MAPPING_BYTES)
        self.assertEqual(len(json.loads(await self.client.hget(KEY_PREFIX + self.owner, "references"))), 31)
        self.assertEqual(len(fields), 32)
        for response_id in ("shared-0", "large-0"):
            with self.assertRaises(ResponsesStateError) as failure:
                await self.store.load(self.owner, "model", response_id)
            self.assertEqual(failure.exception.status, 409)
        self.assertEqual((await self.store.load(self.owner, "model", "latest"))["<A_1>"], "latest" + large)
        self.assertEqual((await self.store.load(self.owner, "model", "large-30"))["<A_1>"], "30" + large)
        print(json.dumps({
            "case": "default_byte_budget", "owner_count": 1,
            "references": 31, "serialized_bytes": serialized_bytes,
            "redis_memory_bytes": await self.client.memory_usage(KEY_PREFIX + self.owner),
            "redis_peak_memory_bytes": (await self.client.info("memory"))["used_memory_peak"],
        }))

    async def test_expiry_is_per_response_even_when_child_keeps_owner_alive(self):
        self.store.ttl = 2
        await self.store.save(self.owner, "model", "parent", {"<A_1>": "old"})
        await asyncio.sleep(1.1)
        self.store.ttl = 10
        await self.store.save(self.owner, "model", "child", {"<A_1>": "old", "<A_2>": "new"})
        await asyncio.sleep(2)
        with self.assertRaises(ResponsesStateError):
            await self.store.load(self.owner, "model", "parent")
        self.assertEqual(await self.store.load(self.owner, "model", "child"), {"<A_1>": "old", "<A_2>": "new"})
        self.assertEqual(len(await self.client.hkeys(KEY_PREFIX + self.owner)), 2)

    async def test_budget_prunes_oldest_snapshots_not_latest(self):
        self.store.max_owner_bytes = 2 * MAX_MAPPING_BYTES
        for i in range(4):
            await self.store.save(self.owner, "model", str(i), {"<A_1>": str(i) + "x" * 700_000})
        fields = await self.client.hgetall(KEY_PREFIX + self.owner)
        self.assertLessEqual(sum(len(value.encode()) for value in fields.values()), self.store.max_owner_bytes)
        self.assertEqual(len(json.loads(fields["references"])), 2)
        with self.assertRaises(ResponsesStateError):
            await self.store.load(self.owner, "model", "1")
        self.assertTrue((await self.store.load(self.owner, "model", "3"))["<A_1>"].startswith("3"))

    async def test_concurrent_instances_do_not_lose_references_or_change_parent(self):
        other = ResponsesStateStore(self.client, self.store.secret, self.store.ttl)
        await self.store.save(self.owner, "model", "parent", {"<A_1>": "parent"})
        await asyncio.gather(*[
            (other if i % 2 else self.store).save(self.owner, "model", f"branch-{i}", {"<A_1>": "parent", "<A_2>": str(i)})
            for i in range(64)
        ])
        self.assertEqual(len(json.loads(await self.client.hget(KEY_PREFIX + self.owner, "references"))), 65)
        self.assertEqual(await self.store.load(self.owner, "model", "parent"), {"<A_1>": "parent"})
        for i in range(64):
            self.assertEqual((await other.load(self.owner, "model", f"branch-{i}"))["<A_2>"], str(i))

    async def test_collision_and_oversize_do_not_mutate_successful_parent(self):
        await self.store.save(self.owner, "model", "parent", {"<A_1>": "old"})
        for response_id, mapping, expected in [
            ("parent", {"<A_1>": "different"}, 409),
            ("oversized", {"<A_1>": "x" * MAX_MAPPING_BYTES}, 413),
        ]:
            with self.assertRaises(ResponsesStateError) as failure:
                await self.store.save(self.owner, "model", response_id, mapping)
            self.assertEqual(failure.exception.status, expected)
        self.assertEqual(await self.store.load(self.owner, "model", "parent"), {"<A_1>": "old"})
        self.assertEqual(len(await self.client.hkeys(KEY_PREFIX + self.owner)), 2)

    async def test_unavailable_redis_has_safe_error(self):
        self.store.redis = AsyncMock()
        self.store.redis.eval.side_effect = RuntimeError("raw-secret-must-not-appear")
        with self.assertRaises(ResponsesStateError) as failure:
            await self.store.save(self.owner, "model", "child", {})
        self.assertEqual(failure.exception.status, 503)
        self.assertNotIn("raw-secret", str(failure.exception))


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].startswith("redis://"):
        raise SystemExit("Provide the URL of a disposable Redis server as the first argument.")
    StateContract.redis_url = sys.argv.pop(1)
    unittest.main()
