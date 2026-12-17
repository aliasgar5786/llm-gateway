"""Rate limits (token bucket) and monthly budgets, with a Redis backend and an in-memory backend.

Redis is the real one: limits must hold across several gateway replicas. Both operations are single Lua
scripts so that check-and-take is atomic. The memory backend has the same semantics for tests and a
one-process deployment.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

BUCKET_LUA = """
local key, cap, rate, now, cost = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local s = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(s[1]) or cap
local ts = tonumber(s[2]) or now
tokens = math.min(cap, tokens + (now - ts) * rate)
local ok = 0
if tokens >= cost then tokens = tokens - cost ok = 1 end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(cap / rate) + 60)
local wait = 0
if ok == 0 then wait = (cost - tokens) / rate end
return {ok, tostring(wait)}
"""

# reserve: add `amount` only if spend + amount <= budget. Returns {ok, spend_after}
RESERVE_LUA = """
local spend = tonumber(redis.call('GET', KEYS[1]) or '0')
local amount, budget = tonumber(ARGV[1]), tonumber(ARGV[2])
if spend + amount > budget then return {0, tostring(spend)} end
spend = redis.call('INCRBYFLOAT', KEYS[1], amount)
redis.call('EXPIRE', KEYS[1], 40 * 86400)
return {1, tostring(spend)}
"""


def month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class MemoryLimits:
    def __init__(self, clock=time.monotonic):
        self.buckets: dict[str, tuple[float, float]] = {}
        self.spend: dict[str, float] = {}
        self.clock = clock
        self.lock = asyncio.Lock()

    async def take(self, key: str, capacity: float, per_second: float, cost: float = 1) -> tuple[bool, float]:
        async with self.lock:
            now = self.clock()
            tokens, ts = self.buckets.get(key, (capacity, now))
            tokens = min(capacity, tokens + (now - ts) * per_second)
            ok = tokens >= cost
            if ok:
                tokens -= cost
            self.buckets[key] = (tokens, now)
            return ok, 0.0 if ok else (cost - tokens) / per_second

    async def get_spend(self, team: str) -> float:
        return self.spend.get(f"{team}:{month()}", 0.0)

    async def reserve(self, team: str, amount: float, budget: float) -> bool:
        async with self.lock:
            k = f"{team}:{month()}"
            s = self.spend.get(k, 0.0)
            if s + amount > budget:
                return False
            self.spend[k] = s + amount
            return True

    async def add_spend(self, team: str, amount: float) -> float:
        async with self.lock:
            k = f"{team}:{month()}"
            self.spend[k] = self.spend.get(k, 0.0) + amount
            return self.spend[k]


class RedisLimits:
    def __init__(self, url: str = "redis://localhost:6379/0"):
        import redis.asyncio as aioredis
        self.r = aioredis.from_url(url)
        self._bucket = self.r.register_script(BUCKET_LUA)
        self._reserve = self.r.register_script(RESERVE_LUA)

    async def take(self, key, capacity, per_second, cost=1):
        ok, wait = await self._bucket(keys=[f"gw:rl:{key}"], args=[capacity, per_second, time.time(), cost])
        return bool(ok), float(wait)

    async def get_spend(self, team):
        v = await self.r.get(f"gw:spend:{team}:{month()}")
        return float(v or 0)

    async def reserve(self, team, amount, budget):
        ok, _ = await self._reserve(keys=[f"gw:spend:{team}:{month()}"], args=[amount, budget])
        return bool(ok)

    async def add_spend(self, team, amount):
        return float(await self.r.incrbyfloat(f"gw:spend:{team}:{month()}", amount))
