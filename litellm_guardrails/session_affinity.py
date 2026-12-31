"""Request-local routing evidence and atomic, expiring session pins."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import anyio

from .responses_state import missing_state, unavailable_state


TTL = 3600
PREFIX = "ru:nolim:session:v1:"
ZAI_PREFIX = "ru:zai:session:v1:"
GLM_ROUTES = {
    model: frozenset(f"{model.replace('.', '-')}-zai-coding-{slot}"
                     for slot in ("primary", "secondary"))
    for model in ("glm-5.3-flash", "glm-5.3")
}
_TOKEN = re.compile(r"[!-~]{1,256}")
_ROUTE = re.compile(r"nolim-[0-9]{3,}:[0-9a-f]{64}:[0-9a-f]{64}")
_HEADERS = {"x-session-id", "x-session-affinity", "x-opencode-session", "x-litellm-session-id"}
_THREAD = {"thread-id", "thread_id"}
_SESSION = {"session-id", "session_id"}


def valid_route(route):
    return isinstance(route, str) and _ROUTE.fullmatch(route) is not None


def preferred_route(key, routes, weights=None):
    """Weighted rendezvous. Equal weights preserve the original ordering."""
    def score(route):
        digest = hashlib.sha256((key + ":" + route.partition(":")[0]).encode()).digest()
        if not weights:
            return digest
        # Exponential race: the smallest score wins, in proportion to weight.
        u = (int.from_bytes(digest[:8], "big") + 1) / (2**64 + 1)
        return math.log(u) / weights[route]

    return max(routes, key=score)


def session_id(headers, metadata):
    """Prefer a Codex thread over its shared session, never a parent or turn ID."""
    values, threads, parents = [], [], set()
    codex = any(name.lower() == b"user-agent" and b"codex" in value.lower()
                for name, value in headers)
    for raw, value in headers:
        name = raw.decode("latin1").lower()
        if name in _HEADERS or (codex and name in _SESSION):
            values.append(value.decode("latin1"))
        elif codex and name in _THREAD:
            threads.append(value.decode("latin1"))
        elif name in ("x-parent-session-id", "x-codex-parent-thread-id", "x-litellm-trace-id"):
            parents.add(value.decode("latin1"))
    # LiteLLM can populate metadata.session_id from any x-*-session-id,
    # including the shared parent. That is tracing data, not a child ID.
    if isinstance(metadata, dict) and "session_id" in metadata:
        value = metadata["session_id"]
        if not isinstance(value, str) or value not in parents:
            values.append(value)
    candidates = threads or values
    if not candidates:
        return None
    first = candidates[0]
    if not isinstance(first, str) or not _TOKEN.fullmatch(first) or "," in first or first in parents:
        return None
    return first if all(value == first for value in candidates) else None


# The winner is chosen before inference. A late completion cannot revive a
# retired generation. Count concurrent turns so one cancellation cannot erase
# another turn's reservation. Redis expires abandoned reservations too.
_CLAIM = """
local key = KEYS[1]
local route, epoch = unpack(redis.call('HMGET', key, 'route', 'epoch'))
if not route or epoch == ARGV[3] then
    route, epoch = ARGV[1], ARGV[2]
    redis.call('HSET', key, 'route', route, 'epoch', epoch, 'pending', 0, 'until', 0)
end
if route == ARGV[1] then
    redis.call('HINCRBY', key, 'pending', 1)
    redis.call('EXPIRE', key, ARGV[4])
end
return {route, epoch}
"""

_FINISH = """
local key = KEYS[1]
if redis.call('HGET', key, 'epoch') ~= ARGV[1] then return 0 end
local pending = redis.call('HINCRBY', key, 'pending', -1)
local now = tonumber(redis.call('TIME')[1])
if ARGV[2] == 'ok' then
    redis.call('HSET', key, 'until', now + tonumber(ARGV[3]))
end
if pending == 0 then
    redis.call('EXPIREAT', key, redis.call('HGET', key, 'until'))
