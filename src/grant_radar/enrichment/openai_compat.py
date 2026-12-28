"""Cliente OpenAI-compatible: Groq, OpenRouter y cualquier modelo autoalojado.

Todos exponen `/v1/chat/completions` con esquema OpenAI — también Ollama, vLLM
y llama.cpp. Es la pieza que permite apuntar la cascada del gate a un modelo
propio **por configuración**, sin tocar código.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from grant_radar.enrichment.base import (
    EnrichmentResult,
    ProviderError,
    TransientProviderError,
    network_error,
    raise_for_status,
)
from grant_radar.enrichment.prompt import (
    SYSTEM_PROMPT,
    build_user_prompt,
    parse_response_json,
)

log = structlog.get_logger(__name__)


class OpenAICompatProvider:
    """Provider para APIs OpenAI-compatible (Groq, OpenRouter, Ollama, vLLM...)."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        extra_headers: dict[str, str] | None = None,
        extra_body: dict[str, Any] | None = None,
        reasoning_reserve: int = 0,
        json_mode: bool = True,
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.extra_headers = extra_headers or {}
        # Parámetros propios de cada API (`reasoning_effort` en Groq...). Se
        # aplican los últimos, así que también pueden sustituir a uno estándar.
        self.extra_body = extra_body or {}
        # Un modelo que razona gasta parte de `max_tokens` antes de escribir la
        # respuesta. Esto se suma a lo que pida quien llama, que solo cuenta la
        # respuesta.
        self.reasoning_reserve = reasoning_reserve
        self.json_mode = json_mode

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        json_object: bool = True,
    ) -> str:
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
            "max_tokens": max_tokens + self.reasoning_reserve,
        }
        if json_object and self.json_mode:
            body["response_format"] = {"type": "json_object"}
        body.update(self.extra_body)

        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    json=body,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise network_error(self.name, exc) from exc

        raise_for_status(self.name, resp)

        try:
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            # Un 200 sin texto: la pata está viva y la siguiente puede salir bien.
            raise TransientProviderError(f"{self.name} sin texto: {exc!r}") from exc

    async def enrich(
        self,
        *,
        title: str,
        url: str,
        snippet: str,
        body_excerpt: str = "",
    ) -> EnrichmentResult:
        text = await self.complete(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(
                title=title, url=url, snippet=snippet, body_excerpt=body_excerpt,
            ),
            max_tokens=600,
        )
        try:
            payload = parse_response_json(text)
        except ValueError as exc:
            raise ProviderError(f"{self.name} parse: {exc}") from exc

        return EnrichmentResult(
            clean_title=payload.get("clean_title"),
            organism=payload.get("organism"),
            deadline=payload.get("deadline"),
            raw_response=text,
        )
