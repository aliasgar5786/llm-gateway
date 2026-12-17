# Evals

## Results in plain English

- **Headline:** during a 10 s outage, direct calls answered 53.6% and sent 963 calls to the dead provider; the gateway answered 100% and sent 219.
- **What it means:** failover plus a circuit breaker keeps the app up and takes load off a sick provider.
- **Baseline:** the app calling the primary itself with SDK-style retries (2 retries, 0.1 s then 0.2 s backoff).
- **Caveat:** simulated providers with scheduled faults; time scaled down about 10x; one run per cell, and results move by about 1 point between runs. v2 settings and the noisy-neighbour flood rate were changed after the first run (see docs/WHAT_BROKE.md). The first run is kept in fault_results_v1.json.

## Fault scenarios (second run; v2 added after the first)

| Scenario | System | Answered | p95 ms | Calls to primary | Served by secondary |
|---|---|---|---|---|---|
| steady | direct | 100.0% | 128 | 499 | 0 |
| steady | gateway-v0 | 100.0% | 127 | 499 | 0 |
| steady | gateway-v1 | 100.0% | 137 | 499 | 0 |
| steady | gateway-v2 | 100.0% | 126 | 499 | 0 |
| outage (primary down 5-15 s) | direct | 53.6% | 366 | 963 | 0 |
| outage (primary down 5-15 s) | gateway-v0 | 100.0% | 183 | 496 | 235 |
| outage (primary down 5-15 s) | gateway-v1 | 100.0% | 171 | 219 | 288 |
| outage (primary down 5-15 s) | gateway-v2 | 100.0% | 171 | 219 | 288 |
| brownout (30% 5xx all run) | direct | 98.2% | 423 | 673 | 0 |
| brownout (30% 5xx all run) | gateway-v0 | 100.0% | 196 | 495 | 147 |
| brownout (30% 5xx all run) | gateway-v1 | 100.0% | 197 | 428 | 193 |
| brownout (30% 5xx all run) | gateway-v2 | 100.0% | 197 | 428 | 193 |
| hangs (15% never answer) | direct | 99.8% | 1170 | 576 | 0 |
| hangs (15% never answer) | gateway-v0 | 100.0% | 1075 | 498 | 80 |
| hangs (15% never answer) | gateway-v1 | 100.0% | 1082 | 498 | 84 |
| hangs (15% never answer) | gateway-v2 | 100.0% | 484 | 498 | 84 |
| rate limited (50% 429) | direct | 85.1% | 518 | 855 | 0 |
| rate limited (50% 429) | gateway-v0 | 100.0% | 224 | 478 | 251 |
| rate limited (50% 429) | gateway-v1 | 100.0% | 230 | 299 | 338 |
| rate limited (50% 429) | gateway-v2 | 100.0% | 233 | 285 | 338 |
| both down 8-11 s | direct | 86.4% | 365 | 626 | 0 |
| both down 8-11 s | gateway-v0 | 84.3% | 135 | 479 | 0 |
| both down 8-11 s | gateway-v1 | 83.1% | 121 | 403 | 0 |
| both down 8-11 s | gateway-v2 | 86.0% | 337 | 554 | 1 |

## Budget race: 300 simultaneous requests, $0.50 left

| System | Served | Refused (402) | Spent | Over budget |
|---|---|---|---|---|
| gateway-v0 | 300 | 0 | $1.4400 | 188% |
| gateway-v1 | 104 | 196 | $0.4992 | 0% |

## Noisy neighbour (after the burst fix): batch team floods 250 req/s, chat team sends 5 req/s

| Per-team limits | Batch answered | Batch refused (429) | Chat answered | Chat p95 ms |
|---|---|---|---|---|
| off | 86% | 0 | 90% (81 requests) | 167 |
| on | 50% | 1742 | 94% (81 requests) | 217 |

Before the burst fix (60 s bucket), the same flood with limits on got 0 refusals.

## Gateway overhead (real HTTP, one uvicorn worker, provider stub answers instantly)

| Concurrency | Direct p50 / p95 | Gateway, memory | Gateway, Redis |
|---|---|---|---|
| 1 | 1.8 / 2.4 ms | 4.3 / 6.1 ms | 6.0 / 8.1 ms |
| 20 | 28.7 / 94.8 ms | 44.2 / 125.7 ms | 51.2 / 126.7 ms |

At 20 concurrent calls the single Python worker is the bottleneck (gateway, stub and load generator share one machine); run more workers in production.

## First run (v0 and v1 only), kept for the record

| Scenario | System | Answered | p95 ms | Calls to primary |
|---|---|---|---|---|
| steady | direct | 100.0% | 128 | 499 |
| steady | gateway-v0 | 100.0% | 128 | 499 |
| steady | gateway-v1 | 100.0% | 128 | 499 |
| outage (primary down 5-15 s) | direct | 53.6% | 365 | 963 |
| outage (primary down 5-15 s) | gateway-v0 | 100.0% | 184 | 496 |
| outage (primary down 5-15 s) | gateway-v1 | 100.0% | 178 | 219 |
| brownout (30% 5xx all run) | direct | 97.4% | 424 | 688 |
| brownout (30% 5xx all run) | gateway-v0 | 100.0% | 197 | 495 |
| brownout (30% 5xx all run) | gateway-v1 | 100.0% | 196 | 428 |
| hangs (15% never answer) | direct | 100.0% | 1177 | 579 |
| hangs (15% never answer) | gateway-v0 | 100.0% | 1083 | 498 |
| hangs (15% never answer) | gateway-v1 | 100.0% | 1072 | 498 |
| rate limited (50% 429) | direct | 86.0% | 514 | 864 |
| rate limited (50% 429) | gateway-v0 | 100.0% | 228 | 478 |
| rate limited (50% 429) | gateway-v1 | 100.0% | 222 | 299 |
| both down 8-11 s | direct | 86.4% | 364 | 626 |
| both down 8-11 s | gateway-v0 | 84.3% | 133 | 479 |
| both down 8-11 s | gateway-v1 | 83.1% | 135 | 403 |
