"""Construcción de la cascada del gate a partir de `config/gate.yaml`.

El gate es agnóstico al proveedor por diseño: apuntar a un modelo autoalojado
(Ollama hoy, vLLM o la instancia del drafter mañana) es cambiar el YAML, no el
código. Una pata sin credencial disponible se salta con un log, no rompe.
"""

from __future__ import annotations

import os
from typing import Any

import structlog

from grant_radar.config.settings import Settings, load_gate_config
from grant_radar.enrichment.base import Provider
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.enrichment.gemini import GeminiProvider
from grant_radar.enrichment.openai_compat import OpenAICompatProvider

log = structlog.get_logger(__name__)

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

DEFAULT_BATCH_SIZE = 10
DEFAULT_TIMEOUT_SECONDS = 60.0


def _build_leg(entry: dict[str, Any], settings: Settings) -> Provider | None:
    """Instancia una pata. Devuelve None si le falta la credencial o el destino."""
    kind = str(entry.get("provider", "")).strip()
    model = str(entry.get("model", "")).strip()
    if not kind or not model:
        log.warning("gate.cascade.leg_incomplete", entry=entry)
        return None

    timeout = float(entry.get("timeout", DEFAULT_TIMEOUT_SECONDS))
    # Parámetros que solo entiende esa API (p. ej. `reasoning_effort` en Groq).
    extra_body = dict(entry.get("extra_body") or {})
    reasoning_reserve = int(entry.get("reasoning_reserve", 0))

    if kind == "gemini":
        if not settings.gemini_api_key:
            return None
        return GeminiProvider(
            settings.gemini_api_key,
            model=model,
            timeout=timeout,
            json_mode=bool(entry.get("json_mode", True)),
            extra_config=extra_body,
        )

    if kind == "groq":
        if not settings.groq_api_key:
            return None
        return OpenAICompatProvider(
            name="groq",
            base_url=GROQ_BASE_URL,
            api_key=settings.groq_api_key,
            model=model,
            timeout=timeout,
            extra_body=extra_body,
            reasoning_reserve=reasoning_reserve,
        )

    if kind == "openrouter":
        if not settings.openrouter_api_key:
            return None
        return OpenAICompatProvider(
            name="openrouter",
            base_url=OPENROUTER_BASE_URL,
            api_key=settings.openrouter_api_key,
            model=model,
            timeout=timeout,
            extra_body=extra_body,
            reasoning_reserve=reasoning_reserve,
            # Varios modelos free de OpenRouter no soportan response_format.
            json_mode=bool(entry.get("json_mode", False)),
            extra_headers={
                "HTTP-Referer": "https://github.com/jgilar/GrantRadar",
                "X-Title": "GrantRadar",
            },
        )

    if kind == "openai_compat":
        base_url = str(entry.get("base_url") or "").strip()
        if not base_url:
            env_var = str(entry.get("base_url_env") or "").strip()
            base_url = os.environ.get(env_var, "") if env_var else ""
            # `GRANT_OLLAMA_URL` vive en Settings, no siempre en el entorno.
            if not base_url and env_var == "GRANT_OLLAMA_URL":
                base_url = settings.ollama_url
        if not base_url:
            return None
        base_url = base_url.rstrip("/") + str(entry.get("base_url_suffix") or "")
        api_key_env = str(entry.get("api_key_env") or "").strip()
        return OpenAICompatProvider(
            name=str(entry.get("name") or "local"),
            base_url=base_url,
            api_key=os.environ.get(api_key_env, "") if api_key_env else "",
            model=model,
            timeout=timeout,
            extra_body=extra_body,
            reasoning_reserve=reasoning_reserve,
            json_mode=bool(entry.get("json_mode", False)),
        )

    log.warning("gate.cascade.unknown_provider", provider=kind)
    return None


def build_gate_cascade(
    settings: Settings,
    *,
    config: dict[str, Any] | None = None,
) -> CascadeEnricher | None:
    """Construye la cascada del gate. Devuelve None si no hay ninguna pata."""
    cfg = config if config is not None else load_gate_config()
    entries = cfg.get("cascade") or []

    providers: list[Provider] = []
    batch_sizes: dict[str, int] = {}
    last_resort: list[str] = []
    skipped: list[str] = []

    for entry in entries:
        if not entry.get("enabled", True):
            continue
        provider = _build_leg(entry, settings)
        if provider is None:
            skipped.append(f"{entry.get('provider')}:{entry.get('model')}")
            continue
        providers.append(provider)
        batch_sizes[CascadeEnricher.label(provider)] = int(
            entry.get("batch_size", DEFAULT_BATCH_SIZE)
        )
        if entry.get("last_resort", False):
            last_resort.append(CascadeEnricher.label(provider))

    if skipped:
        log.warning("gate.cascade.legs_skipped", legs=skipped)

    if not providers:
        log.error("gate.cascade.empty", reason="ninguna pata configurable")
        return None

    log.info(
        "gate.cascade.built",
        legs=[CascadeEnricher.label(p) for p in providers],
        batch_sizes=batch_sizes,
    )
    return CascadeEnricher(
        providers, batch_sizes=batch_sizes, last_resort=last_resort
    )
