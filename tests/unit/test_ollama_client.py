"""Tests del cliente HTTP a Ollama (mockeando httpx)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grant_radar.llm.ollama_client import (
    ChatResponse,
    OllamaClient,
    OllamaError,
)


@pytest.fixture
def client() -> OllamaClient:
    return OllamaClient(base_url="http://ollama-test:11434", model="qwen2.5:14b-instruct-q4_K_M")


def _mock_response(json_data: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        json=json_data,
        request=httpx.Request("POST", "http://ollama-test:11434/api/chat"),
    )


@pytest.mark.asyncio
class TestHealth:
    async def test_health_ok_when_model_loaded(self, client: OllamaClient) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                200,
                json={"models": [{"name": "qwen2.5:14b-instruct-q4_K_M"}]},
                request=httpx.Request("GET", "http://x/api/tags"),
            )
            assert await client.health() is True

    async def test_health_false_when_model_missing(self, client: OllamaClient) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                200,
                json={"models": [{"name": "otro-modelo"}]},
                request=httpx.Request("GET", "http://x/api/tags"),
            )
            assert await client.health() is False

    async def test_health_false_on_network_error(self, client: OllamaClient) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = httpx.ConnectError("conn refused")
            assert await client.health() is False


@pytest.mark.asyncio
class TestChat:
    async def test_chat_returns_content(self, client: OllamaClient) -> None:
        fake_response = {
            "model": "qwen2.5:14b-instruct-q4_K_M",
            "message": {"role": "assistant", "content": "Hola, soy Qwen."},
            "eval_count": 12,
            "prompt_eval_count": 80,
            "total_duration": 1_500_000_000,
        }
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = _mock_response(fake_response)
            resp = await client.chat(system="Eres un asistente.", user="Hola")

        assert isinstance(resp, ChatResponse)
        assert resp.content == "Hola, soy Qwen."
        assert resp.eval_count == 12
        assert resp.prompt_eval_count == 80

    async def test_chat_sends_correct_payload(self, client: OllamaClient) -> None:
        captured: dict = {}
        fake_response = {"model": "x", "message": {"content": "ok"}}

        async def fake_post(self_, url, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return _mock_response(fake_response)

        with patch("httpx.AsyncClient.post", new=fake_post):
            await client.chat(system="SYS", user="USR", temperature=0.3, max_tokens=500)

        assert captured["url"] == "http://ollama-test:11434/api/chat"
        body = captured["json"]
        assert body["model"] == "qwen2.5:14b-instruct-q4_K_M"
        assert body["stream"] is False
        assert body["messages"][0] == {"role": "system", "content": "SYS"}
        assert body["messages"][1] == {"role": "user", "content": "USR"}
        assert body["options"]["temperature"] == 0.3
        assert body["options"]["num_predict"] == 500

    async def test_chat_raises_on_http_error(self, client: OllamaClient) -> None:
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.side_effect = httpx.ReadTimeout("timeout")
            with pytest.raises(OllamaError, match="chat request failed"):
                await client.chat(system="x", user="y")

    async def test_chat_raises_on_empty_content(self, client: OllamaClient) -> None:
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = _mock_response({"model": "x", "message": {"content": ""}})
            with pytest.raises(OllamaError, match="empty response"):
                await client.chat(system="x", user="y")
