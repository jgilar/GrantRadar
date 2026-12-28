"""Provider OpenRouter — agregador con varios modelos free.

Modelos free recomendados:
- google/gemini-2.0-flash-exp:free
- meta-llama/llama-3.3-70b-instruct:free
- mistralai/mistral-7b-instruct:free
"""

from __future__ import annotations

from grant_radar.enrichment.openai_compat import OpenAICompatProvider


def build_openrouter_provider(
    api_key: str,
    *,
    model: str = "meta-llama/llama-3.3-70b-instruct:free",
) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        model=model,
        # Algunos modelos free de OpenRouter no soportan response_format JSON,
        # así que confiamos en que el system prompt + parser tolerante haga
        # el trabajo. Si el modelo elegido sí lo soporta, ganamos robustez.
        json_mode=False,
        extra_headers={
            "HTTP-Referer": "https://github.com/jgilar/GrantRadar",
            "X-Title": "GrantRadar",
        },
    )
