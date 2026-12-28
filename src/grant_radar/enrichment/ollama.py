"""Provider Ollama (último recurso: nunca falla por rate limit, pero requiere
modelo descargado en el contenedor).

Para el gate, la cascada usa `OpenAICompatProvider` apuntando al `/v1` de
Ollama — así el mismo YAML sirve para Ollama, vLLM o llama.cpp. Este provider
nativo se conserva para el enrichment puntual y el drafter.
"""

from __future__ import annotations

import structlog

from grant_radar.enrichment.base import (
    EnrichmentResult,
    ProviderError,
)
from grant_radar.enrichment.prompt import (
    SYSTEM_PROMPT,
    build_user_prompt,
    parse_response_json,
)
from grant_radar.llm.ollama_client import OllamaClient, OllamaError

log = structlog.get_logger(__name__)


class OllamaProvider:
    name = "ollama"

    def __init__(self, client: OllamaClient) -> None:
        self.client = client
        self.model = getattr(client, "model", "ollama")

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        json_object: bool = True,
    ) -> str:
        try:
            response = await self.client.chat(
                system=system,
                user=user,
                temperature=0.1,
                max_tokens=max_tokens,
            )
        except OllamaError as exc:
            raise ProviderError(f"ollama: {exc}") from exc
        return response.content

    async def enrich(
        self,
        *,
        title: str,
        url: str,
        snippet: str,
        body_excerpt: str = "",
    ) -> EnrichmentResult:
        content = await self.complete(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(
                title=title, url=url, snippet=snippet, body_excerpt=body_excerpt,
            ),
            max_tokens=600,
        )
        try:
            payload = parse_response_json(content)
        except ValueError as exc:
            raise ProviderError(f"ollama parse: {exc}") from exc

        return EnrichmentResult(
            clean_title=payload.get("clean_title"),
            organism=payload.get("organism"),
            deadline=payload.get("deadline"),
            raw_response=content,
        )
