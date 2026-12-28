"""Un plazo contado desde un ancla estimada es un SUELO, y un suelo no cierra.

El fallo que cubre este módulo: `BaseDate.estimada` distinguía el ancla firme de
la estimada y lo usaba para penalizar la confianza, pero la distinción no
viajaba más allá de `deadline.rules`. Al persistir se perdía, así que la consulta
de abiertas veía una fecha indistinguible de una firme y cerraba sobre un límite
inferior. El 17/08/2026 había 16 convocatorias de producción retiradas así, las
16 todavía en `pending` — las cerró el sistema, no la usuaria.

Importa por la DIRECCIÓN del error. El art. 20.8 de la Ley 38/2003 obliga a dar
de alta la convocatoria en BDNS antes de publicar su extracto, y los plazos
cuentan desde la publicación: contar desde el alta da siempre una fecha por
delante de la real. Nunca por detrás. Así que la fecha calculada dice «no cierra
antes de», nunca «cierra el».
"""

from __future__ import annotations

from datetime import date, timedelta

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import resolver, rules
from grant_radar.deadline.model import (
    MARGEN_SUELO_DIAS,
    ResolvedDeadline,
    suelo_vigente,
)

TODAY = date(2026, 8, 17)


def _opp(**registry: object) -> Opportunity:
    return Opportunity.now(
        fingerprint="fp",
        source="bdns",
        url="https://example.test/opp",
        title="Convocatoria de prueba",
        registry=dict(registry),
    )


class TestLaMarcaNace:
    """`rules` es el único sitio que sabe con qué ancla se contó."""

    def test_ancla_estimada_marca_la_fecha_como_suelo(self) -> None:
        resolved = rules.extract_deadline_from_text(
            "El plazo de presentación será de quince días hábiles desde la "
            "publicación del extracto en el Boletín Oficial de la Provincia.",
            today=TODAY,
            base_date=date(2026, 7, 21),
            base_is_estimated=True,
            base_label="el alta en el registro BDNS",
        )
        assert resolved.is_known
        assert resolved.base_estimada
        assert resolved.es_suelo

    def test_ancla_firme_no_lo_es(self) -> None:
        """Contar desde la publicación real da un cierre, no un suelo.

        Es la mitad que no se puede romper: el arreglo no puede convertir en
        «sin confirmar» todo lo derivado, solo lo que se contó a ciegas.
        """
        resolved = rules.extract_deadline_from_text(
            "El plazo de presentación será de quince días hábiles desde la "
            "publicación del extracto en el Boletín Oficial de la Provincia.",
            today=TODAY,
            base_date=date(2026, 7, 21),
            base_is_estimated=False,
            base_label="el anuncio en el diario oficial",
        )
        assert resolved.is_known
        assert not resolved.base_estimada
        assert not resolved.es_suelo

    def test_una_fecha_escrita_nunca_es_un_suelo(self) -> None:
        """Sin aritmética no hay ancla que estimar: la fecha la escribió alguien."""
        resolved = rules.extract_deadline_from_text(
            "Las solicitudes se presentarán hasta el 30 de septiembre de 2026.",
            today=TODAY,
            base_date=date(2026, 7, 21),
            base_is_estimated=True,
        )
        assert resolved.fecha == date(2026, 9, 30)
        assert not resolved.es_suelo


