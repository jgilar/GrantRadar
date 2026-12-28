"""Cliente HTTP async para Ollama (self-hosted en la red docker interna).

Ollama expone una API HTTP en puerto 11434 con dos endpoints clave:
- POST /api/chat — chat completions estilo OpenAI (sin streaming en este cliente).
- GET  /api/tags — lista los modelos cargados; usado para el healthcheck.

Privacidad: NO se loggean prompts ni respuestas por defecto. Solo metadatos
(modelo, latencia, tokens, longitudes) se persisten en `draft_runs`.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import structlog

log = structlog.get_logger(__name__)


@dataclass
class ChatResponse:
    content: str
    model: str
    eval_count: int | None = None      # tokens generados
    prompt_eval_count: int | None = None  # tokens del prompt
    total_duration_ns: int | None = None


class OllamaError(RuntimeError):
    """Error genérico al llamar a Ollama (red, modelo no cargado, timeout)."""


class OllamaClient:
    """Cliente minimalista. Una conexión por llamada (no pool).

    Para varias llamadas seguidas, instanciar una vez y reutilizar — httpx
    AsyncClient gestiona keep-alive transparentemente.
    """

    def __init__(
        self,
        base_url: str = "http://ollama:11434",
        model: str = "qwen2.5:14b-instruct-q4_K_M",
        timeout: float = 600.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    async def health(self) -> bool:
        """True si el server responde y el modelo configurado está cargado."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                resp.raise_for_status()
                data = resp.json()
                models = {m.get("name", "") for m in data.get("models", [])}
                return self.model in models
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("ollama.health.error", error=str(exc))
            return False

    async def chat(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 2000,
    ) -> ChatResponse:
        """Llama /api/chat con un mensaje system + un mensaje user.

        Sin streaming — espera la respuesta completa. Apropiado para drafting
        donde la respuesta se procesa entera.
        """
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
            },
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(f"{self.base_url}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            raise OllamaError(f"chat request failed: {exc}") from exc

        message = data.get("message") or {}
        content = message.get("content", "")
        if not content:
            raise OllamaError(f"empty response from model: {data}")

        return ChatResponse(
            content=content,
            model=data.get("model", self.model),
            eval_count=data.get("eval_count"),
            prompt_eval_count=data.get("prompt_eval_count"),
            total_duration_ns=data.get("total_duration"),
        )
