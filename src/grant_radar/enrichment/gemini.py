"""Provider Gemini (Google) — REST API directa, sin SDK.

Cuotas free medidas en el panel del usuario (ago-2026), NO las de los blogs:
- `gemini-flash-lite-latest`: 15 RPM / 500 RPD / 250K TPM → pata primaria del gate.
- `gemma-4-31b-it` servido por esta misma API: 30 RPM / 15K RPD / 16K TPM.
- `gemini-flash-latest` normal: 5 RPM / 20 RPD → solo escalación puntual.

`gemini-2.0-flash` fue retirado del API y devuelve 404: usar siempre alias
`-latest`, que no caduca.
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

GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{model}:generateContent"
)


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-flash-lite-latest",
        timeout: float = 60.0,
        json_mode: bool = True,
        extra_config: dict[str, Any] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        # Los Gemma servidos por esta API ignoran `responseMimeType`: pedirlo solo
        # añade ruido.
        self.json_mode = json_mode
        # Parámetros de `generationConfig` propios de un modelo
        # (`thinkingConfig` en Gemma 4).
        self.extra_config = extra_config or {}

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        json_object: bool = True,
    ) -> str:
        endpoint = GEMINI_ENDPOINT.format(model=self.model)
        generation_config: dict = {
            "temperature": 0.1,
            "maxOutputTokens": max_tokens,
        }
        if json_object and self.json_mode:
            generation_config["responseMimeType"] = "application/json"
        generation_config.update(self.extra_config)

        body = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": generation_config,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    endpoint,
                    # En cabecera y no en `?key=`: la URL acaba en los logs.
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise network_error("gemini", exc) from exc

        raise_for_status("gemini", resp)

        try:
            data = resp.json()
            candidate = data["candidates"][0]
            # Un modelo que razona (Gemma 4) manda primero partes marcadas
            # `thought`. La respuesta son las demás.
            text = "".join(
                part.get("text", "")
                for part in candidate["content"]["parts"]
                if not part.get("thought")
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            # Un 200 sin texto: la pata está viva y la siguiente puede salir bien.
            raise TransientProviderError(f"gemini sin texto: {exc!r}") from exc

        # Un corte por presupuesto de salida deja el JSON a medias. Se registra
        # para que se vea en el log en vez de aparecer como "JSON ilegible".
        if candidate.get("finishReason") == "MAX_TOKENS":
            usage = data.get("usageMetadata", {})
            log.warning(
                "gemini.truncated",
                model=self.model,
                max_tokens=max_tokens,
                output_tokens=usage.get("candidatesTokenCount"),
                thoughts=usage.get("thoughtsTokenCount"),
            )
        return text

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
            raise ProviderError(f"gemini parse: {exc}") from exc

        return EnrichmentResult(
            clean_title=payload.get("clean_title"),
            organism=payload.get("organism"),
            deadline=payload.get("deadline"),
            raw_response=text,
        )
