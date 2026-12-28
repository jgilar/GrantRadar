"""Tests del módulo enrichment: prompts, parser, cascada con fallback 429."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grant_radar.enrichment.base import (
    EnrichmentResult,
    ProviderError,
    RateLimitError,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.enrichment.gemini import GeminiProvider
from grant_radar.enrichment.openai_compat import OpenAICompatProvider
from grant_radar.enrichment.prompt import (
    build_user_prompt,
    parse_response_json,
)


class TestParseResponseJson:
    def test_plain_json(self) -> None:
        out = parse_response_json('{"clean_title": "X", "organism": "Y"}')
        assert out == {"clean_title": "X", "organism": "Y"}

    def test_markdown_fenced(self) -> None:
        raw = '```json\n{"clean_title": "X"}\n```'
        out = parse_response_json(raw)
        assert out["clean_title"] == "X"

    def test_with_prefix_text(self) -> None:
        raw = 'Aquí tienes el JSON: {"clean_title": "X", "organism": null}\nFin.'
        out = parse_response_json(raw)
        assert out["clean_title"] == "X"
        assert out["organism"] is None

    def test_empty_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_response_json("")

    def test_no_json_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_response_json("solo texto sin nada estructurado")


class TestBuildUserPrompt:
    def test_includes_all_fields(self) -> None:
        p = build_user_prompt(title="Conv X", url="https://x.org", snippet="snippet")
        assert "Conv X" in p
        assert "https://x.org" in p
        assert "snippet" in p

    def test_truncates_long_snippet(self) -> None:
        long_snippet = "a" * 2000
        p = build_user_prompt(title="t", url="u", snippet=long_snippet)
        assert len(p) < 1500


# Helpers para mock HTTP
def _gemini_response(json_text: str) -> httpx.Response:
    body = {
        "candidates": [{"content": {"parts": [{"text": json_text}]}}]
    }
    return httpx.Response(
        200, json=body,
        request=httpx.Request("POST", "https://x"),
    )


def _openai_response(json_text: str) -> httpx.Response:
    body = {"choices": [{"message": {"content": json_text}}]}
    return httpx.Response(
        200, json=body, request=httpx.Request("POST", "https://x"),
    )


@pytest.mark.asyncio
class TestGeminiProvider:
    async def test_ok_response(self) -> None:
        provider = GeminiProvider(api_key="fake-key")
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = _gemini_response(
                '{"clean_title": "Conv 2026", "organism": "Fundación X", "deadline": "2026-12-31"}'
            )
            result = await provider.enrich(title="t", url="u", snippet="s")
        assert result.clean_title == "Conv 2026"
        assert result.organism == "Fundación X"
        assert result.deadline == "2026-12-31"

    async def test_429_raises_rate_limit(self) -> None:
        provider = GeminiProvider(api_key="fake-key")
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = httpx.Response(
                429, text="Quota exceeded",
                request=httpx.Request("POST", "https://x"),
            )
            with pytest.raises(RateLimitError):
                await provider.enrich(title="t", url="u", snippet="s")

    async def test_500_raises_provider_error(self) -> None:
        provider = GeminiProvider(api_key="fake-key")
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = httpx.Response(
                500, text="server error",
                request=httpx.Request("POST", "https://x"),
            )
            with pytest.raises(ProviderError):
                await provider.enrich(title="t", url="u", snippet="s")


@pytest.mark.asyncio
class TestOpenAICompatProvider:
    async def test_ok_response(self) -> None:
        provider = OpenAICompatProvider(
            name="groq", base_url="https://x", api_key="k", model="m",
        )
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = _openai_response(
                '{"clean_title": "T", "organism": "O", "deadline": null}'
            )
            r = await provider.enrich(title="t", url="u", snippet="s")
        assert r.clean_title == "T"
        assert r.organism == "O"
        assert r.deadline is None

    async def test_429_raises_rate_limit(self) -> None:
        provider = OpenAICompatProvider(
            name="groq", base_url="https://x", api_key="k", model="m",
        )
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = httpx.Response(
                429, text="rate limited",
                request=httpx.Request("POST", "https://x"),
            )
            with pytest.raises(RateLimitError):
                await provider.enrich(title="t", url="u", snippet="s")


# Mock providers para test cascade
class _FakeProvider:
    def __init__(self, name: str, behavior: str, result: EnrichmentResult | None = None) -> None:
        self.name = name
        self.behavior = behavior
        self.result = result
        self.calls = 0

    async def enrich(
        self,
        *,
        title: str,
        url: str,
        snippet: str,
        body_excerpt: str = "",
    ) -> EnrichmentResult:
        self.calls += 1
        if self.behavior == "ratelimit":
            raise RateLimitError(f"{self.name} 429")
        if self.behavior == "error":
            raise ProviderError(f"{self.name} fail")
        return self.result or EnrichmentResult(clean_title=f"from-{self.name}")


@pytest.mark.asyncio
class TestCascade:
    async def test_first_success_returns_immediately(self) -> None:
        a = _FakeProvider("a", "ok")
        b = _FakeProvider("b", "ok")
        cascade = CascadeEnricher([a, b])
        result = await cascade.enrich(title="t", url="u", snippet="s")
        assert result.clean_title == "from-a"
        assert a.calls == 1
        assert b.calls == 0

    async def test_429_falls_through_to_next(self) -> None:
        a = _FakeProvider("a", "ratelimit")
        b = _FakeProvider("b", "ok")
        cascade = CascadeEnricher([a, b])
        result = await cascade.enrich(title="t", url="u", snippet="s")
        assert result.clean_title == "from-b"
        assert a.calls == 1
        assert b.calls == 1

    async def test_provider_error_falls_through(self) -> None:
        a = _FakeProvider("a", "error")
        b = _FakeProvider("b", "ok")
        cascade = CascadeEnricher([a, b])
        result = await cascade.enrich(title="t", url="u", snippet="s")
        assert result.clean_title == "from-b"

    async def test_all_fail_returns_empty(self) -> None:
        a = _FakeProvider("a", "ratelimit")
        b = _FakeProvider("b", "error")
        cascade = CascadeEnricher([a, b])
        result = await cascade.enrich(title="t", url="u", snippet="s")
        # Vacío — no rompe el flujo
        assert result.clean_title is None
        assert result.organism is None
        assert result.deadline is None

    async def test_cooldown_skips_provider(self) -> None:
        """Tras un 429 el provider entra en cooldown y la próxima llamada
        lo salta hasta que expire."""
        a = _FakeProvider("a", "ratelimit")
        b = _FakeProvider("b", "ok")
        cascade = CascadeEnricher([a, b], rate_limit_cooldown_seconds=60.0)
        # Primera llamada: a falla 429, b responde
        await cascade.enrich(title="t", url="u", snippet="s")
        # Segunda llamada inmediata: a se salta (en cooldown), b responde
        await cascade.enrich(title="t2", url="u2", snippet="s2")
        assert a.calls == 1   # Solo una vez
        assert b.calls == 2   # Dos veces (sirvió ambas)

    async def test_empty_providers_raises(self) -> None:
        with pytest.raises(ValueError):
            CascadeEnricher([])
