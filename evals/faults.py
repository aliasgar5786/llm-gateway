"""Fault-injection eval. Settings below were written before the first run.

Time is scaled down about 10x so the whole eval runs in a few minutes: provider latency is tens of
milliseconds instead of seconds, timeouts 1 s instead of 10 to 30 s, outages last seconds instead of minutes.
Ratios (success rate, calls to a failing provider, overspend) are what carry over, not absolute times.

Systems:
  direct     the app calls the primary provider itself, with SDK-style retries (2 retries, 0.1 s then 0.2 s
             backoff; the Anthropic and OpenAI SDKs default to 2 retries)
  gateway-v0 failover to the second provider, but no circuit breaker and budget checked after the call
  gateway-v1 v0 plus a circuit breaker (opens after 5 failures, retries after 3 s) and budget reserved before
             the call
  gateway-v2 added AFTER the first run, to fix what it showed (docs/WHAT_BROKE.md): a 0.4 s timeout on the
             first target when a fallback exists, one more pass after a 0.25 s backoff if every target failed,
             and "fail open" (try anyway) when every circuit is open
The noisy-neighbour flood was raised from 120 to 250 req/s after the first run, because 120 req/s did not
saturate the providers (see docs/WHAT_BROKE.md).
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway.app import create_app  # noqa: E402
from gateway.config import Config  # noqa: E402
from gateway.limits import MemoryLimits  # noqa: E402
from gateway.providers import ProviderError, build  # noqa: E402

SEED = 20261217
T, RATE = 20.0, 25.0
BASE = {
    "providers": [
        {"name": "primary", "kind": "fake", "timeout_s": 1.0, "fake": {"latency_ms": [40, 200], "output_tokens": 300}},
        {"name": "secondary", "kind": "fake", "timeout_s": 1.0, "fake": {"latency_ms": [60, 300], "output_tokens": 300}},
    ],
    "routes": {"smart": [{"provider": "primary", "model": "big-a"}, {"provider": "secondary", "model": "big-b"}]},
    "prices": {"big-a": [3.0, 15.0], "big-b": [1.25, 10.0]},
    "teams": [{"name": "app", "key": "k-app", "monthly_budget_usd": 1e6, "requests_per_minute": 1_000_000}],
    "breaker": {"failures_to_open": 5, "open_seconds": 3.0},
    "max_attempts": 3,
}
SCENARIOS = {
    "steady": [],
    "outage (primary down 5-15 s)": [(5, "primary", {"down": True}), (15, "primary", {"down": False})],
    "brownout (30% 5xx all run)": [(0, "primary", {"error_rate": 0.3, "status": 500})],
    "hangs (15% never answer)": [(0, "primary", {"timeout_rate": 0.15})],
    "rate limited (50% 429)": [(0, "primary", {"error_rate": 0.5, "status": 429})],
    "both down 8-11 s": [(8, "primary", {"down": True}), (8, "secondary", {"down": True}),
                         (11, "primary", {"down": False}), (11, "secondary", {"down": False})],
}


def make_cfg(system: str) -> Config:
    d = copy.deepcopy(BASE)
    if system == "gateway-v0":
        d["use_breaker"], d["reserve_budget"] = False, False
    if system == "gateway-v2":
        d.update(first_attempt_timeout_s=0.4, retry_rounds=1, backoff_s=0.25, fail_open=True)
    return Config.from_dict(d)


async def run_direct(cfg: Config, n_events, seed):
    prov = build(cfg.providers["primary"], seed=seed)

    async def call():
        for attempt in range(3):
            try:
                r = await prov.complete("big-a", [{"role": "user", "content": "x" * 400}], 300, 1.0)
                return True, "primary", cfg.price("big-a", r.input_tokens, r.output_tokens)
            except ProviderError as e:
                if not e.retryable or attempt == 2:
                    return False, None, 0.0
                await asyncio.sleep(0.1 * 2 ** attempt)
        return False, None, 0.0
    return prov, {"primary": prov}, call


async def run_gateway(cfg: Config, seed):
    app = create_app(cfg, MemoryLimits(), seed=seed)
    cl = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw", timeout=30)

    async def call():
        r = await cl.post("/v1/chat/completions", headers={"authorization": "Bearer k-app"},
                          json={"model": "smart", "messages": [{"role": "user", "content": "x" * 400}],
                                "max_tokens": 300})
        if r.status_code == 200:
            return True, r.headers["x-gateway-provider"], float(r.headers["x-gateway-cost-usd"])
        return False, None, 0.0
    return app, app.state.providers, call


async def scenario(name, events, system, seed):
    cfg = make_cfg(system)
    if system == "direct":
        _, provs, call = await run_direct(cfg, events, seed)
    else:
        _, provs, call = await run_gateway(cfg, seed)
    rng = random.Random(seed)
    results = []
    t0 = time.monotonic()

    async def one(at):
        await asyncio.sleep(max(0, at - (time.monotonic() - t0)))
        s = time.monotonic()
        ok, prov, cost = await call()
        results.append({"t": at, "ok": ok, "provider": prov, "ms": (time.monotonic() - s) * 1000, "cost": cost})

    async def faults():
        for at, p, change in sorted(events, key=lambda e: e[0]):
            await asyncio.sleep(max(0, at - (time.monotonic() - t0)))
            if p in provs:
                provs[p].cfg.fake.update(change)

    arrivals, t = [], 0.0
    while True:
        t += rng.expovariate(RATE)
        if t >= T:
            break
        arrivals.append(t)
    calls_before = {p: provs[p].calls for p in provs}
    await asyncio.gather(faults(), *[one(a) for a in arrivals])
    ok = [r for r in results if r["ok"]]
    lat = sorted(r["ms"] for r in results)
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))]  # noqa: E731
    return {"scenario": name, "system": system, "requests": len(results),
            "success": len(ok) / len(results), "p50_ms": q(0.5), "p95_ms": q(0.95), "p99_ms": q(0.99),
            "primary_calls": provs["primary"].calls - calls_before["primary"],
            "served_by_secondary": sum(r["provider"] == "secondary" for r in ok),
            "cost_usd": sum(r["cost"] for r in ok)}


async def budget_race(system, seed, budget=0.50, burst=300):
    """300 requests arrive at once for a team with $0.50 left. How far over budget does spend go?"""
    d = copy.deepcopy(BASE)
    d["teams"] = [{"name": "small", "key": "k-small", "monthly_budget_usd": budget, "requests_per_minute": 1_000_000}]
    if system == "gateway-v0":
        d["use_breaker"], d["reserve_budget"] = False, False
    cfg = Config.from_dict(d)
    app = create_app(cfg, MemoryLimits(), seed=seed)
    cl = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw", timeout=30)
    rs = await asyncio.gather(*[cl.post("/v1/chat/completions", headers={"authorization": "Bearer k-small"},
                                        json={"model": "smart", "messages": [{"role": "user", "content": "x" * 400}],
                                              "max_tokens": 300}) for _ in range(burst)])
    spent = (await cl.get("/v1/usage", headers={"authorization": "Bearer k-small"})).json()["spent_usd"]
    return {"system": system, "budget": budget, "served": sum(r.status_code == 200 for r in rs),
            "refused_402": sum(r.status_code == 402 for r in rs), "spent": spent,
            "overspend_pct": 100 * (spent - budget) / budget}


async def noisy_neighbor(limits_on: bool, seed, dur=15.0):
    """Team 'batch' floods at 250 req/s; team 'chat' sends 5 req/s. Both providers accept 12 concurrent calls."""
    d = copy.deepcopy(BASE)
    for p in d["providers"]:
        p["fake"].update(capacity=12, latency_ms=[80, 250])
    d["teams"] = [
        {"name": "batch", "key": "k-batch", "monthly_budget_usd": 1e6,
         "requests_per_minute": 6000 if limits_on else 1_000_000},
        {"name": "chat", "key": "k-chat", "monthly_budget_usd": 1e6, "requests_per_minute": 600},
    ]
    cfg = Config.from_dict(d)
    app = create_app(cfg, MemoryLimits(), seed=seed)
    cl = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw", timeout=30)
    rng = random.Random(seed)
    out = {"batch": [], "chat": []}
    t0 = time.monotonic()

    async def one(team, at):
        await asyncio.sleep(max(0, at - (time.monotonic() - t0)))
        s = time.monotonic()
        r = await cl.post("/v1/chat/completions", headers={"authorization": f"Bearer k-{team}"},
                          json={"model": "smart", "messages": [{"role": "user", "content": "x" * 400}],
                                "max_tokens": 300})
        out[team].append((r.status_code, (time.monotonic() - s) * 1000))

    tasks = []
    for team, rate in (("batch", 250.0), ("chat", 5.0)):
        t = 0.0
        while True:
            t += rng.expovariate(rate)
            if t >= dur:
                break
            tasks.append(one(team, t))
    await asyncio.gather(*tasks)
    res = {}
    for team, rows in out.items():
        lat = sorted(ms for _, ms in rows)
        res[team] = {"requests": len(rows), "ok": sum(c == 200 for c, _ in rows) / len(rows),
                     "rate_limited_429": sum(c == 429 for c, _ in rows), "upstream_fail": sum(c == 503 for c, _ in rows),
                     "p95_ms": lat[int(0.95 * len(lat))]}
    return {"limits_on": limits_on, **res}


async def main():
    out = {"settings": {"seed": SEED, "duration_s": T, "rate_rps": RATE}, "scenarios": [], "budget": [], "noisy": []}
    for i, (name, ev) in enumerate(SCENARIOS.items()):
        for system in ("direct", "gateway-v0", "gateway-v1", "gateway-v2"):
            r = await scenario(name, ev, system, SEED + i)
            out["scenarios"].append(r)
            print(f"{name:30s} {system:11s} ok {r['success']:6.1%}  p95 {r['p95_ms']:6.0f} ms  "
                  f"primary calls {r['primary_calls']:4d}  via secondary {r['served_by_secondary']:4d}", flush=True)
    for system in ("gateway-v0", "gateway-v1"):
        r = await budget_race(system, SEED)
        out["budget"].append(r)
        print("budget", r, flush=True)
    for on in (False, True):
        r = await noisy_neighbor(on, SEED)
        out["noisy"].append(r)
        print("noisy", r, flush=True)
    Path(__file__).with_name("fault_results.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
