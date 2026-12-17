# LLM gateway with fallback routing

One proxy that every LLM call goes through. It gives each team an API key with a monthly budget and a rate limit,
tries providers in order (Anthropic, OpenAI, a local Ollama model) when one fails, and exposes Prometheus metrics.
Clients use the normal OpenAI SDK pointed at the gateway.

## Results in plain English

- **Headline:** during a provider outage, an app calling the provider directly answered **54%** of requests and hit
  the dead provider with **963** calls. Through the gateway, **100%** were answered, and the circuit breaker cut
  calls to the dead provider to **219**.
- **Budgets hold under a burst:** 300 simultaneous requests against $0.50 of budget: the naive check overspent by
  **188%**; reserving cost before the call kept spend at **$0.4992**, never over.
- **Overhead:** about **2.5 ms** per call at the median (**4 ms** with Redis), against provider calls that take
  0.5 to 10 s.
- **Baseline:** the same traffic sent straight to the primary provider with SDK-style retries.
- **Caveat:** providers are simulated, with faults injected on a schedule and time scaled down about 10x. There is
  no API key in my build environment, so no real-provider run yet. Three of the fixes below were made after the first
  eval run showed the problems; all runs are kept and reported. [What broke](docs/WHAT_BROKE.md) is the most useful
  file in this repo.

| Scenario (about 500 requests each) | Direct, answered | Gateway v2, answered | Calls to the failing provider, direct / gateway | p95 latency, direct / gateway |
|---|---|---|---|---|
| Steady | 100% | 100% | 499 / 499 | 128 / 126 ms |
| Primary down for 10 s | 53.6% | 100% | 963 / 219 | 366 / 171 ms |
| Primary returns 30% server errors | 98.2% | 100% | 673 / 428 | 423 / 197 ms |
| Primary rate-limits half the calls (429) | 85.1% | 100% | 855 / 285 | 518 / 233 ms |
| 15% of primary calls hang | 99.8% | 100% | 576 / 498 | 1,170 / 484 ms |
| Both providers down for 3 s | 86.4% | 86.0% | 626 / 554 | 365 / 337 ms |

Full tables for v0, v1 and v2, the budget race and the noisy-neighbour test: [evals/RESULTS.md](evals/RESULTS.md).

## How it works

```
client (OpenAI SDK, team key) -> /v1/chat/completions
  1. auth: key -> team; route allowed for this team?
  2. rate limit: token bucket per team (requests and tokens per minute, 5 s burst)       Redis Lua, atomic
  3. budget: reserve the worst-case cost of this call; refuse with 402 if it would go over  Redis Lua, atomic
  4. route: try targets in order, skipping providers whose circuit is open
       retry on timeout, connection error, 429, 5xx, malformed reply; never on 400/401/403/422
       shorter timeout on the first target when a fallback exists; one more pass after a backoff if all failed
  5. settle the real cost; metrics; reply in OpenAI shape with x-gateway-provider and x-gateway-cost-usd headers
```

- `gateway/providers.py`: Anthropic Messages API, OpenAI-compatible (OpenAI, Ollama, vLLM), and a fake provider
  with injectable faults.
- `gateway/router.py`: ordered failover, circuit breaker, retry rules.
- `gateway/limits.py`: token bucket and budget reservation, Redis and in-memory backends.
- `gateway/app.py`: FastAPI app, `/v1/chat/completions`, `/v1/usage`, `/healthz`, `/metrics`.

## Run it

```bash
pip install -e ".[dev]"
python -m pytest -q                                   # 18 tests
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...       # whichever you have
REDIS_URL=redis://localhost:6379/0 GATEWAY_CONFIG=config/gateway.example.yaml \
  uvicorn gateway.app:app_from_env --factory --port 8080
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8080/v1", api_key="gw-support-FAKE-KEY")
client.chat.completions.create(model="smart", messages=[{"role": "user", "content": "hi"}])
```

`docker compose up` starts the gateway, Redis and Prometheus (the compose file is included but was not run in my
build environment). Evals: `python evals/faults.py` (about 9 minutes) and `python evals/overhead.py`.

## Not done yet

Streaming, OpenTelemetry traces and a Grafana dashboard, per-team concurrency caps and priority lanes (see
[What broke](docs/WHAT_BROKE.md), item 7), a single-probe half-open breaker, and a real-provider run.

Built independently. MIT licence.
