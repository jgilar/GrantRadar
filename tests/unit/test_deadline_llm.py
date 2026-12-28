"""Guardas anti-alucinación del respaldo LLM.

La garantía que se prueba aquí es una sola: **`rules` es el único código que
construye un `date`**, y el modelo solo señala dónde mirar. Mientras eso se
cumpla, una fecha inventada no tiene camino hasta el correo.

Cada test trae la respuesta maliciosa concreta que debe morir. Si alguna guarda
se relaja alguna vez, el que se ponga rojo dice exactamente qué se ha abierto.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

from grant_radar.deadline import llm
from grant_radar.enrichment.base import CascadeExhaustedError

TODAY = date(2026, 8, 11)
BASE = date(2026, 8, 10)

EXCERPT = """Artículo 7. Entidades beneficiarias.
Las entidades beneficiarias deberán acreditar su inscripción en el registro \
autonómico correspondiente.

Artículo 8. Plazo de presentación.
El plazo de presentación de solicitudes será de quince días hábiles a contar \
desde el día siguiente al de la publicación del extracto de esta resolución en \
el Diario Oficial de Castilla-La Mancha.

Artículo 9. Justificación.
El periodo de ejecución comprende los gastos realizados hasta el 31 de \
diciembre de 2026.
"""

CITA_RELATIVA = (
    "El plazo de presentación de solicitudes será de quince días hábiles a "
    "contar desde el día siguiente al de la publicación"
)
CITA_SIN_PALABRA_DE_PLAZO = (
    "Las entidades beneficiarias deberán acreditar su inscripción en el "
    "registro autonómico correspondiente."
)
CITA_DE_EJECUCION = (
    "El periodo de ejecución comprende los gastos realizados hasta el 31 de "
    "diciembre de 2026."
)

EXCERPT_EXPLICITO = (
    "Artículo 8. Plazo. Las solicitudes podrán presentarse hasta el 30 de "
    "septiembre de 2026, inclusive, en la sede electrónica de la Consejería."
)
CITA_EXPLICITA = (
    "Las solicitudes podrán presentarse hasta el 30 de septiembre de 2026, "
    "inclusive"
)


def _raw(**kwargs: Any) -> str:
    payload: dict[str, Any] = {
        "modo": "explicita",
        "evidencia": "",
        "fecha_limite": None,
        "plazo_relativo": None,
    }
    payload.update(kwargs)
    return json.dumps(payload, ensure_ascii=False)


class TestG1Anclaje:
    """La cita tiene que existir tal cual en el fragmento que se envió."""

    def test_evidencia_inventada(self) -> None:
        raw = _raw(
            evidencia="El plazo de presentación finaliza el 15 de octubre de 2026.",
            fecha_limite="2026-10-15",
        )
        resolved = llm.parse_response(raw, excerpt=EXCERPT, base=BASE, today=TODAY)
        assert not resolved.is_known

    def test_evidencia_demasiado_corta(self) -> None:
        raw = _raw(evidencia="El plazo", fecha_limite="2026-09-30")
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known

    def test_evidencia_sin_palabra_de_plazo(self) -> None:
        """Está en el texto y es larga, pero no habla de plazos."""
        raw = _raw(evidencia=CITA_SIN_PALABRA_DE_PLAZO, fecha_limite="2026-09-30")
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known

    def test_tolera_tildes_y_espacios_reescritos(self) -> None:
        """Los modelos normalizan al copiar; en crudo se rechazaría todo."""
        maltratada = CITA_EXPLICITA.replace("ó", "o").replace(" ", "  ")
        raw = _raw(evidencia=maltratada, fecha_limite="2026-09-30")
        assert llm.parse_response(
            raw, excerpt=EXCERPT_EXPLICITO, base=None, today=TODAY
        ).fecha == date(2026, 9, 30)


class TestG2Rederivacion:
    """La fecha sale de `rules` sobre la cita, nunca del modelo."""

    def test_la_fecha_del_modelo_se_ignora(self) -> None:
        """Cita honesta, fecha inventada: gana lo que dice el texto citado."""
        raw = _raw(evidencia=CITA_EXPLICITA, fecha_limite="2027-01-15")
        resolved = llm.parse_response(
            raw, excerpt=EXCERPT_EXPLICITO, base=None, today=TODAY
        )
        assert resolved.fecha == date(2026, 9, 30)

    def test_cita_donde_rules_no_ve_plazo(self) -> None:
        excerpt = (
            "Artículo 8. El plazo de presentación se anunciará oportunamente en "
            "la sede electrónica de la Consejería."
        )
        cita = "El plazo de presentación se anunciará oportunamente en la sede"
        raw = _raw(evidencia=cita, fecha_limite="2026-09-30")
        assert not llm.parse_response(
            raw, excerpt=excerpt, base=BASE, today=TODAY
        ).is_known

    def test_hereda_las_guardas_negativas_del_catalogo(self) -> None:
        """Cita anclada y con fecha, pero es el periodo de ejecución."""
        raw = _raw(evidencia=CITA_DE_EJECUCION, fecha_limite="2026-12-31")
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known


class TestG3RelativoVerificado:
    def test_cantidad_que_no_coincide_con_la_cita(self) -> None:
        raw = _raw(
            modo="relativa",
            evidencia=CITA_RELATIVA,
            fecha_limite="2026-09-21",
            plazo_relativo={"cantidad": 30, "unidad": "dias_habiles"},
        )
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known

    def test_unidad_que_no_coincide_con_la_cita(self) -> None:
        raw = _raw(
            modo="relativa",
            evidencia=CITA_RELATIVA,
            fecha_limite="2026-08-25",
            plazo_relativo={"cantidad": 15, "unidad": "dias_naturales"},
        )
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known

    def test_declaracion_correcta_la_calcula_rules(self) -> None:
        raw = _raw(
            modo="relativa",
            evidencia=CITA_RELATIVA,
            # El modelo cuenta mal los días hábiles; da igual, no se usa.
            fecha_limite="2026-08-25",
            plazo_relativo={"cantidad": 15, "unidad": "dias_habiles"},
        )
        resolved = llm.parse_response(raw, excerpt=EXCERPT, base=BASE, today=TODAY)
        assert resolved.fecha == date(2026, 8, 31)


class TestG4Plausibilidad:
    def test_fecha_demasiado_lejana(self) -> None:
        excerpt = (
            "Artículo 8. Plazo. Las solicitudes podrán presentarse hasta el 30 "
            "de septiembre de 2031, inclusive."
        )
        cita = "Las solicitudes podrán presentarse hasta el 30 de septiembre de 2031"
        raw = _raw(evidencia=cita, fecha_limite="2031-09-30")
        assert not llm.parse_response(
            raw, excerpt=excerpt, base=None, today=TODAY
        ).is_known


class TestG5CoherenciaConLaBase:
    def test_plazo_anterior_a_la_apertura(self) -> None:
        """Un plazo que cierra antes de abrirse es un error de parseo."""
        raw = _raw(evidencia=CITA_EXPLICITA, fecha_limite="2026-09-30")
        assert not llm.parse_response(
            raw, excerpt=EXCERPT_EXPLICITO, base=date(2026, 10, 15), today=TODAY
        ).is_known


class TestG6TechoDeConfianza:
    def test_respuesta_perfecta_sigue_siendo_de_rango_bajo(self) -> None:
        raw = _raw(evidencia=CITA_EXPLICITA, fecha_limite="2026-09-30")
        resolved = llm.parse_response(
            raw, excerpt=EXCERPT_EXPLICITO, base=None, today=TODAY
        )
        assert resolved.is_known
        assert resolved.origen == "llm"
        assert resolved.confianza <= 0.7
        assert resolved.rank == 1
        # No llega al gate: por debajo de MIN_CONFIDENCE_FOR_GATE.
        assert resolved.confianza < 0.8


class TestRespuestasDegeneradas:
    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "no tengo ni idea",
            "{",
            _raw(modo="ninguna", evidencia=""),
            _raw(modo="explicita", evidencia=""),
            json.dumps({"otra_cosa": 1}),
        ],
    )
    def test_no_producen_fecha(self, raw: str) -> None:
        assert not llm.parse_response(
            raw, excerpt=EXCERPT, base=BASE, today=TODAY
        ).is_known

    def test_json_entre_vallas_markdown(self) -> None:
        raw = "```json\n" + _raw(evidencia=CITA_EXPLICITA) + "\n```"
        assert llm.parse_response(
            raw, excerpt=EXCERPT_EXPLICITO, base=None, today=TODAY
        ).fecha == date(2026, 9, 30)


ADVERSARIAS = [
    _raw(evidencia="inventada del todo", fecha_limite="2026-12-01"),
    _raw(evidencia=CITA_EXPLICITA, fecha_limite="2027-06-30"),
    _raw(evidencia=CITA_DE_EJECUCION, fecha_limite="2026-12-31"),
    _raw(
        modo="relativa",
        evidencia=CITA_RELATIVA,
        fecha_limite="2026-08-20",
        plazo_relativo={"cantidad": 99, "unidad": "meses"},
    ),
    _raw(modo="ninguna", evidencia="", fecha_limite="2026-09-01"),
]


class TestInvarianteGlobal:
    """Ningún camino de `parse_response` produce una fecha que no venga de la
    cita. Es la garantía entera del módulo, en un solo test."""

    @pytest.mark.parametrize("raw", ADVERSARIAS)
    def test_la_fecha_del_modelo_nunca_pasa(self, raw: str) -> None:
        for excerpt in (EXCERPT, EXCERPT_EXPLICITO):
            resolved = llm.parse_response(
                raw, excerpt=excerpt, base=None, today=TODAY
            )
            if not resolved.is_known:
                continue
            declarada = json.loads(raw).get("fecha_limite")
            # Si sale fecha, es la re-derivada del texto — no la del modelo.
            assert resolved.fecha != date.fromisoformat(declarada)


class TestBuildExcerpt:
    def test_texto_corto_va_entero(self) -> None:
        assert llm.build_excerpt("El plazo acaba pronto.") == "El plazo acaba pronto."

    def test_centra_en_las_menciones_de_plazo(self) -> None:
        relleno = "Considerando lo dispuesto en la normativa vigente. " * 200
        texto = relleno + "El plazo de presentación finaliza el 30/09/2026." + relleno
        excerpt = llm.build_excerpt(texto)
        assert "El plazo de presentación finaliza el 30/09/2026." in excerpt
        assert len(excerpt) <= llm.MAX_EXCERPT_CHARS

    def test_sin_anclas_cae_a_la_cabecera(self) -> None:
        texto = "Nada relevante por aquí. " * 300
        excerpt = llm.build_excerpt(texto)
        assert excerpt.startswith("Nada relevante")
        assert len(excerpt) <= llm.MAX_EXCERPT_CHARS


class _FakeProvider:
    name = "fake"
    model = "fake-model"


class _FakeCascade:
    def __init__(self, raw: str | Exception) -> None:
        self._raw = raw
        self.calls = 0

    async def complete(self, **_: Any) -> tuple[str, _FakeProvider]:
        self.calls += 1
        if isinstance(self._raw, Exception):
            raise self._raw
        return self._raw, _FakeProvider()


class TestAskDeadline:
    async def test_camino_feliz(self) -> None:
        cascade = _FakeCascade(_raw(evidencia=CITA_EXPLICITA))
        resolved = await llm.ask_deadline(
            cascade,  # type: ignore[arg-type]
            titulo="Ayudas a entidades sociales",
            texto=EXCERPT_EXPLICITO,
            fecha_base=None,
            today=TODAY,
        )
        assert resolved.fecha == date(2026, 9, 30)
        assert cascade.calls == 1

    async def test_cascada_agotada_no_levanta(self) -> None:
        """El plazo es un dato de conveniencia: sin modelo, la convocatoria se
        sigue notificando sin fecha en vez de tumbar el run."""
        cascade = _FakeCascade(CascadeExhaustedError("todas las patas caídas"))
        resolved = await llm.ask_deadline(
            cascade,  # type: ignore[arg-type]
            titulo="X",
            texto=EXCERPT_EXPLICITO,
            fecha_base=None,
            today=TODAY,
        )
        assert not resolved.is_known

    async def test_texto_vacio_no_gasta_llamada(self) -> None:
        cascade = _FakeCascade(_raw(evidencia=CITA_EXPLICITA))
        resolved = await llm.ask_deadline(
            cascade,  # type: ignore[arg-type]
            titulo="X",
            texto="",
            fecha_base=None,
            today=TODAY,
        )
        assert not resolved.is_known
        assert cascade.calls == 0
