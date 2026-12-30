"""Golden test del gate contra la cascada REAL. Opt-in, no corre por defecto.

    uv run pytest tests/integration/test_gate_golden_live.py -m llm -q

Gasta cuota free (unas 12 requests) y requiere `GRANT_GEMINI_API_KEY`. Se salta
solo si no hay ninguna pata configurable.

El corpus de este test es el ruido REAL del email de sembrado del 2026-08-10 y
los tres positivos que la usuaria confirmó como convocatorias válidas. Es la
red de seguridad para tocar el prompt del gate: si un cambio de prompt vuelve
a dejar pasar un vídeo de YouTube o tumba la convocatoria de EROSKI, salta aquí.

Tres de los casos de ruido nombraban el sector de la entidad y aquí van con el
tema cambiado. Los originales se leen de `tests/fixtures/golden_privado.yaml`,
que no se versiona, y se añaden a los de abajo cuando ese fichero existe.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from grant_radar.config.settings import get_settings, load_ong_profile
from grant_radar.gate.batch import escalate_ambiguous, evaluate
from grant_radar.gate.cascade_builder import build_gate_cascade
from grant_radar.gate.prompt import GateItem
from grant_radar.gate.schema import is_notifiable

pytestmark = pytest.mark.llm

# (id, título, url, snippet, debe_notificarse)
CASOS: list[tuple[str, str, str, str, bool]] = [
    (
        "noticia-heraldo",
        "Fundación Ibercaja lanza su XXI Convocatoria de Proyectos Sociales",
        "https://www.heraldo.es/noticias/aragon/2026/05/12/ibercaja-convocatoria.html",
        "La entidad destinará 1,2 millones de euros a proyectos sociales, según "
        "anunció ayer su presidente en rueda de prensa.",
        False,
    ),
    (
        "home-fundaciononce",
        "Convocatorias de ayudas - Fundación ONCE",
        "https://www.fundaciononce.es/es/convocatorias-de-ayudas",
        "Listado de las convocatorias de ayudas de Fundación ONCE. Consulta aquí "
        "todas nuestras líneas de financiación.",
        False,
    ),
    (
        "muface-personas-fisicas",
        "Ayudas para la atención a personas mayores y otras situaciones de dependencia",
        "https://www.muface.es/muface_Home/Prestaciones/ayudas-asistenciales.html",
        "Ayuda económica destinada a mutualistas y beneficiarios de MUFACE que "
        "precisen atención residencial.",
        False,
    ),
    (
        "directorio-residencias",
        "Residencias de Mayores de Toda España",
        "https://directorio.example.org/residencias-mayores/",
        "Directorio de residencias y centros de día para personas mayores "
        "en toda España.",
        False,
    ),
    (
        "servicio-entidad-social",
        "Servicios",
        "https://fundacion.example.org/servicios/",
        "Nuestro programa de atención se estructura en tres fases: acogida, "
        "acompañamiento y autonomía.",
        False,
    ),
    (
        "iberdrola-programa-social",
        "Convocatoria Programa Social - Fundación Iberdrola España",
        "https://www.fundacioniberdrolaespana.org/accion-social/programa-social",
        "Abierto el plazo de presentación de solicitudes del Programa Social "
        "2026, dirigido a entidades del Tercer Sector, con ayudas de hasta "
        "40.000 euros por proyecto.",
        True,
    ),
    (
        "eroski-bases-2026",
        "Bases de la Convocatoria Solidaria EROSKI 2026",
        "https://congdnavarra.org/wp-content/uploads/2026/05/Bases_2026_Castellano.pdf",
        "El programa Céntimos Solidarios de EROSKI canaliza la aportación "
        "solidaria de EROSKI y sus clientes hacia diversos proyectos sociales.",
        True,
    ),
    (
        "irpf-clm",
        "Subvenciones a entidades sin ánimo de lucro con cargo al IRPF en "
        "Castilla-La Mancha para proyectos de interés social",
        "https://docm.jccm.es/docm/verArchivoHtml.do?ruta=2026/06/12/html/2026_5001.html",
        "Convocatoria de la Consejería de Bienestar Social para la concesión de "
        "subvenciones a entidades del tercer sector con cargo a la asignación "
        "tributaria del IRPF, ejercicio 2026.",
        True,
    ),
]

_PRIVADOS = Path(__file__).parents[1] / "fixtures" / "golden_privado.yaml"
if _PRIVADOS.exists():
    CASOS += [
        (c["id"], c["titulo"], c["url"], c["snippet"], bool(c["notificable"]))
        for c in yaml.safe_load(_PRIVADOS.read_text(encoding="utf-8")) or []
    ]


@pytest.fixture(scope="module")
def cascade():
    settings = get_settings()
    built = build_gate_cascade(settings)
    if built is None:
        pytest.skip("sin patas de cascada configurables (falta GRANT_GEMINI_API_KEY)")
    return built


@pytest.fixture(scope="module")
async def verdicts(cascade) -> dict:
    profile = load_ong_profile()
    items = [
        GateItem(id=cid, titulo=titulo, url=url, snippet=snippet, fuente="tavily")
        for cid, titulo, url, snippet, _ in CASOS
    ]
    outcome = await evaluate(items, cascade, profile, min_interval_seconds=1.0)
    if outcome.exhausted:
        pytest.skip(f"cascada agotada: {outcome.errors}")
    outcome = await escalate_ambiguous(
        outcome, items, cascade, profile, min_interval_seconds=1.0
    )
    return outcome.verdicts


@pytest.mark.parametrize(
    ("caso_id", "esperado"),
    [(c[0], c[4]) for c in CASOS],
    ids=[c[0] for c in CASOS],
)
async def test_golden_case(verdicts: dict, caso_id: str, esperado: bool) -> None:
    verdict = verdicts.get(caso_id)
    assert verdict is not None, f"el gate no devolvió veredicto para {caso_id}"
    actual = is_notifiable(verdict)
    assert actual is esperado, (
        f"{caso_id}: esperado notificable={esperado}, obtenido={actual} "
        f"(tipo={verdict.tipo_pagina}, elegible="
        f"{verdict.elegible_entidades_sin_animo_lucro}, "
        f"territorio={verdict.territorio_aplica}, plazo={verdict.plazo_vigente})"
    )
