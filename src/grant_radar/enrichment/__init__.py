"""Enrichment de Opportunities con LLM (cascada de proveedores free-tier).

Solo se usa para datos PÚBLICOS de convocatorias (título / URL / snippet de
Tavily). NUNCA para contenido de memorias de la ONG — eso vive en `drafter/`
y es self-hosted obligatorio.

Cascada por defecto: Gemini → Groq → OpenRouter → Ollama. Cada provider
levanta `RateLimitError` en 429 y la cascada salta al siguiente.
"""