class TestLaMarcaViaja:
    """De `rules` a la decisión, sin perderse por el camino."""

    def test_registry_text_conserva_el_suelo(self) -> None:
        """`registro_texto` llega de dos formas y el origen no las distingue.

        Es el caso de las opps 63 y 64: el plazo lo escribe el convocante en
        `textFin`, así que el origen es el bueno, pero el ancla la ponemos
        nosotros. El rango alto del origen no puede tapar eso.
        """
        opp = _opp(text_fin="15 días hábiles desde el siguiente a la publicación en el BOP")
        base = resolver.BaseDate(
            date(2026, 7, 20), True, "el alta en el registro BDNS"
        )
        resolved = resolver.registry_text_deadline(opp, today=TODAY, base=base)
        assert resolved.origen == "registro_texto"
        assert resolved.es_suelo

    def test_resolve_offline_lo_arrastra_hasta_el_final(self) -> None:
        opp = _opp(
            fecha_recepcion="2026-07-21",
            text_fin="quince días hábiles desde la publicación en el BOP",
        )
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert resolved.is_known
        assert resolved.es_suelo

    def test_encontrar_la_publicacion_deja_de_ser_suelo(self) -> None:
        """La vía que ya existía para arreglar el ancla tiene que limpiar la marca.

        `_prefer_publication` sustituye el alta por la publicación localizada;
        desde ese momento la fecha es un cierre y no un suelo. Si la marca se
        quedara pegada, el arreglo bueno no serviría de nada.
        """
        opp = _opp(
            fecha_recepcion="2026-07-21",
            text_fin="quince días hábiles desde la publicación en el DOCM",
        )
        suelo = resolver.resolve_offline(opp, today=TODAY)
        assert suelo.es_suelo

        firme = resolver.resolve_offline(
            opp,
            today=TODAY,
            ignore_current=True,
            base_override=resolver.BaseDate(
                date(2026, 7, 28), False, "la publicación en el DOCM"
            ),
        )
        assert firme.is_known
        assert not firme.es_suelo
        # Y la fecha se mueve hacia adelante, que es la razón de todo esto.
        assert suelo.fecha is not None and firme.fecha is not None
        assert firme.fecha > suelo.fecha

    def test_apply_escribe_la_marca_en_la_opportunity(self) -> None:
        opp = _opp()
        resolved = ResolvedDeadline(
            fecha=date(2026, 8, 11),
            origen="derivado",
            confianza=0.45,
            evidencia="estimado, contado desde el alta en el registro BDNS",
            calculada=True,
            base_estimada=True,
        )
        assert resolver.apply(opp, resolved, today=TODAY)
        assert opp.deadline_base_estimada

    def test_apply_escribe_aunque_solo_cambie_la_marca(self) -> None:
        """Misma fecha, mismo origen, misma confianza y aun así hay que escribir.

        No es un caso de laboratorio: es la fila que el backfill de la migración
        0012 no pudo marcar. El backfill lee la evidencia, y una fila cuya
        evidencia se perdió —o que se escribió antes de que `rules` pusiera el
        marcador— entra a 0 con un plazo que sí es un suelo. La primera
        re-resolución lo detecta y trae exactamente la misma fecha, el mismo
        origen y la misma confianza: sin esto se descartaría como «nada que
        escribir» y la fila se quedaría dando por cerrada una convocatoria viva.

        Lo que se corrige no es la fecha, es lo que significa la fecha.
        """
        opp = _opp()
        opp.deadline = date(2026, 8, 11)
        opp.deadline_origin = "derivado"
        opp.deadline_confidence = 0.45
        opp.deadline_base_estimada = False

        suelo = ResolvedDeadline(
            fecha=date(2026, 8, 11),
            origen="derivado",
            confianza=0.45,
            evidencia="estimado, contado desde el alta en el registro BDNS",
            calculada=True,
            base_estimada=True,
        )
        assert resolver.apply(opp, suelo, today=TODAY)
        assert opp.deadline_base_estimada

    def test_una_fecha_firme_no_se_degrada_a_suelo(self) -> None:
        """El sentido contrario NO pasa: la firme gana por confianza.

        Es la mitad que protege a las que no tienen nada que ver con esto. Una
        fecha contada desde la publicación real vale 0,75; el mismo plazo
        contado desde el alta vale 0,45 por la penalización de `rules`, así que
        `better` la descarta sin llegar a mirar la marca.
        """
        opp = _opp()
        opp.deadline = date(2026, 8, 18)
        opp.deadline_origin = "registro_texto"
        opp.deadline_confidence = 0.75
        opp.deadline_base_estimada = False

        suelo = ResolvedDeadline(
            fecha=date(2026, 8, 11),
            origen="registro_texto",
            confianza=0.45,
            evidencia="estimado, contado desde el alta en el registro BDNS",
            calculada=True,
            base_estimada=True,
        )
        assert not resolver.apply(opp, suelo, today=TODAY)
        assert opp.deadline == date(2026, 8, 18)
        assert not opp.deadline_base_estimada

    def test_current_deadline_lo_recupera_de_la_opportunity(self) -> None:
        opp = _opp()
        opp.deadline = date(2026, 8, 11)
        opp.deadline_origin = "derivado"
        opp.deadline_base_estimada = True
        assert resolver.current_deadline(opp).es_suelo


class TestElMargen:
    """Un suelo no cierra, pero tampoco aguanta abierto para siempre."""

    def test_dentro_del_margen_sigue_abierta(self) -> None:
        suelo = date(2026, 8, 11)
        assert suelo_vigente(suelo, today=date(2026, 8, 17))

    def test_el_ultimo_dia_del_margen_todavia_cuenta(self) -> None:
        suelo = date(2026, 8, 11)
        assert suelo_vigente(suelo, today=suelo + timedelta(days=MARGEN_SUELO_DIAS))

    def test_pasado_el_margen_se_cierra(self) -> None:
        suelo = date(2026, 8, 11)
        assert not suelo_vigente(
            suelo, today=suelo + timedelta(days=MARGEN_SUELO_DIAS + 1)
        )

    def test_el_margen_cubre_el_peor_caso_medido(self) -> None:
        """28 días es el desplazamiento máximo medido, no un número redondo.

        La medición está en el comentario de `MARGEN_SUELO_DIAS`: 296 extractos
        del DOCM cruzados por código BDNS con el `fechaRecepcion` del registro,
        268 de ellos con el alta dentro de la ventana archivada. La brecha del
        ancla llegó a 23 días y el desplazamiento del cierre a 28. Si alguien
        baja este número, que sea con una medición nueva.
        """
        assert MARGEN_SUELO_DIAS == 28

    def test_sin_fecha_no_hay_suelo_que_valga(self) -> None:
        assert not suelo_vigente(None, today=TODAY)
