"""How much latency does the gateway add? Real HTTP through uvicorn, provider set to answer instantly.

Compares: a request straight to a tiny OpenAI-compatible stub server, versus the same request through the
gateway (which then calls that stub over HTTP). Runs with the in-memory backend and with Redis.
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
STUB = '''
from fastapi import FastAPI
app = FastAPI()
@app.post("/v1/chat/completions")
async def c(body: dict):
    return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
'''


def start(cmd, env=None, cwd=None):
    return subprocess.Popen(cmd, env={**os.environ, **(env or {})}, cwd=cwd,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def wait_up(url):
    async with httpx.AsyncClient() as c:
        for _ in range(100):
            try:
                await c.get(url)
                return
            except httpx.HTTPError:
                await asyncio.sleep(0.1)


async def bench(url, headers, n=2000, conc=1):
    lat = []
    async with httpx.AsyncClient(timeout=10) as c:
        body = {"model": "smart", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10}
        for _ in range(50):
            await c.post(url, json=body, headers=headers)
        sem = asyncio.Semaphore(conc)

        async def one():
            async with sem:
                s = time.perf_counter()
                r = await c.post(url, json=body, headers=headers)
                assert r.status_code == 200, r.text
                lat.append((time.perf_counter() - s) * 1000)
        await asyncio.gather(*[one() for _ in range(n)])
    lat.sort()
    return {"p50_ms": round(statistics.median(lat), 2), "p95_ms": round(lat[int(.95 * len(lat))], 2),
            "p99_ms": round(lat[int(.99 * len(lat))], 2)}


async def main():
    tmp = Path(tempfile.mkdtemp())
    (tmp / "stub.py").write_text(STUB)
    cfg = {"providers": [{"name": "stub", "kind": "openai", "base_url": "http://127.0.0.1:8701/v1", "timeout_s": 5}],
           "routes": {"smart": [{"provider": "stub", "model": "m"}]}, "prices": {"m": [1, 1]},
           "teams": [{"name": "t", "key": "k", "monthly_budget_usd": 1e9, "requests_per_minute": 10_000_000}]}
    (tmp / "gw.yaml").write_text(yaml.safe_dump(cfg))
    procs = [start([sys.executable, "-m", "uvicorn", "stub:app", "--port", "8701", "--log-level", "warning"], cwd=tmp)]
    redis = start(["redis-server", "--port", "6390", "--save", "", "--appendonly", "no"])
    procs.append(redis)
    procs.append(start([sys.executable, "-m", "uvicorn", "gateway.app:app_from_env", "--factory", "--port", "8702",
                        "--log-level", "warning"], {"GATEWAY_CONFIG": str(tmp / "gw.yaml")}, cwd=ROOT))
    procs.append(start([sys.executable, "-m", "uvicorn", "gateway.app:app_from_env", "--factory", "--port", "8703",
                        "--log-level", "warning"], {"GATEWAY_CONFIG": str(tmp / "gw.yaml"),
                                                     "REDIS_URL": "redis://127.0.0.1:6390/0"}, cwd=ROOT))
    try:
        for port in (8701, 8702, 8703):
            await wait_up(f"http://127.0.0.1:{port}/docs")
        h = {"authorization": "Bearer k"}
        out = {}
        for conc in (1, 20):
            out[f"conc{conc}"] = {
                "direct": await bench("http://127.0.0.1:8701/v1/chat/completions", {}, conc=conc),
                "gateway_memory": await bench("http://127.0.0.1:8702/v1/chat/completions", h, conc=conc),
                "gateway_redis": await bench("http://127.0.0.1:8703/v1/chat/completions", h, conc=conc),
            }
        print(json.dumps(out, indent=1))
        Path(__file__).with_name("overhead_results.json").write_text(json.dumps(out, indent=1))
    finally:
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    asyncio.run(main())
