"""Adapter translation checked against recorded response shapes (no network)."""
import httpx
import pytest

from gateway.config import ProviderCfg
from gateway.providers import AnthropicProvider, OpenAIProvider, ProviderError


def mock(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_anthropic_request_and_response():
    seen = {}

    def h(req):
        seen.update(url=str(req.url), headers=req.headers, body=__import__("json").loads(req.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn",
                                         "usage": {"input_tokens": 12, "output_tokens": 3}})
    p = AnthropicProvider(ProviderCfg("a", "anthropic", api_key_env="X_FAKE"), mock(h))
    r = await p.complete("claude-sonnet-5-5", [{"role": "system", "content": "be brief"},
                                               {"role": "user", "content": "hi"}], 50, 5)
    assert seen["url"].endswith("/v1/messages") and seen["headers"]["anthropic-version"]
    assert seen["body"]["system"] == "be brief" and seen["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert (r.text, r.input_tokens, r.output_tokens) == ("hello", 12, 3)


@pytest.mark.anyio
async def test_openai_compatible_and_errors():
    def ok(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": "yo"}, "finish_reason": "length"}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 7}})
    p = OpenAIProvider(ProviderCfg("o", "openai", base_url="http://local/v1"), mock(ok))
    r = await p.complete("m", [{"role": "user", "content": "hi"}], 7, 5)
    assert (r.text, r.finish_reason, r.output_tokens) == ("yo", "length", 7)
    for status, retry in ((429, True), (503, True), (400, False), (401, False)):
        p = OpenAIProvider(ProviderCfg("o", "openai", base_url="http://local/v1"),
                           mock(lambda req, s=status: httpx.Response(s, text="x")))
        with pytest.raises(ProviderError) as e:
            await p.complete("m", [{"role": "user", "content": "hi"}], 7, 5)
        assert e.value.retryable is retry
    p = OpenAIProvider(ProviderCfg("o", "openai", base_url="http://local/v1"),
                       mock(lambda req: httpx.Response(200, text="not json")))
    with pytest.raises(ProviderError) as e:
        await p.complete("m", [{"role": "user", "content": "hi"}], 7, 5)
    assert e.value.retryable


@pytest.fixture
def anyio_backend():
    return "asyncio"
