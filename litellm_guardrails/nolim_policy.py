"""NOLIM-only admission and attempt accounting. No credentials or prompts in Redis."""

import json
from datetime import timezone
from email.utils import parsedate_to_datetime
import time
from dataclasses import dataclass, field

from .nolim_config import PREFIX, origin


@dataclass(frozen=True)
class Limits:
    rpm: int = 0
    tpm: int = 0


@dataclass(frozen=True)
class Policy:
    weight: int = 1
    drain: bool = False
    slot: Limits = Limits()
    model: Limits = Limits()


def _integer(info, field, default=0):
    value = info.get(field, default)
    if type(value) is not int or not (0 <= value <= 2**31 - 1):
        raise ValueError("Invalid NOLIM limit")
    return value


def policy(info, model):
    weight = _integer(info, "ru_weight", 1)
    drain = info.get("ru_drain", False)
    overrides = info.get("ru_model_limits", {})
    if not weight or type(drain) is not bool or not isinstance(overrides, dict):
        raise ValueError("Invalid NOLIM policy")
    specific = overrides.get(model, {})
    if not isinstance(specific, dict) or set(specific) - {"rpm", "tpm"}:
        raise ValueError("Invalid per-model policy")
    return Policy(weight, drain, Limits(_integer(info, "ru_rpm"), _integer(info, "ru_tpm")),
                  Limits(_integer(specific, "rpm"), _integer(specific, "tpm")))


def estimated_tokens(data):
    # A local admission estimate, not reported usage or provider billing.
    payload = {k: data[k] for k in ("messages", "instructions", "input", "prompt", "tools") if k in data}
    size = len(json.dumps(payload, ensure_ascii=False, default=str).encode())
    output = max((v for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
                  if type(v := data.get(k)) is int and v > 0), default=0)
    return (size + 2) // 3 + output


# Both scopes use one Redis clock. Reserve one request and the token estimate
# atomically only when every applicable limit allows it. Never extend a window.
_ADMIT = """
local now = tonumber(redis.call('TIME')[1])
local minute = math.floor(now / 60)
local size = tonumber(ARGV[1])
for i, key in ipairs(KEYS) do
    local rpm, tpm = tonumber(ARGV[2*i]), tonumber(ARGV[2*i+1])
    local r, t = unpack(redis.call('HMGET', key, 'requests', 'tokens'))
    if (rpm > 0 and tonumber(r or 0) >= rpm) or
       (tpm > 0 and tonumber(t or 0) + size > tpm) then
        return -1
    end
end
for i, key in ipairs(KEYS) do
    redis.call('HSET', key, 'minute', minute)
    redis.call('HINCRBY', key, 'requests', 1)
    redis.call('HINCRBY', key, 'tokens', size)
    redis.call('EXPIREAT', key, (minute+1)*60)
end
return minute
"""
_SETTLE = """
for i, key in ipairs(KEYS) do
    if redis.call('HGET', key, 'minute') == ARGV[1] then
        redis.call('HINCRBY', key, 'tokens', ARGV[2])
    end
end
"""


def scopes(name, model, limits):
    base = "ru:nolim:usage:v1:" + origin() + ":" + name
    return {k: v for k, v in ((base, limits.slot), (base + ":" + model, limits.model))
            if v.rpm or v.tpm}


def backoff_keys(route, model):
    base = "ru:nolim:backoff:v1:" + route
    return base, base + ":" + model


def retry_delay(value):
    if value:
        try:
            if value.isascii() and value.isdigit():
                delay = int(value)
                return max(1, delay) if delay <= 2**31 - 1 else 60
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(1, int(date.timestamp() - time.time()) + 1)
        except (AttributeError, TypeError, ValueError, OverflowError):
            pass
    return 60


async def unavailable_routes(redis, routes, model):
    """Return temporary exclusions and proven withdrawals, including a nonlocal pin."""
    keys = [k for route in routes for k in backoff_keys(route, model)]
    if redis is None:
        return set(), set()
    try:
        values = await redis.mget([*keys, PREFIX + "withdrawn"])
    except Exception:
        # Standalone calls can still rely on the router's own health view.
        return set(), set()
    paused = {route for i, route in enumerate(routes) if any(values[2*i:2*i+2])}
    try:
        expiry = json.loads(values[-1] or "{}").get(model, {})
        now = time.time()
        withdrawn = {route for route, until in expiry.items() if until > now}
    except (ValueError, TypeError, AttributeError):
        withdrawn = set()
    return paused, withdrawn


async def exhausted(redis, model, policies, size):
    """Batch advisory reads; the atomic check immediately before send is decisive."""
    entries = [(name, key, limit) for name, p in policies.items()
               for key, limit in scopes(name, model, p).items()]
    if not entries:
        return set()
    async with redis.pipeline(transaction=False) as pipe:
        for _, key, _ in entries:
            pipe.hmget(key, "requests", "tokens")
        usage = await pipe.execute()
    return {name for (name, _, limit), (requests, tokens) in zip(entries, usage, strict=True)
            if (limit.rpm and int(requests or 0) >= limit.rpm)
            or (limit.tpm and int(tokens or 0) + size > limit.tpm)}


@dataclass
class Budget:
    estimate: int = 0
    attempts: int = 0
    error: Exception | None = None
    previous_error: Exception | None = None
    candidates: dict = field(default_factory=dict)
    charged: tuple = ()
    denied: set = field(default_factory=set)
    latest: Policy | None = None
    actual: int | None = None

    def usage(self, usage):
        if usage is not None:
            total = (usage.get("total_tokens") if isinstance(usage, dict)
                     else getattr(usage, "total_tokens", None))
            if type(total) is int and total >= 0:
                self.actual = total

    async def admit(self, redis, name, model, limits):
        windows = scopes(name, model, limits)
        self.charged = ()
        if windows:
            args = [v for limit in windows.values() for v in (limit.rpm, limit.tpm)]
            minute = await redis.eval(_ADMIT, len(windows), *windows, self.estimate, *args)
            if minute < 0:
                self.denied.add(name)
                return False
            self.charged = (minute, tuple(windows))
        self.attempts += 1
        self.previous_error = self.error
        self.error = None
        return True

    async def settle(self, redis, actual):
        if self.charged and type(actual) is int and actual >= 0:
            (minute, keys), self.charged = self.charged, ()
            try:
                await redis.eval(_SETTLE, len(keys), *keys, minute, actual - self.estimate)
            except Exception:
                # The reservation expires at the minute boundary. Never replay.
                pass
