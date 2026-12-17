"""Gateway config, loaded from YAML. See config/gateway.example.yaml."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ProviderCfg:
    name: str
    kind: str                      # anthropic | openai | ollama | fake
    base_url: str = ""
    api_key_env: str = ""
    timeout_s: float = 30.0
    fake: dict = field(default_factory=dict)   # fault settings for kind=fake

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


@dataclass
class Target:
    provider: str
    model: str


@dataclass
class TeamCfg:
    name: str
    key: str
    monthly_budget_usd: float
    requests_per_minute: int
    tokens_per_minute: int = 0      # 0 = no token limit
    allowed_routes: list[str] | None = None
    burst_seconds: float = 5.0      # bucket holds this many seconds of the per-minute rate (was 60 before the eval)


@dataclass
class BreakerCfg:
    failures_to_open: int = 5
    open_seconds: float = 30.0


@dataclass
class Config:
    providers: dict[str, ProviderCfg]
    routes: dict[str, list[Target]]          # public model alias -> ordered targets
    teams: dict[str, TeamCfg]                # by api key
    prices: dict[str, tuple[float, float]]   # model -> (usd per 1M input, per 1M output)
    breaker: BreakerCfg = field(default_factory=BreakerCfg)
    max_attempts: int = 3
    reserve_output_tokens: int = 1024        # used to estimate cost before the call
    use_breaker: bool = True
    reserve_budget: bool = True
    # added after the first eval run (see docs/WHAT_BROKE.md)
    first_attempt_timeout_s: float | None = None   # shorter timeout on the first target when a fallback exists
    retry_rounds: int = 0                          # extra passes over the route after a backoff, if all failed
    backoff_s: float = 0.25
    fail_open: bool = False                        # if every circuit is open, try the targets anyway

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        providers = {p["name"]: ProviderCfg(**p) for p in d["providers"]}
        routes = {k: [Target(**t) for t in v] for k, v in d["routes"].items()}
        teams = {t["key"]: TeamCfg(**t) for t in d["teams"]}
        prices = {m: tuple(v) for m, v in d.get("prices", {}).items()}
        opts = {k: d[k] for k in ("max_attempts", "reserve_output_tokens", "use_breaker", "reserve_budget",
                                  "first_attempt_timeout_s", "retry_rounds", "backoff_s", "fail_open") if k in d}
        return cls(providers, routes, teams, prices, BreakerCfg(**d.get("breaker", {})), **opts)

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        return cls.from_dict(yaml.safe_load(Path(path).read_text()))

    def price(self, model: str, tin: int, tout: int) -> float:
        pin, pout = self.prices.get(model, (0.0, 0.0))
        return (tin * pin + tout * pout) / 1_000_000
