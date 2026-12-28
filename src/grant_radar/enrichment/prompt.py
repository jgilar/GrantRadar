"""Prompts compartidos por todos los providers.

Importante: solo se envía info PÚBLICA (título de Tavily + URL + snippet).
NUNCA se envía contenido del corpus de la ONG.
"""

from __future__ import annotations

import json
import re

SYSTEM_PROMPT = """\
Eres un extractor de metadatos de convocatorias de subvenciones publicadas
en webs públicas. A partir de un resultado de búsqueda (título, URL, snippet,
y opcionalmente las primeras líneas del documento), devuelves un JSON con
tres campos exactos:

  - "clean_title": el título completo y legible de la convocatoria.
    PRIORIDAD: si las "Primeras líneas del documento" contienen un título
    real (típicamente un encabezado o el primer párrafo descriptivo),
    úsalo en preferencia al "Título" original (que suele ser un nombre
    genérico como "disposicion", "DOCM", "descargarArchivo.do", etc.).
    Si vienen truncados con "..." o "…", complétalos con info del cuerpo
    si la hay. NO inventes detalles. Quita prefijos "[PDF]" o " | NombreSitio".
    Máximo 250 caracteres.
  - "organism": el organismo/fundación/ministerio/consejería que convoca.
    Si no se deduce con seguridad, devuelve null.
  - "deadline": la fecha límite de presentación en formato YYYY-MM-DD si
    aparece explícitamente. Si no, null.

Devuelve SOLO el JSON, sin explicaciones, sin markdown, sin texto adicional.
"""


def build_user_prompt(
    *, title: str, url: str, snippet: str, body_excerpt: str = ""
) -> str:
    parts = [
        f"Título: {title}",
        f"URL: {url}",
        f"Snippet: {snippet[:800]}",
    ]
    if body_excerpt:
        parts.append(f"Primeras líneas del documento:\n{body_excerpt[:1500]}")
    return "\n".join(parts)


def parse_response_json(raw: str) -> dict:
    """Parsea la respuesta. Tolera JSON envuelto en markdown ```json ...```."""
    if not raw:
        raise ValueError("respuesta vacía")
    # Si viene en bloque de código markdown, extrae el contenido
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    payload = fence.group(1) if fence else raw
    # Algunos modelos prefijan/suffix con texto. Buscamos el primer {...}.
    start = payload.find("{")
    end = payload.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"sin JSON parseable en: {raw[:120]!r}")
    return json.loads(payload[start : end + 1])
