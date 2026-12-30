"""Test de invariante RGPD: las queries de búsqueda web NO se construyen desde el corpus.

Hardcoded por ahora. En M2 se ampliará para verificar que no llegan strings de Qdrant
al crawler. En M1 nos limitamos a confirmar que las queries en sources.yaml son
plantillas estáticas y no contienen información de la ONG (CIF, nombres, beneficiarios).
"""

import inspect
import re
from datetime import date

from grant_radar.config.settings import load_ong_profile, load_sources
from grant_radar.deadline import publication
from grant_radar.gate.prompt import build_item_system_prompt, build_system_prompt

# Patrones que NUNCA deberían aparecer en queries de búsqueda externa.
FORBIDDEN_PATTERNS = [
    r"\b\d{8}[A-Z]\b",          # DNI
    r"\b[A-Z]\d{8}\b",           # CIF
    r"\b\d{4}\s?\d{4}\s?\d{2}\s?\d{10}\b",  # IBAN simplificado
]


def test_tavily_queries_have_no_pii() -> None:
    sources = load_sources()
    queries = sources.get("tavily", {}).get("queries", [])
    for query in queries:
        for pattern in FORBIDDEN_PATTERNS:
            assert not re.search(pattern, query), (
                f"Query '{query}' contiene patrón prohibido {pattern}"
            )


def test_ong_profile_data_does_not_leak_to_queries() -> None:
    """Verifica que las queries NO mencionen datos del perfil ONG (nombre, CIF)."""
    profile = load_ong_profile()
    sources = load_sources()
    queries = sources.get("tavily", {}).get("queries", [])

    ong_name = profile.get("ong", {}).get("name") or ""
    ong_cif = profile.get("ong", {}).get("cif") or ""

    if ong_name and len(ong_name) > 3:
        for query in queries:
            assert ong_name.lower() not in query.lower(), (
                f"Query '{query}' contiene el nombre de la ONG ('{ong_name}')"
            )
    if ong_cif:
        for query in queries:
            assert ong_cif not in query, (
                f"Query '{query}' contiene el CIF de la ONG"
            )


# --- Búsqueda de la fecha de publicación en el diario oficial -------------
#
# Es la otra consulta del sistema que sale a internet. Los nombres de los
# organismos convocantes son públicos —los publica la propia BDNS— y sí valen;
# lo que no puede salir de aquí es nada de la ONG ni de su corpus.

# Datos públicos del registro, que son los únicos que se le pasan.
PUBLICATION_PROMPT_INPUTS = frozenset({
    "titulo", "organismo", "codigo_bdns", "ficha_url", "diario", "alta_bdns", "today",
})


def test_la_consulta_de_publicacion_no_admite_datos_de_la_ong() -> None:
    """La garantía es estructural, no de revisión.

    No hay ningún parámetro por el que pueda entrar material del corpus: si
    alguien añade uno (`memoria`, `beneficiarios`, `contexto`…), este test cae
    antes de que la consulta llegue a salir a internet.
    """
    firma = inspect.signature(publication.build_user_prompt)
    assert set(firma.parameters) == PUBLICATION_PROMPT_INPUTS


def test_la_consulta_de_publicacion_no_filtra_el_perfil_de_la_ong() -> None:
    profile = load_ong_profile()
    prompt = publication.build_user_prompt(
        titulo="Adquisición de bienes de inversión en recursos de atención a DCA",
        organismo="Fundación Asistencial de Castilla-La Mancha",
        codigo_bdns="900123",
        ficha_url="https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/900123",
        diario="DOCM",
        alta_bdns=date(2026, 7, 22),
        today=date(2026, 8, 13),
    )

    for pattern in FORBIDDEN_PATTERNS:
        assert not re.search(pattern, prompt), (
            f"La consulta de publicación contiene el patrón prohibido {pattern}"
        )

    ong_name = profile.get("ong", {}).get("name") or ""
    ong_cif = profile.get("ong", {}).get("cif") or ""
    if ong_name and len(ong_name) > 3:
        assert ong_name.lower() not in prompt.lower()
    if ong_cif:
        assert ong_cif not in prompt


# --- Lo que se manda a los proveedores de modelos -------------------------
#
# El gate les pasa un perfil de la entidad en cada petición. Tiene que servir
# para juzgar el encaje sin decir quién es.

PERFIL_CON_IDENTIDAD = {
    "ong": {
        "name": "Asociación Nombre Inventado",
        "cif": "G12345678",
        "legal_aliases": ["nombre inventado", "ANI-CLM"],
    },
    "themes": ["inclusión social"],
    "territory": {"comunidades_autonomas": ["Castilla-La Mancha"], "provincias": ["Toledo"]},
    "amounts": {"min_eur": 1000, "max_eur": 50000},
}


def _identidad(profile: dict) -> list[str]:
    ong = profile.get("ong", {}) or {}
    valores = [ong.get("name"), ong.get("cif"), *(ong.get("legal_aliases") or [])]
    return [str(v) for v in valores if v and len(str(v)) > 3]


def test_el_prompt_del_gate_no_nombra_a_la_entidad() -> None:
    for build in (build_system_prompt, build_item_system_prompt):
        prompt = build(PERFIL_CON_IDENTIDAD).lower()
        assert "inclusión social" in prompt, "el perfil tiene que seguir llegando"
        for valor in _identidad(PERFIL_CON_IDENTIDAD):
            assert valor.lower() not in prompt


def test_el_prompt_del_gate_no_nombra_a_la_entidad_real() -> None:
    """Lo mismo con el perfil que esté cargado. El mensaje no enseña el dato."""
    profile = load_ong_profile()
    for build in (build_system_prompt, build_item_system_prompt):
        prompt = build(profile).lower()
        for n, valor in enumerate(_identidad(profile)):
            assert not re.search(rf"\b{re.escape(valor.lower())}\b", prompt), (
                f"el prompt del gate contiene el dato de identidad nº {n} del perfil"
            )
