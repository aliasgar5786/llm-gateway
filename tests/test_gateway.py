import asyncio

import httpx
import pytest

from gateway.app import create_app
from gateway.config import Config
from gateway.limits import MemoryLimits
from gateway.router import Breaker

KEY, SMALL = "gw-a-FAKE", "gw-b-FAKE"


def cfg(**over):
    d = {
        "providers": [
            {"name": "p1", "kind": "fake", "timeout_s": 0.3, "fake": {"latency_ms": [5, 10]}},
            {"name": "p2", "kind": "fake", "timeout_s": 0.3, "fake": {"latency_ms": [5, 10]}},
        ],
        "routes": {"smart": [{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m2"}]},
        "prices": {"m1": [3.0, 15.0], "m2": [1.0, 5.0]},
        "teams": [{"name": "a", "key": KEY, "monthly_budget_usd": 100, "requests_per_minute": 10000},
                  {"name": "b", "key": SMALL, "monthly_budget_usd": 0.01, "requests_per_minute": 3, "burst_seconds": 60}],
        "breaker": {"failures_to_open": 2, "open_seconds": 60},
    }
    d.update(over)
    return Config.from_dict(d)


def client(c):
    app = create_app(c, MemoryLimits())
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw")


async def ask(cl, key=KEY, model="smart", max_tokens=100):
    return await cl.post("/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                         json={"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": max_tokens})


@pytest.mark.anyio
async def test_happy_path_openai_shape():
    app, cl = client(cfg())
    r = await ask(cl)
    assert r.status_code == 200 and r.headers["x-gateway-provider"] == "p1"
    assert r.json()["choices"][0]["message"]["content"].startswith("[p1/m1]")


@pytest.mark.anyio
async def test_failover_when_primary_down():
    c = cfg()
    c.providers["p1"].fake["down"] = True
    app, cl = client(c)
    r = await ask(cl)
    assert r.status_code == 200 and r.headers["x-gateway-provider"] == "p2"


@pytest.mark.anyio
async def test_breaker_stops_calling_a_dead_provider():
    c = cfg()
    c.providers["p1"].fake["down"] = True
    app, cl = client(c)
    for _ in range(10):
        assert (await ask(cl)).status_code == 200
    assert app.state.providers["p1"].calls == 2          # opened after 2 failures
    assert (await cl.get("/healthz")).json()["providers"]["p1"] == "open"


@pytest.mark.anyio
async def test_client_errors_are_not_retried_elsewhere():
    c = cfg()
    c.providers["p1"].fake.update(error_rate=1.0, status=400)
    app, cl = client(c)
    r = await ask(cl)
    assert r.status_code == 400 and app.state.providers["p2"].calls == 0


@pytest.mark.anyio
async def test_timeout_fails_over():
    c = cfg()
    c.providers["p1"].fake["timeout_rate"] = 1.0
    app, cl = client(c)
    r = await ask(cl)
    assert r.status_code == 200 and r.headers["x-gateway-provider"] == "p2"


@pytest.mark.anyio
async def test_all_down_is_503():
    c = cfg()
    for p in c.providers.values():
        p.fake["down"] = True
    app, cl = client(c)
    assert (await ask(cl)).status_code == 503


@pytest.mark.anyio
async def test_auth_route_and_rate_limit():
    app, cl = client(cfg())
    assert (await ask(cl, key="nope")).status_code == 401
    assert (await ask(cl, model="nope")).status_code == 404
    c = cfg()
    c.teams[SMALL].monthly_budget_usd = 100
    app, cl = client(c)
    codes = [(await ask(cl, key=SMALL)).status_code for _ in range(5)]
    assert codes.count(200) == 3 and codes.count(429) == 2


@pytest.mark.anyio
async def test_budget_never_overspent_under_concurrency():
    c = cfg()
    c.teams[SMALL].requests_per_minute = 10000
    c.teams[SMALL].monthly_budget_usd = 0.02
    app, cl = client(c)
    rs = await asyncio.gather(*[ask(cl, key=SMALL, max_tokens=200) for _ in range(50)])
    spent = (await cl.get("/v1/usage", headers={"authorization": f"Bearer {SMALL}"})).json()["spent_usd"]
    assert spent <= 0.02 + 1e-9
    assert any(r.status_code == 402 for r in rs)


@pytest.mark.anyio
async def test_reservation_released_on_failure():
    c = cfg()
    for p in c.providers.values():
        p.fake["down"] = True
    app, cl = client(c)
    await ask(cl)
    assert (await cl.get("/v1/usage", headers={"authorization": f"Bearer {KEY}"})).json()["spent_usd"] == 0


def test_breaker_half_open():
    t = [0.0]
    b = Breaker(2, 10, clock=lambda: t[0])
    b.failure(); b.failure()
    assert not b.allow()
    t[0] = 11
    assert b.allow() and b.state == "half_open"
    b.failure()
    assert not b.allow()
    t[0] = 22
    b.success()
    assert b.state == "closed"


@pytest.mark.anyio
async def test_metrics_exposed():
    app, cl = client(cfg())
    await ask(cl)
    m = (await cl.get("/metrics")).text
    assert 'gw_requests_total{outcome="ok",route="smart",team="a"} 1.0' in m


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_fail_open_when_every_circuit_is_open():
    c = cfg(fail_open=True)
    for p in c.providers.values():
        p.fake["down"] = True
    app, cl = client(c)
    for _ in range(4):
        await ask(cl)                       # opens both breakers
    for p in c.providers.values():
        p.fake["down"] = False              # providers recover while circuits are still open
    r = await ask(cl)
    assert r.status_code == 200             # without fail_open this would be 503 for 60 s


@pytest.mark.anyio
async def test_no_fail_open_keeps_503_while_circuits_open():
    c = cfg()
    for p in c.providers.values():
        p.fake["down"] = True
    app, cl = client(c)
    for _ in range(4):
        await ask(cl)
    for p in c.providers.values():
        p.fake["down"] = False
    assert (await ask(cl)).status_code == 503


@pytest.mark.anyio
async def test_short_first_attempt_timeout():
    c = cfg(first_attempt_timeout_s=0.05)
    c.providers["p1"].fake["latency_ms"] = [150, 200]
    app, cl = client(c)
    r = await ask(cl)
    assert r.headers["x-gateway-provider"] == "p2"


@pytest.mark.anyio
async def test_retry_round_after_backoff():
    c = cfg(retry_rounds=1, backoff_s=0.05)
    c.providers["p1"].fake["down"] = True
    c.providers["p2"].fake["down"] = True
    app, cl = client(c)

    async def recover():
        await asyncio.sleep(0.03)
        c.providers["p2"].fake["down"] = False
    r, _ = await asyncio.gather(ask(cl), recover())
    assert r.status_code == 200


@pytest.mark.anyio
async def test_burst_is_seconds_not_a_whole_minute():
    c = cfg()
    c.teams[KEY].requests_per_minute = 600          # 10/s, default burst 5 s = 50 requests
    app, cl = client(c)
    rs = await asyncio.gather(*[ask(cl) for _ in range(200)])
    ok = sum(r.status_code == 200 for r in rs)
    assert 50 <= ok <= 55