end
return 1
"""


@dataclass
class Session:
    headers: list
    nolim_enabled: bool = False
    redis: Any = None
    key: str | None = None
    model: str | None = None
    previous: str | None = None
    required: str | None = None
    selected: str | None = None
    sent: str | None = None
    epoch: str | None = None
    completed: bool = False
    view_miss: bool = False
    pool: Any = None

    @property
    def glm(self):
        return isinstance(self.model, str) and self.model in GLM_ROUTES

    def bind(self, identity, data, secret, redis):
        self.model = data.get("model")
        self.redis = redis
        identifier = session_id(self.headers, data.get("metadata"))
        self.headers = []
        if identity and self.model and identifier and secret:
            parts = json.dumps([identity, self.model, identifier], separators=(",", ":"))
            prefix = ZAI_PREFIX if self.glm else PREFIX
            self.key = prefix + hmac.new(secret, (prefix + parts).encode(), hashlib.sha256).hexdigest()

    async def narrow(self, routes, retired, weights=None):
        """Narrow a healthy candidate set; only a real prior attempt may fail over."""
        failed = set()
        if self.sent and not self.previous and routes.keys() - {self.sent}:
            failed.add(self.sent)
            routes.pop(self.sent, None)
        self.selected = await self.choose(routes, retired, failed, weights)
        if self.selected:
            return [routes[self.selected]]
        return list(routes.values())

    async def choose(self, routes, revoked, failed=(), weights=None):
        """routes contains only verified, eligible routes of one public model."""
        if self.previous and not self.required:
            raise missing_state()
        if self.required and self.required not in routes:
            if await revoked(self.required):
                raise missing_state()
            self.view_miss = True
            raise unavailable_state()
        if not routes:
            raise unavailable_state()
        if not self.key:
            return self.required
        if self.epoch:
            if self.selected in routes:
                return self.selected
            await self.finish(False)
        # Stable rendezvous score; eligibility always takes precedence. A new
        # slot can win new conversations without moving any live assignments.
        proposal = self.required or preferred_route(self.key, routes, weights)
        replace = ""
        for _ in range(3):
            try:
                route, epoch = await self.redis.eval(
                    _CLAIM, 1, self.key, proposal, secrets.token_hex(16), replace, TTL,
                )
            except Exception:
                # A continuation still needs mandatory Redis-backed PII state.
                if self.previous or replace:
                    raise unavailable_state() from None
                return None
            if route == proposal:
                self.epoch = epoch
                return route
            if self.required:
                # A branch off an older response must not repin another session.
                return self.required
            if route in routes:
                proposal, replace = route, ""
            elif (route in GLM_ROUTES[self.model] if self.glm else valid_route(route)) and (
                route in failed or await revoked(route)
            ):
                replace = epoch
            else:
                # Absence from this replica is not proof of revocation.
                self.view_miss = True
                raise unavailable_state()
        raise unavailable_state()

    async def finish(self, success):
        if self.epoch:
            epoch, self.epoch = self.epoch, None
            try:
                await self.redis.eval(_FINISH, 1, self.key, epoch, "ok" if success else "error", TTL)
            except Exception:
                # Delivery already finished. The bounded reservation expires;
                # never replay a successful inference to repair its optional pin.
                pass


current: ContextVar[Session | None] = ContextVar("routing_session", default=None)


async def reserve_candidates(router, session, unavailable):
    """Refresh a lagging view before Router freezes the list for inference."""
    for delay in (0, 0.05, 0.15, 0.35):
        if delay:
            await asyncio.sleep(delay)
        session.view_miss = False
        try:
            # Run eligibility filters, not an inference or billable retry.
            await router.select(session.model, {}, kind="healthy")
        except Exception:
            if not session.view_miss:
                raise
        if not session.view_miss:
            return
    raise unavailable()


class SessionMiddleware:
    def __init__(self, app, nolim_enabled=False):
        self.app = app
        self.nolim_enabled = nolim_enabled

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        session = Session(scope.get("headers", []), nolim_enabled=self.nolim_enabled)
        token = current.set(session)
        delivered = False
        try:
            await self.app(scope, receive, send)
            delivered = session.completed and session.sent == session.selected
        finally:
            current.reset(token)
            if session.epoch:
                with anyio.move_on_after(2, shield=True):
                    await session.finish(delivered)
            if session.pool and session.pool.charged:
                with anyio.move_on_after(2, shield=True):
                    await session.pool.settle(session.redis, session.pool.actual)
