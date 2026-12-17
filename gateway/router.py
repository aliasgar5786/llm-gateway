"""Routing: try targets in order, skip providers whose circuit is open, retry only retryable errors."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .config import Config, Target
from .providers import Provider, ProviderError, ProviderResult, approx_tokens


@dataclass
class Breaker:
    failures_to_open: int
    open_seconds: float
    clock: callable = time.monotonic
    fails: int = 0
    opened_at: float | None = None

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if self.clock() - self.opened_at >= self.open_seconds:
            return True          # half-open: let one through; success closes, failure re-opens
        return False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self.clock() - self.opened_at >= self.open_seconds else "open"

    def success(self):
        self.fails, self.opened_at = 0, None

    def failure(self):
        self.fails += 1
        if self.fails >= self.failures_to_open or self.opened_at is not None:
            self.opened_at = self.clock()


@dataclass
class Attempt:
    provider: str
    model: str
    ok: bool
    ms: float
    error: str | None = None
    skipped: bool = False


@dataclass
class RouteResult:
    result: ProviderResult | None
    target: Target | None
    attempts: list[Attempt] = field(default_factory=list)
    error: ProviderError | None = None


class Router:
    def __init__(self, cfg: Config, providers: dict[str, Provider], clock=time.monotonic):
        self.cfg, self.providers = cfg, providers
        self.breakers = {n: Breaker(cfg.breaker.failures_to_open, cfg.breaker.open_seconds, clock) for n in providers}

    def estimate_cost(self, route: str, messages, max_tokens) -> float:
        """Worst case over the route's targets, so a failover to a pricier model stays inside the reservation."""
        tin = approx_tokens(messages)
        return max(self.cfg.price(t.model, tin, max_tokens) for t in self.cfg.routes[route])

    async def call(self, route: str, messages, max_tokens: int) -> RouteResult:
        out = RouteResult(None, None)
        for rnd in range(self.cfg.retry_rounds + 1):
            if rnd:
                await asyncio.sleep(self.cfg.backoff_s * 2 ** (rnd - 1))
            done = await self._one_pass(route, messages, max_tokens, out)
            if done:
                return out
        if out.error is None:
            out.error = ProviderError("all providers unavailable (circuits open)", retryable=True, status=503)
        return out

    async def _one_pass(self, route, messages, max_tokens, out: RouteResult) -> bool:
        """True when finished (success, or an error that retrying cannot fix)."""
        targets = self.cfg.routes[route]
        all_open = self.cfg.use_breaker and not any(self.breakers[t.provider].allow() for t in targets)
        tried = 0
        for i, t in enumerate(targets):
            if tried >= self.cfg.max_attempts:
                break
            p, br = self.providers[t.provider], self.breakers[t.provider]
            if self.cfg.use_breaker and not br.allow() and not (all_open and self.cfg.fail_open):
                out.attempts.append(Attempt(t.provider, t.model, False, 0.0, "circuit open", skipped=True))
                continue
            tried += 1
            timeout = p.cfg.timeout_s
            if i == 0 and self.cfg.first_attempt_timeout_s and len(targets) > 1:
                timeout = min(timeout, self.cfg.first_attempt_timeout_s)
            t0 = time.monotonic()
            try:
                res = await p.complete(t.model, messages, max_tokens, timeout)
            except ProviderError as e:
                out.attempts.append(Attempt(t.provider, t.model, False, (time.monotonic() - t0) * 1000, str(e)))
                out.error = e
                if e.retryable:
                    br.failure()
                    continue
                return True          # the request is bad: another provider will not fix it
            br.success()
            out.attempts.append(Attempt(t.provider, t.model, True, (time.monotonic() - t0) * 1000))
            out.result, out.target, out.error = res, t, None
            return True
        return False
