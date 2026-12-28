"""Extracción heurística de metadata desde el filename + contenido.

La metadata "buena" debería editarla la usuaria desde la dashboard, pero
arrancamos con heurísticas razonables para que el corpus sea utilizable
desde el primer ingest sin trabajo manual.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass
class ExtractedMetadata:
    year: int | None = None
    organism: str | None = None
    amount_eur: int | None = None


# `\b` no funciona si los digitos están entre `_` (es word char). Usamos
# look-around contra dígitos: año literal sin más dígitos pegados.
_YEAR_RE = re.compile(r"(?<!\d)(19[89]\d|20\d{2})(?!\d)")
_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:[.\s]\d{3})*(?:,\d+)?|\d+(?:,\d+)?)\s*(?:€|EUR|euros?)",
    re.IGNORECASE,
)


def _normalize_amount(raw: str) -> int | None:
    """Convierte '12.345,67' o '12 345' o '12345' a int (céntimos descartados)."""
    cleaned = raw.replace(" ", "").replace(".", "")
    if "," in cleaned:
        cleaned = cleaned.split(",", 1)[0]
    if cleaned.isdigit():
        return int(cleaned)
    return None


_KNOWN_ORGANISMS = [
    # Algunos organismos típicos. La usuaria amplía la lista en config si quiere.
    "ministerio", "junta de andalucia", "diputacion", "ayuntamiento",
    "fundacion la caixa", "fundacion bbva", "fundacion bancaria",
    "comunidad de madrid", "generalitat", "xunta de galicia",
    "irpf", "consejeria", "instituto",
]


def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def extract_year(text: str, filename: str | None = None) -> int | None:
    """Año más probable: primero del filename, luego del texto."""
    if filename:
        m = _YEAR_RE.search(filename)
        if m:
            return int(m.group(1))
    if text:
        # Busca el año más reciente mencionado en las primeras 2000 chars.
        head = text[:2000]
        candidates = [int(m.group(1)) for m in _YEAR_RE.finditer(head)]
        if candidates:
            return max(candidates)
    return None


def extract_organism(text: str) -> str | None:
    """Detecta organismo en las primeras líneas por keyword."""
    head = _normalize(text[:1500])
    for org in _KNOWN_ORGANISMS:
        if org in head:
            # Devuelve la versión original con capitalización adecuada.
            return org.title()
    return None


def extract_amount(text: str) -> int | None:
    """Mayor importe en € mencionado en el texto (heurística simple)."""
    matches = []
    for m in _AMOUNT_RE.finditer(text):
        amount = _normalize_amount(m.group(1))
        if amount and 100 <= amount <= 100_000_000:
            matches.append(amount)
    return max(matches) if matches else None


def extract_metadata(text: str, filename: str | None = None) -> ExtractedMetadata:
    return ExtractedMetadata(
        year=extract_year(text, filename),
        organism=extract_organism(text),
        amount_eur=extract_amount(text),
    )
