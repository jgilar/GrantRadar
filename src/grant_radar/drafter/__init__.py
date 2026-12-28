"""Drafter (M8): generación de borradores de memoria con LLM self-hosted.

NUNCA importar SDKs cloud (anthropic, openai, google.generativeai). Toda la
inferencia LLM va a través de `grant_radar.llm.ollama_client.OllamaClient`,
que solo habla con el contenedor Ollama de la red docker interna.
"""
