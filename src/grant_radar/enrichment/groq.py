"""Provider Groq — gpt-oss-120b, capa gratuita (10 RPM, 100 RPD, 8K TPM)."""

from __future__ import annotations

from grant_radar.enrichment.openai_compat import OpenAICompatProvider


def build_groq_provider(
    api_key: str,
    *,
    model: str = "openai/gpt-oss-120b",
) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        api_key=api_key,
        model=model,
    )
