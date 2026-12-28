"""Cliente LLM minimalista. Solo Ollama (self-hosted) — privacidad-first.

NUNCA importar SDKs cloud (anthropic, openai, google.generativeai) en este
paquete ni en `drafter/`. Cualquier salida de datos a un LLM externo expone
información de la ONG (memorias, beneficiarios, finanzas) y rompe la garantía
de privacidad de M8.
"""
