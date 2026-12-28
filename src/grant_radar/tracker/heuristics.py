"""Heurísticas de matching para el tracker recurrente.

Una `Opportunity` matchea una `TrackerEntry` cuando:
1. Su **organismo o su título** (case/accent insensitive) contienen alguna de
   las keywords del tracker (`organism_keywords`).
2. Su título o su cuerpo contienen TODAS las `title_keywords_all_of` (si hay).
3. Y al menos UNA de las `title_keywords_any_of`.

La asimetría del punto 1 es deliberada. Evaluar el organismo contra el
`raw_text` completo producía falsos positivos groseros en el sembrado: una
página divulgativa quedó etiquetada como IMSERSO y una consultora como IRPF, solo
porque el cuerpo mencionaba de pasada al organismo. Quién convoca aparece en el
organismo o en el título; en el cuerpo aparece cualquiera.

Los matches se puntúan 0..1 para que el orchestrator pueda ordenar por
confianza si una opp matchea varios trackers (raro pero posible).
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from grant_radar.crawler.base import Opportunity


@dataclass
class TrackerEntry:
    tracker_key: str
    name: str
    organism: str
    organism_keywords: list[str]
    title_keywords_any_of: list[str]
    title_keywords_all_of: list[str]
    apertura_meses_historico: list[int]
    url_template: str | None
    notes: str
    enabled: bool


@dataclass
class TrackerMatch:
    entry: TrackerEntry
    score: float                # 0..1
    matched_organism_keywords: list[str]
    matched_title_keywords: list[str]


def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _matches_keyword(text_norm: str, keyword: str) -> bool:
    return _normalize(keyword) in text_norm


def match_opportunity(opp: Opportunity, entry: TrackerEntry) -> TrackerMatch | None:
    """Evalúa si una opp matchea un tracker entry. Devuelve None si no matchea
    los requisitos hard (organismo + all_of + al menos un any_of).

    El matching es puro: NO mira `entry.enabled`. El significado de enabled lo
    decide el classifier (enabled → recurrente; disabled → watcher de línea
    dormida → "convocatoria antigua reactivada")."""
    title_norm = _normalize(opp.title)
    organism_norm = _normalize(opp.organism or "")
    raw_norm = _normalize(opp.raw_text or "")
    haystack = f"{organism_norm}\n{title_norm}\n{raw_norm}"
    # Quién convoca solo cuenta si aparece en el organismo o en el título: una
    # mención de pasada en el cuerpo no identifica al convocante.
    organism_haystack = f"{organism_norm}\n{title_norm}"

    # 1. Organismo (algunas convocatorias no rellenan `organism` pero lo llevan
    #    en el título, así que se admiten ambos campos — el cuerpo no).
    org_hits = [
        kw for kw in entry.organism_keywords
        if _matches_keyword(organism_haystack, kw)
    ]
    if not org_hits:
        return None

    # 2. all_of (estricto sobre título o cuerpo).
    if entry.title_keywords_all_of:
        all_hits = [kw for kw in entry.title_keywords_all_of if _matches_keyword(haystack, kw)]
        if len(all_hits) < len(entry.title_keywords_all_of):
            return None
    else:
        all_hits = []

    # 3. any_of (al menos uno).
    any_hits: list[str] = []
    if entry.title_keywords_any_of:
        any_hits = [kw for kw in entry.title_keywords_any_of if _matches_keyword(haystack, kw)]
        if not any_hits:
            return None

    # Score: organism (40%) + all_of (30%) + any_of (30%).
    organism_factor = min(1.0, len(org_hits) / max(1, len(entry.organism_keywords)))
    if entry.title_keywords_all_of:
        all_factor = len(all_hits) / len(entry.title_keywords_all_of)
    else:
        all_factor = 1.0
    if entry.title_keywords_any_of:
        any_factor = min(1.0, len(any_hits) / max(1, len(entry.title_keywords_any_of) / 2))
    else:
        any_factor = 1.0

    score = 0.4 * organism_factor + 0.3 * all_factor + 0.3 * any_factor

    return TrackerMatch(
        entry=entry,
        score=score,
        matched_organism_keywords=org_hits,
        matched_title_keywords=all_hits + any_hits,
    )


def url_for_year(template: str | None, year: int) -> str | None:
    if not template:
        return None
    return template.format(year=year, YEAR=year)
