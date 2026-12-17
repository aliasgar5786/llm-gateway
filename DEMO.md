# Demo (3 minutes)

1. Show the README table. "Same traffic, same outage. Calling the provider directly answers 54%. Through the gateway,
   100%."
2. `python -m pytest -q tests -k "failover or breaker"`: the failover and breaker tests.
3. Open docs/WHAT_BROKE.md, item 3: "My circuit breaker made a full outage slightly worse than no gateway. Here is
   why, and the fix." This is the part interviewers ask about.
4. Item 5: the budget race. "Checking the budget before the call let 300 requests spend 188% of it. Reserving the
   worst case atomically fixed it, and the Lua script keeps that true across replicas."
5. `curl localhost:8080/metrics | grep gw_` to show per-team cost and failover counters.
