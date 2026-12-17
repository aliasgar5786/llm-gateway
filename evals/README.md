# Evals

## Results in plain English

- **Headline:** during a 10 s outage, direct calls answered 53.6% and sent 963 calls to the dead provider; the gateway answered 100% and sent 219.
- **What it means:** failover plus a circuit breaker keeps the app up and takes load off a sick provider.
- **Baseline:** the app calling the primary itself with SDK-style retries (2 retries, 0.1 s then 0.2 s backoff).
- **Caveat:** simulated providers with scheduled faults; time scaled down about 10x; one run per cell, and results move by about 1 point between runs. v2 settings and the noisy-neighbour flood rate were changed after the first run (see docs/WHAT_BROKE.md). The first run is kept in fault_results_v1.json.

Run: `python evals/faults.py` (about 9 minutes), `python evals/overhead.py`.

