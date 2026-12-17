# What broke

The first version looked done: tests passed and failover worked. A fault-injection run found the problems below.
Each section gives the failure, the number that showed it, what I changed, and what the change costs.
Numbers come from `evals/faults.py` (about 500 requests per scenario, time scaled down about 10x).

## 1. Calling a provider directly turns an outage into a retry storm

During a 10 s outage, an app calling the primary with SDK-style retries (2 retries) answered **53.6%** of requests
and sent **963** calls to a provider that was down, about twice the number of requests. Retries look safe in each
client and add up to extra load on the provider at the worst time. The gateway answered **100%** by moving to the
second provider.

## 2. Without a circuit breaker, every request still knocks on the dead provider first

Gateway v0 failed over correctly, but each request tried the dead primary first: **496** calls to it during the
outage. A breaker (opens after 5 failures, tries again after 3 s) cut that to **219** (down 56%), with the same
100% success.

**Cost:** after the primary recovers, traffic stays on the second provider until the breaker retries, which was
about 53 more requests in this run. If the second provider is the pricier one, that costs money.

## 3. The breaker made a full outage slightly worse than no gateway at all

With **both** providers down for 3 s, direct calls answered **86.4%** and gateway v1 answered **83.1%**. Two
reasons. The gateway failed fast with no backoff, while the SDK's retries waited long enough to see the providers
come back. And once both circuits were open, the gateway refused requests for up to 3 s **after** the providers had
recovered.

**Fix (v2):** if every circuit is open, try the providers anyway ("fail open"), and when every target fails, make
one more pass after 0.25 s. Result: **86.0%**, level with direct calls.
**Cost:** p95 latency in that scenario rose from 121 ms to 337 ms, and the gateway sent more calls to recovering
providers (554 vs 403).

## 4. A slow provider still costs a full timeout before failover

When 15% of primary calls never answered, p95 latency was **1,082 ms**, which is the 1 s timeout. Failover only
starts after the timeout.

**Fix (v2):** use a shorter timeout (0.4 s here) on the first target when there is a fallback. p95 fell to
**484 ms** (down 55%).
**Cost:** a legitimately slow answer, such as a long generation, gets cut off and re-run elsewhere. Set the first
timeout from your measured p99 for that route, and never apply it to streaming or long-output routes.

## 5. Checking the budget before the call lets a burst blow straight through it

300 requests arrived at once for a team with $0.50 left. v0 checked "spend < budget", saw $0 spent for every one of
them, and served all 300: **$1.44 spent, 188% over budget**.

**Fix (v1):** reserve the worst-case cost (the route's priciest model at `max_tokens`) atomically before the call,
then settle the real cost after. Result: 104 served, 196 refused with 402, **$0.4992 spent (99.8% of budget, never
over)**. In Redis this is one Lua script, so it holds across several gateway replicas.
**Cost:** the reservation is pessimistic, so near the limit it refuses some requests that would have fitted.

## 6. A per-minute rate limit allowed a full minute of burst

The token bucket held one minute of tokens. A team limited to 6,000 requests a minute flooded at 250 per second for
15 s and **never got a 429**. That is exactly the noisy-neighbour case the limit exists for.

**Fix:** the bucket now holds 5 s of the rate (`burst_seconds`, per team). The same flood got 1,742 refusals.

## 7. Not fixed: per-team rate limits do not fully protect a small team

Two teams share providers that accept 12 calls at once each. One floods; the other sends 5 requests a second.
With rate limits on, the small team's success went from **90% to 94%** (81 requests, too few to call it
significant). It still lost requests because the flood, even after limiting, sat close to the providers' capacity.
Rate limits cap a team's request rate. They do not reserve capacity for anyone else.

**Next:** per-team concurrency caps and a priority lane, so that interactive traffic is served before batch.

## Smaller things

- The breaker's half-open state lets every concurrent request through, not just one probe. Under load that is a
  small burst at a provider that may still be sick. Not fixed yet.
- Results move by about 1 point between runs, because the fake providers' random draws depend on timing.
- No streaming support yet, and telemetry is Prometheus only (OpenTelemetry tracing is next).
