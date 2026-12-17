"""FastAPI app. OpenAI-compatible: point any OpenAI SDK at http://gateway/v1 with a team key."""
from __future__ import annotations

import os
import time
import uuid

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

from . import providers as P
from .config import Config
from .limits import MemoryLimits, RedisLimits
from .router import Router


def _err(status: int, code: str, msg: str, headers: dict | None = None):
    return JSONResponse({"error": {"type": code, "message": msg}}, status_code=status, headers=headers)


def create_app(cfg: Config, limits=None, provider_map=None, seed: int = 0) -> FastAPI:
    app = FastAPI(title="llm-gateway")
    limits = limits or MemoryLimits()
    provs = provider_map or {n: P.build(c, seed=seed) for n, c in cfg.providers.items()}
    router = Router(cfg, provs)
    reg = CollectorRegistry()
    m_req = Counter("gw_requests_total", "requests", ["team", "route", "outcome"], registry=reg)
    m_att = Counter("gw_provider_attempts_total", "provider attempts", ["provider", "ok"], registry=reg)
    m_fail = Counter("gw_failovers_total", "requests served by a non-primary target", ["route"], registry=reg)
    m_cost = Counter("gw_cost_usd_total", "spend", ["team", "model"], registry=reg)
    m_lat = Histogram("gw_request_seconds", "end-to-end latency", ["route"], registry=reg,
                      buckets=(.05, .1, .25, .5, 1, 2, 5, 10, 30))
    app.state.router, app.state.limits, app.state.cfg, app.state.providers = router, limits, cfg, provs

    @app.post("/v1/chat/completions")
    async def chat(req: Request, authorization: str = Header(default="")):
        t0 = time.monotonic()
        key = authorization.removeprefix("Bearer ").strip()
        team = cfg.teams.get(key)
        if not team:
            return _err(401, "auth", "unknown gateway key")
        body = await req.json()
        route, messages = body.get("model"), body.get("messages") or []
        max_tokens = int(body.get("max_tokens") or cfg.reserve_output_tokens)
        if route not in cfg.routes:
            return _err(404, "model_not_found", f"no route '{route}'. Known: {sorted(cfg.routes)}")
        if team.allowed_routes is not None and route not in team.allowed_routes:
            return _err(403, "route_not_allowed", f"team {team.name} may not use {route}")

        rps = team.requests_per_minute / 60
        ok, wait = await limits.take(f"rpm:{team.name}", max(1.0, rps * team.burst_seconds), rps)
        if not ok:
            m_req.labels(team.name, route, "rate_limited").inc()
            return _err(429, "rate_limited", f"{team.name} is over {team.requests_per_minute} requests/min",
                        {"retry-after": f"{max(1, round(wait))}"})
        if team.tokens_per_minute:
            est_tok = P.approx_tokens(messages) + max_tokens
            tps = team.tokens_per_minute / 60
            ok, wait = await limits.take(f"tpm:{team.name}", max(est_tok, tps * team.burst_seconds), tps, est_tok)
            if not ok:
                m_req.labels(team.name, route, "rate_limited").inc()
                return _err(429, "rate_limited", f"{team.name} is over {team.tokens_per_minute} tokens/min",
                            {"retry-after": f"{max(1, round(wait))}"})

        estimate = router.estimate_cost(route, messages, max_tokens)
        if cfg.reserve_budget:
            if not await limits.reserve(team.name, estimate, team.monthly_budget_usd):
                m_req.labels(team.name, route, "over_budget").inc()
                return _err(402, "budget_exceeded", f"{team.name} monthly budget ${team.monthly_budget_usd:.2f} reached")
        elif await limits.get_spend(team.name) >= team.monthly_budget_usd:
            m_req.labels(team.name, route, "over_budget").inc()
            return _err(402, "budget_exceeded", f"{team.name} monthly budget ${team.monthly_budget_usd:.2f} reached")

        rr = await router.call(route, messages, max_tokens)
        for a in rr.attempts:
            if not a.skipped:
                m_att.labels(a.provider, str(a.ok).lower()).inc()
        if rr.result is None:
            if cfg.reserve_budget:
                await limits.add_spend(team.name, -estimate)
            m_req.labels(team.name, route, "failed").inc()
            status = rr.error.status if rr.error and rr.error.status and not rr.error.retryable else 503
            return _err(status, "upstream_failed", str(rr.error),
                        {"x-gateway-attempts": ";".join(f"{a.provider}:{a.error}" for a in rr.attempts)})
        res, tgt = rr.result, rr.target
        cost = cfg.price(tgt.model, res.input_tokens, res.output_tokens)
        await limits.add_spend(team.name, cost - estimate if cfg.reserve_budget else cost)
        m_cost.labels(team.name, tgt.model).inc(cost)
        if tgt is not cfg.routes[route][0]:
            m_fail.labels(route).inc()
        m_req.labels(team.name, route, "ok").inc()
        m_lat.labels(route).observe(time.monotonic() - t0)
        return JSONResponse({
            "id": f"gw-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "model": tgt.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": res.text},
                         "finish_reason": res.finish_reason}],
            "usage": {"prompt_tokens": res.input_tokens, "completion_tokens": res.output_tokens,
                      "total_tokens": res.input_tokens + res.output_tokens},
        }, headers={"x-gateway-provider": tgt.provider, "x-gateway-cost-usd": f"{cost:.6f}",
                    "x-gateway-attempts": str(len([a for a in rr.attempts if not a.skipped]))})

    @app.get("/v1/usage")
    async def usage(authorization: str = Header(default="")):
        team = cfg.teams.get(authorization.removeprefix("Bearer ").strip())
        if not team:
            return _err(401, "auth", "unknown gateway key")
        spent = await limits.get_spend(team.name)
        return {"team": team.name, "spent_usd": round(spent, 6), "budget_usd": team.monthly_budget_usd}

    @app.get("/healthz")
    async def health():
        return {"providers": {n: b.state for n, b in router.breakers.items()}}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(reg), media_type=CONTENT_TYPE_LATEST)

    return app


def app_from_env() -> FastAPI:
    cfg = Config.load(os.environ.get("GATEWAY_CONFIG", "config/gateway.example.yaml"))
    url = os.environ.get("REDIS_URL")
    return create_app(cfg, RedisLimits(url) if url else MemoryLimits())
