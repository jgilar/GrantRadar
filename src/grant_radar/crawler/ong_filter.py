"""Filtro por perfil de la ONG.

Decide si una opportunity encaja con el perfil cargado de `ong_profile.yaml`.
Heurístico — preciso al 70-80%, complementado por triaging humano en la dashboard.

Lógica:
1. Mención explícita de la ONG (legal_aliases): si la convocatoria nombra a la
   entidad (raro pero pasa: resoluciones de adjudicación, prórrogas), match
   automático. Va primero: pesa más que cualquier exclusión.
2. Match por temas: el texto debe contener al menos una keyword de `themes`.
   Es el único criterio que descarta por sí solo.
3. Exclusiones: solo vetan si NO hay match de temas. Con temas se anotan como
   warning y decide el gate, que lee el texto en contexto.
4. Match por entidad: informativo, no bloquea (muchas convocatorias no lo dicen).
5. Territorio: informativo, no bloquea — se anota en la razón.
6. Importes: fuera de rango anota warning, no descarta.

Criterio general, común a `crawler/bdns.py`: la falta de un dato no es una
exclusión. Solo se descarta con evidencia positiva en contra.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from grant_radar.crawler.base import Opportunity


@dataclass
class FilterDecision:
    matches: bool
    reason: str
    warnings: list[str]


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    no_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    return no_accents.lower()


def _contains_any(haystack_norm: str, needles: list[str]) -> list[str]:
    """Devuelve la lista de needles que aparecen en el texto normalizado."""
    found: list[str] = []
    for needle in needles:
        n = _norm(needle)
        if not n:
            continue
        # Match palabra entera con boundaries flexibles para frases multipalabra.
        if re.search(rf"\b{re.escape(n)}\b", haystack_norm):
            found.append(needle)
    return found


def filter_opportunity(opp: Opportunity, profile: dict[str, Any]) -> FilterDecision:
    """Aplica el filtro a una opportunity. Devuelve decisión + razón humana."""
    text = f"{opp.title}\n{opp.raw_text}"
    text_norm = _norm(text)
    warnings: list[str] = []

    # 1. Mención explícita de la ONG por nombre legal o comercial.
    #    Caso poco frecuente (resoluciones de adjudicación, prórrogas, convenios)
    #    pero cuando ocurre la convocatoria es altamente relevante. Va la
    #    primera: que un texto nombre a la entidad pesa más que cualquier
    #    palabra de la blocklist que aparezca de pasada.
    aliases = (profile.get("ong", {}) or {}).get("legal_aliases", []) or []
    alias_hits = _contains_any(text_norm, aliases)
    if alias_hits:
        return FilterDecision(
            matches=True,
            reason=f"Mención explícita de la entidad: {', '.join(alias_hits)}",
            warnings=warnings,
        )

    excludes = profile.get("exclude_keywords", []) or []
    excluded = _contains_any(text_norm, excludes)

    # 2. Temas
    themes = profile.get("themes", []) or []
    theme_hits = _contains_any(text_norm, themes)
    if not theme_hits:
        motivo = (
            f"Excluida por keyword: {', '.join(excluded)}"
            if excluded
            else "No matchea ningún tema del perfil ONG"
        )
        return FilterDecision(matches=False, reason=motivo, warnings=warnings)

    # 3. Exclusiones, ya con los temas en la mano.
    #    Antes esto era un veto que corría el primero, y bastaba una palabra
    #    suelta en cualquier parte del texto para tirar la convocatoria. Como el
    #    `raw_text` de BDNS trae la finalidad entera, una de inclusión social
    #    que mencione de pasada el sector primario se caía sin apelación y sin
    #    dejar rastro visible en el panel.
    #    Ahora, si hay temas del perfil, la exclusión no veta: se anota y decide
    #    el gate, que sí lee el texto en contexto. Sin temas sigue descartando.
    if excluded:
        warnings.append(
            f"Contiene keywords excluidas ({', '.join(excluded)}) pero también "
            f"temas del perfil ({', '.join(theme_hits)}): la juzga el gate"
        )

    # 3. Tipo entidad — si la convocatoria menciona tipos elegibles
    #    (algunas no lo dicen explícito; aceptamos si no hay mención negativa).
    entity_types = profile.get("eligible_entity_types", []) or []
    entity_hits = _contains_any(text_norm, entity_types)
    # No bloqueamos si no hay match — muchas convocatorias no especifican.

    # 4. Importe fuera de rango
    amounts = profile.get("amounts", {}) or {}
    if opp.amount_eur is not None:
        amin = amounts.get("min_eur")
        amax = amounts.get("max_eur")
        if amin and opp.amount_eur < amin:
            warnings.append(f"Importe {opp.amount_eur}€ por debajo del rango ({amin}-{amax})")
        if amax and opp.amount_eur > amax:
            warnings.append(f"Importe {opp.amount_eur}€ por encima del rango ({amin}-{amax})")

    # 5. Territorio explícitamente fuera de ámbito
    territory = profile.get("territory", {}) or {}
    scopes = territory.get("scopes", []) or []
    ccaa = territory.get("comunidades_autonomas", []) or []
    provincias = territory.get("provincias", []) or []
    municipios = territory.get("municipios", []) or []
    territory_keywords = scopes + ccaa + provincias + municipios
    territory_hits = _contains_any(text_norm, territory_keywords)

    reason_parts = [f"Temas: {', '.join(theme_hits)}"]
    if entity_hits:
        reason_parts.append(f"Entidad: {', '.join(entity_hits)}")
    if territory_hits:
        reason_parts.append(f"Territorio: {', '.join(territory_hits)}")

    return FilterDecision(
        matches=True,
        reason=" | ".join(reason_parts),
        warnings=warnings,
    )
