"""Provider adapters. The gateway speaks the OpenAI chat-completions shape to clients and translates.

Every adapter returns a ProviderResult or raises ProviderError with `retryable` set:
  retryable: timeouts, connection errors, 429, 5xx, malformed responses
  not retryable: 400/401/403/404/422 (the request itself is wrong; another provider would reject it too,
                 or it is a key problem the gateway owner must fix)
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass

import httpx

from .config import ProviderCfg


@dataclass
class ProviderResult:
    text: str
    input_tokens: int
    output_tokens: int
    finish_reason: str = "stop"


class ProviderError(Exception):
    def __init__(self, msg: str, retryable: bool, status: int | None = None):
        super().__init__(msg)
        self.retryable, self.status = retryable, status


def _status_error(r: httpx.Response) -> ProviderError:
    s = r.status_code
    return ProviderError(f"HTTP {s}: {r.text[:200]}", retryable=(s == 429 or s >= 500), status=s)


def approx_tokens(messages: list[dict]) -> int:
    return max(1, sum(len(str(m.get("content", ""))) for m in messages) // 4)


class Provider:
    def __init__(self, cfg: ProviderCfg, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.client = client or httpx.AsyncClient(timeout=cfg.timeout_s)

    async def complete(self, model: str, messages: list[dict], max_tokens: int, timeout: float) -> ProviderResult:
        raise NotImplementedError

    async def _post(self, url, headers, body, timeout):
        try:
            r = await self.client.post(url, headers=headers, json=body, timeout=timeout)
        except httpx.TimeoutException as e:
            raise ProviderError(f"timeout: {e}", retryable=True) from e
        except httpx.HTTPError as e:
            raise ProviderError(f"connection: {e}", retryable=True) from e
        if r.status_code != 200:
            raise _status_error(r)
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError("malformed JSON from provider", retryable=True) from e


class AnthropicProvider(Provider):
    async def complete(self, model, messages, max_tokens, timeout):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        msgs = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        body = {"model": model, "max_tokens": max_tokens, "messages": msgs}
        if system:
            body["system"] = system
        d = await self._post((self.cfg.base_url or "https://api.anthropic.com") + "/v1/messages",
                             {"x-api-key": self.cfg.api_key, "anthropic-version": "2023-06-01"}, body, timeout)
        try:
            text = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text")
            u = d["usage"]
            return ProviderResult(text, u["input_tokens"], u["output_tokens"],
                                  "length" if d.get("stop_reason") == "max_tokens" else "stop")
        except (KeyError, TypeError) as e:
            raise ProviderError(f"unexpected response shape: {e}", retryable=True) from e


class OpenAIProvider(Provider):
    """OpenAI and anything OpenAI-compatible (Ollama at http://localhost:11434/v1, vLLM, etc.)."""

    async def complete(self, model, messages, max_tokens, timeout):
        base = self.cfg.base_url or "https://api.openai.com/v1"
        headers = {"authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}
        d = await self._post(base + "/chat/completions", headers,
                             {"model": model, "messages": messages, "max_tokens": max_tokens}, timeout)
        try:
            c = d["choices"][0]
            u = d.get("usage") or {}
            return ProviderResult(c["message"]["content"] or "", u.get("prompt_tokens", approx_tokens(messages)),
                                  u.get("completion_tokens", 0), c.get("finish_reason") or "stop")
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError(f"unexpected response shape: {e}", retryable=True) from e


class FakeProvider(Provider):
    """In-process provider with injectable faults, for tests and the fault-injection eval.

    fake settings: latency_ms [p50, p99], error_rate, status (for errors), timeout_rate, malformed_rate,
    down (bool), capacity (max concurrent calls before it answers 429), output_tokens. The eval changes `self.cfg.fake` while a run is going to start and stop outages.
    """

    def __init__(self, cfg, client=None, rng: random.Random | None = None):
        super().__init__(cfg, client)
        self.rng = rng or random.Random(0)
        self.calls = 0
        self.inflight = 0

    async def complete(self, model, messages, max_tokens, timeout):
        f = self.cfg.fake
        self.calls += 1
        cap = f.get("capacity")
        if cap and self.inflight >= cap:   # provider-side rate limit when too many concurrent calls
            await asyncio.sleep(0.005)
            raise ProviderError("HTTP 429: provider over capacity", retryable=True, status=429)
        self.inflight += 1
        try:
            return await self._complete(f, model, messages, max_tokens, timeout)
        finally:
            self.inflight -= 1

    async def _complete(self, f, model, messages, max_tokens, timeout):
        p50, p99 = f.get("latency_ms", [50, 200])
        # log-normal-ish latency with the given median and 99th percentile
        sigma = max(0.01, (p99 / p50) ** (1 / 2.326))
        lat = p50 * (sigma ** self.rng.gauss(0, 1)) / 1000
        if f.get("down"):
            await asyncio.sleep(min(lat, 0.02))
            raise ProviderError("HTTP 503: down", retryable=True, status=503)
        if self.rng.random() < f.get("timeout_rate", 0):
            lat = 1e9
        if lat > timeout:
            await asyncio.sleep(timeout)
            raise ProviderError("timeout", retryable=True)
        await asyncio.sleep(lat)
        if self.rng.random() < f.get("error_rate", 0):
            s = f.get("status", 500)
            raise ProviderError(f"HTTP {s}", retryable=(s == 429 or s >= 500), status=s)
        if self.rng.random() < f.get("malformed_rate", 0):
            raise ProviderError("malformed JSON from provider", retryable=True)
        tin = approx_tokens(messages)
        tout = min(max_tokens, f.get("output_tokens", 200))
        return ProviderResult(f"[{self.cfg.name}/{model}] ok", tin, tout)


KINDS = {"anthropic": AnthropicProvider, "openai": OpenAIProvider, "ollama": OpenAIProvider, "fake": FakeProvider}


def build(cfg: ProviderCfg, client: httpx.AsyncClient | None = None, seed: int = 0) -> Provider:
    if cfg.kind == "fake":
        return FakeProvider(cfg, client, random.Random(f"{cfg.name}-{seed}"))
    return KINDS[cfg.kind](cfg, client)
