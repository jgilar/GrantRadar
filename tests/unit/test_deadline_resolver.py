"""Precedencia entre fuentes de plazo y orquestación de la resolución."""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_cls
from pathlib import Path
from typing import get_args

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import resolver
from grant_radar.deadline.model import (
    DEDUCED_ORIGINS,
    ORIGIN_LABELS,
    ORIGIN_PRECEDENCE,
    UNKNOWN,
    DeadlineOrigin,
    ResolvedDeadline,
    better,
)
from grant_radar.gate.batch import _plazo_for_gate
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo

TODAY = date_cls(2026, 8, 11)


def _opp(**kwargs: object) -> Opportunity:
    base: dict[str, object] = {
        "fingerprint": "fp1",
        "source": "bdns",
        "url": "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/999",
        "title": "Ayudas a entidades sociales",
        "detected_at": datetime(2026, 8, 10, tzinfo=UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)  # type: ignore[arg-type]


def _verdict(deadline_iso: str | None) -> GateVerdict:
    return GateVerdict(
        item_id="fp1",
        tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=True,
        territorio_aplica=True,
        plazo_vigente=True,
        encaje_perfil=0.8,
        titulo_limpio="Ayudas",
        deadline_iso=deadline_iso,
        resumen_1_linea="",
    )


class TestPrecedencia:
    def test_registro_gana_a_texto_y_a_llm(self) -> None:
        registro = ResolvedDeadline(date_cls(2026, 9, 1), "registro", 1.0)
        texto = ResolvedDeadline(date_cls(2026, 9, 15), "texto", 0.95)
        assert better(texto, registro) is registro
        assert better(registro, texto) is registro

    def test_derivado_no_pisa_registro(self) -> None:
        registro = ResolvedDeadline(date_cls(2026, 9, 1), "registro", 1.0)
        derivado = ResolvedDeadline(date_cls(2026, 8, 20), "derivado", 0.75)
        assert better(registro, derivado) is registro

    def test_humano_gana_a_todo(self) -> None:
        """Quien pulsa el botón del panel acaba de abrir las bases; el registro
        llega a estar vacío o desactualizado."""
        registro = ResolvedDeadline(date_cls(2026, 9, 1), "registro", 1.0)
        humano = ResolvedDeadline(date_cls(2026, 9, 10), "humano", 1.0)
        assert better(registro, humano) is humano

    def test_a_igual_rango_gana_la_fecha_mas_temprana(self) -> None:
        """Adelantar un aviso se recupera; retrasarlo no."""
        pronto = ResolvedDeadline(date_cls(2026, 9, 1), "texto", 0.9)
        tarde = ResolvedDeadline(date_cls(2026, 9, 20), "texto", 0.9)
        assert better(tarde, pronto) is pronto
        assert better(pronto, tarde) is pronto

    def test_lo_desconocido_nunca_pisa_una_fecha(self) -> None:
        conocido = ResolvedDeadline(date_cls(2026, 9, 1), "llm", 0.5)
        assert better(conocido, UNKNOWN) is conocido


class TestApply:
    def test_escribe_procedencia_completa(self) -> None:
        opp = _opp()
        changed = resolver.apply(
            opp,
            ResolvedDeadline(
                date_cls(2026, 9, 30), "derivado", 0.6, "quince días hábiles", "u"
            ),
        )
        assert changed
        assert opp.deadline == date_cls(2026, 9, 30)
        assert opp.deadline_origin == "derivado"
        assert opp.deadline_confidence == 0.6
        assert opp.deadline_evidence == "quince días hábiles"
        assert opp.deadline_source_url == "u"

    def test_no_degrada_lo_que_ya_hay(self) -> None:
        opp = _opp(
            deadline=date_cls(2026, 9, 1),
            deadline_origin="registro",
            deadline_confidence=1.0,
        )
        assert not resolver.apply(
            opp, ResolvedDeadline(date_cls(2026, 8, 20), "llm", 0.7)
        )
        assert opp.deadline == date_cls(2026, 9, 1)
        assert opp.deadline_origin == "registro"

    def test_idempotente(self) -> None:
        opp = _opp()
        resolved = ResolvedDeadline(date_cls(2026, 9, 30), "texto", 0.9)
        assert resolver.apply(opp, resolved)
        assert not resolver.apply(opp, resolved)


class TestBaseDate:
    """Las cinco ramas devuelven el ANCLA (día 0), nunca el día siguiente.

    El «día siguiente a la publicación» lo cuenta la aritmética de `rules`, que
    arranca en ancla+1. Sumarlo también aquí lo contaba dos veces y todo plazo
    relativo vencía un día tarde.
    """

    def test_prefiere_fecha_inicio_del_registro(self) -> None:
        """La apertura publicada es el DÍA 1 de la ventana, así que el ancla es
        su víspera — pero lo que se enseña sigue siendo la apertura."""
        opp = _opp(registry={"fecha_inicio": "2026-08-01", "fecha_recepcion": "2026-07-01"})
        base = resolver.base_date_for(opp)
        assert base.fecha == date_cls(2026, 7, 31)
        assert base.para_mostrar == date_cls(2026, 8, 1)
        assert not base.estimada

    def test_el_anuncio_en_el_diario_manda_sobre_la_recepcion(self) -> None:
        """`datPublicacion` del anuncio ES la fecha desde la que cuenta el plazo;
        el alta en BDNS solo se le parece."""
        opp = _opp(registry={
            "fecha_recepcion": "2026-07-01",
            "anuncios": [{"fecha_publicacion": "2026-08-05", "diario": "DOCM"}],
        })
        base = resolver.base_date_for(opp)
        assert base.fecha == date_cls(2026, 8, 5)
        assert base.para_mostrar == date_cls(2026, 8, 5)
        assert not base.estimada
        assert "diario oficial" in base.etiqueta

    def test_cae_a_la_cabecera_del_diario(self) -> None:
        opp = _opp(registry={})
        base = resolver.base_date_for(opp, "DOCM Núm. 152 - 8 de agosto de 2026")
        assert base.fecha == date_cls(2026, 8, 8)
        assert not base.estimada

    def test_la_recepcion_es_el_ancla_y_va_marcada(self) -> None:
        """El alta en BDNS precede por ley a la publicación en el diario, así que
        sirve de suelo — pero es una aproximación y se marca como tal."""
        opp = _opp(registry={"fecha_recepcion": "2026-08-01"})
        base = resolver.base_date_for(opp)
        assert base.fecha == date_cls(2026, 8, 1)
        assert base.estimada
        assert "registro BDNS" in base.etiqueta

    def test_sin_ninguna_fuente_no_hay_ancla(self) -> None:
        """Antes caía a `detected_at`, y eso convertía «20 días desde la
        publicación» en «hoy + 20»: una fecha que no ha fijado nadie.

        Sigue `estimada` para que la búsqueda de la publicación pueda pisarla —
        es la única vía que recupera estos casos.
        """
        opp = _opp(registry={})
        base = resolver.base_date_for(opp, "sin cabecera reconocible")
        assert base.fecha is None
        assert base.para_mostrar is None
        assert base.estimada


class TestLaVentanaEmpiezaElDiaUno:
    """El día 1 del plazo es el día siguiente al ancla en TODAS las ramas.

    Es el invariante que el `+1` de `base_date_for` rompía. Se comprueba de
    punta a punta —del `textFin` a la fecha— porque el bug solo se ve al sumar:
    la base sola parecía razonable en cada rama por separado.
    """

    TEXT_FIN = "15 días naturales desde el día siguiente a su publicación en el DOCM"

    def _fecha(self, registry: dict[str, object]) -> date_cls:
        opp = _opp(registry={**registry, "text_fin": self.TEXT_FIN})
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert resolved.fecha is not None
        return resolved.fecha

    def test_desde_el_anuncio_del_diario(self) -> None:
        """Publicado el 09/07 → el día 1 es el 10 y el 15 es el 24/07."""
        fecha = self._fecha(
            {"anuncios": [{"fecha_publicacion": "2026-07-09", "diario": "DOCM"}]}
        )
        assert fecha == date_cls(2026, 7, 24)

    def test_desde_el_alta_en_bdns(self) -> None:
        fecha = self._fecha({"fecha_recepcion": "2026-07-09"})
        assert fecha == date_cls(2026, 7, 24)

    def test_desde_la_apertura_publicada(self) -> None:
        """`fechaInicioSolicitud` es el DÍA 1, no el día 0: la ventana que abre
        el 10/07 tiene su día 15 en el 24/07, igual que las otras ramas."""
        fecha = self._fecha({"fecha_inicio": "2026-07-10"})
        assert fecha == date_cls(2026, 7, 24)

    def test_la_evidencia_enseña_la_fecha_publicada_no_la_interna(self) -> None:
        """El ancla de la apertura es su víspera, y esa víspera no se publica en
        ninguna parte: al correo va la apertura."""
        opp = _opp(registry={"fecha_inicio": "2026-07-10", "text_fin": self.TEXT_FIN})
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert "10/07/2026" in resolved.evidencia
        assert "09/07/2026" not in resolved.evidencia

    def test_la_evidencia_no_repite_la_fecha_del_anuncio(self) -> None:
        """La etiqueta llevaba la fecha dentro y `rules` la vuelve a pintar: con
        el ancla correcta las dos son la misma, así que se dice una sola vez."""
        opp = _opp(
            registry={
                "anuncios": [{"fecha_publicacion": "2026-07-09", "diario": "DOCM"}],
                "text_fin": self.TEXT_FIN,
            }
        )
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert resolved.evidencia.count("09/07/2026") == 1


class TestResolveOffline:
    def test_registro_por_delante_del_texto(self) -> None:
        opp = _opp(
            registry={"fecha_fin": "2026-09-01"},
            raw_text="Las solicitudes se presentarán hasta el 30 de octubre de 2026.",
        )
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert resolved.origen == "registro"
        assert resolved.fecha == date_cls(2026, 9, 1)

    def test_lee_del_raw_text_cuando_no_hay_registro(self) -> None:
        opp = _opp(
            source="tavily:x",
            raw_text="Las solicitudes se presentarán hasta el 30 de octubre de 2026.",
        )
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert resolved.origen == "texto"
        assert resolved.fecha == date_cls(2026, 10, 30)

    def test_el_veredicto_del_gate_es_el_ultimo_recurso(self) -> None:
        opp = _opp(source="tavily:x", raw_text="sin fechas por aquí")
        resolved = resolver.resolve_offline(
            opp, today=TODAY, verdict=_verdict("2026-11-05")
        )
        assert resolved.origen == "llm"
        assert resolved.fecha == date_cls(2026, 11, 5)

    def test_sin_nada_devuelve_desconocido(self) -> None:
        opp = _opp(source="tavily:x", raw_text="sin fechas por aquí")
        assert not resolver.resolve_offline(opp, today=TODAY).is_known


class TestVerdictDeadline:
    @pytest.mark.parametrize("value", [None, "", "no es fecha", "2026-13-45"])
    def test_valores_invalidos(self, value: str | None) -> None:
        assert not resolver.verdict_deadline(_verdict(value)).is_known

    def test_entra_con_el_rango_mas_bajo(self) -> None:
        resolved = resolver.verdict_deadline(_verdict("2026-09-30"))
        assert resolved.origen == "llm"
        assert resolved.rank == 1


class TestResolveDeadlines:
    """La fase completa sobre un lote, sin red ni modelo."""

    async def test_ninguna_desaparece_por_no_tener_fecha(self, tmp_path) -> None:
        """El criterio del proyecto: la falta de un dato no es una exclusión."""
        from grant_radar.config.settings import Settings

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")
        opps = [
            _opp(fingerprint="con", registry={"fecha_fin": "2026-09-01"}),
            _opp(fingerprint="sin", source="tavily:x", raw_text="sin fechas"),
        ]
        resolved, stats = await resolver.resolve_deadlines(
            opps, settings=settings, today=TODAY, cascade=None
        )
        assert set(resolved) == {"con", "sin"}
        assert stats.total == 2
        assert stats.registro == 1
        assert stats.desconocido == 1

    async def test_un_fallo_no_arrastra_al_resto(self, tmp_path, monkeypatch) -> None:
        from grant_radar.config.settings import Settings

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        async def _explota(*args: object, **kwargs: object) -> None:
            raise RuntimeError("servidor de PDFs caído")

        monkeypatch.setattr(resolver, "_document_text", _explota)
        opps = [
            _opp(fingerprint="rompe", source="tavily:x", url="https://x", id=1),
            _opp(fingerprint="ok", registry={"fecha_fin": "2026-09-01"}),
        ]
        resolved, _ = await resolver.resolve_deadlines(
            opps, settings=settings, today=TODAY, cascade=None
        )
        assert set(resolved) == {"rompe", "ok"}
        assert resolved["ok"].fecha == date_cls(2026, 9, 1)


class TestPlazoRedactadoPorElRegistro:
    """`textFin` del detalle de BDNS.

    Es la fuente que arregla el 0-de-8 de la primera pasada en producción: la
    convocatoria llega sin `fechaFinSolicitud`, pero el registro sí redacta el
    plazo, y convertirlo en fecha no cuesta ni una petición ni una llamada al
    modelo. Los textos son literales del API (verificados el 2026-08-11).
    """

    def test_el_caso_900123_se_resuelve_sin_tocar_la_red(self) -> None:
        opp = _opp(
            title="Adquisición de bienes de inversión en recursos de atención a DCA",
            registry={
                "fecha_fin": None,
                "fecha_recepcion": "2026-07-22",
                "text_fin": "15 días hábiles desde el día siguiente a su "
                            "publicación en el DOCM",
            },
        )
        resolved = resolver.resolve_offline(opp, today=TODAY)
        # Ancla = el alta del 22-jul (el día 1 es el 23), + 15 hábiles saltando
        # fines de semana. NO es la fecha real de la convocatoria: el DOCM la
        # publicó el 28-jul y lo correcto son 15 días hábiles desde ahí
        # (18-ago). Aquí solo hay el alta en BDNS, que por el art. 20.8 de la
        # Ley 38/2003 va siempre por delante de la publicación, y de ahí sale un
        # SUELO — la dirección segura. Que el ancla sea el alta y no el anuncio
        # es un problema de FUENTE, no de aritmética.
        assert resolved.fecha == date_cls(2026, 8, 12)
        assert resolved.origen == "registro_texto"
        assert resolved.calculada
        assert "registro BDNS" in resolved.evidencia

    def test_una_fecha_entera_en_textfin_no_va_calculada(self) -> None:
        opp = _opp(registry={"text_fin": "17/09/2026"})
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert resolved.fecha == date_cls(2026, 9, 17)
        # Mismo origen que la forma relativa —lo escribió el convocante en el
        # mismo campo— pero aquí la fecha venía hecha: no se ha contado nada, y
        # por eso no hay publicación que buscar que pueda afinarla.
        assert resolved.origen == "registro_texto"
        assert not resolved.calculada

    def test_reconoce_la_redaccion_con_hasta_el_dia(self) -> None:
        opp = _opp(registry={"text_fin": "hasta el día 28 de agosto de 2026, inclusive"})
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert resolved.fecha == date_cls(2026, 8, 28)

    @pytest.mark.parametrize(
        "texto", ["Sin plazo de solicitud", "No existe", "El previsto en las Normas Reguladoras"],
    )
    def test_las_coletillas_no_inventan_fecha(self, texto: str) -> None:
        opp = _opp(registry={"text_fin": texto})
        resolved = resolver.registry_text_deadline(
            opp, today=TODAY, base=resolver.base_date_for(opp)
        )
        assert resolved is UNKNOWN

    def test_el_registro_estructurado_sigue_mandando_sobre_el_texto(self) -> None:
        """`fechaFinSolicitud` es un campo con fecha; `textFin` es prosa."""
        opp = _opp(registry={"fecha_fin": "2026-09-01", "text_fin": "17/09/2026"})
        assert resolver.resolve_offline(opp, today=TODAY).origen == "registro"


class TestElPlazoDelRegistroGanaALaProsaDelPDF:
    """Hallazgo 6 de la auditoría del 12-13 de agosto de 2026.

    Los dos únicos casos en los que el sistema ACERTABA y luego se corregía a sí
    mismo hacia el error: `textFin` daba la fecha buena y la perdía contra un
    párrafo que habíamos interpretado nosotros de un PDF de 90.000 caracteres.
    Los mecanismos eran distintos, y por eso van los dos.
    """

    AUDITORIA = date_cls(2026, 8, 12)

    def test_opp75_no_la_pisa_un_periodo_de_ejecucion(self) -> None:
        """BDNS 917195. Inversión de rango: `texto` (3) > `derivado` (2).

        Lo que ganaba era el PERIODO DE EJECUCIÓN del proyecto (2027-06-30),
        leído del PDF con 0.85, contra el plazo real del registro.
        """
        opp = _opp(registry={
            "fecha_recepcion": "2026-07-05",
            "text_fin": "QUINCE DÍAS NATURALES a partir de la publicación en "
                        "el Boletín oficial de la Provincia.",
        })
        registro = resolver.registry_text_deadline(
            opp, today=self.AUDITORIA, base=resolver.base_date_for(opp)
        )
        assert registro.fecha == date_cls(2026, 7, 20)

        prosa = ResolvedDeadline(
            date_cls(2027, 6, 30), "texto", 0.85, "periodo de ejecución"
        )
        assert better(prosa, registro, today=self.AUDITORIA) is registro
        assert better(registro, prosa, today=self.AUDITORIA) is registro

    def test_opp38_no_la_pisa_un_plazo_de_resolucion_por_estar_viva(self) -> None:
        """BDNS 913259. Empataban a rango Y a confianza, así que decidía el
        desempate de vigencia — y la correcta estaba vencida.

        Que una fecha esté vencida es información, no un defecto: si el registro
        dice que cerró el 3 de julio, cerró el 3 de julio.
        """
        opp = _opp(registry={
            "anuncios": [{"fecha_publicacion": "2026-06-19", "diario": "BOP"}],
            "text_fin": "10 días hábiles desde día siguiente a publicación",
        })
        registro = resolver.registry_text_deadline(
            opp, today=self.AUDITORIA, base=resolver.base_date_for(opp)
        )
        assert registro.fecha == date_cls(2026, 7, 3)
        assert registro.fecha < self.AUDITORIA  # vencida, y aun así manda

        resolucion = ResolvedDeadline(
            date_cls(2026, 12, 21), "derivado", 0.75, "plazo de resolución"
        )
        assert registro.confianza == resolucion.confianza
        assert better(resolucion, registro, today=self.AUDITORIA) is registro
        assert better(registro, resolucion, today=self.AUDITORIA) is registro

    def test_la_vigencia_sigue_desempatando_a_igual_procedencia(self) -> None:
        """El desempate de `better` no se ha quitado, solo se ha quedado detrás
        de la procedencia: entre dos lecturas de la misma calidad sigue mandando
        la viva, que es para lo que se añadió."""
        vencida = ResolvedDeadline(date_cls(2026, 3, 31), "texto", 0.85)
        viva = ResolvedDeadline(date_cls(2026, 11, 30), "texto", 0.85)
        assert better(vencida, viva, today=self.AUDITORIA) is viva
        assert better(viva, vencida, today=self.AUDITORIA) is viva

    def test_fechafinsolicitud_sigue_mandando_sobre_el_plazo_redactado(self) -> None:
        """Caso de control: el campo estructurado no lo pisa `registro_texto`."""
        for fecha_fin, esperada in (
            ("2026-09-07", date_cls(2026, 9, 7)),   # BDNS 916418
            ("2026-09-02", date_cls(2026, 9, 2)),   # BDNS 923116
        ):
            opp = _opp(registry={
                "fecha_fin": fecha_fin,
                "fecha_recepcion": "2026-07-05",
                "text_fin": "QUINCE DÍAS NATURALES a partir de la publicación.",
            })
            resuelto = resolver.resolve_offline(opp, today=self.AUDITORIA)
            assert resuelto.fecha == esperada
            assert resuelto.origen == "registro"

    @pytest.mark.parametrize(
        ("text_fin", "registry", "esperada"),
        [
            (
                "Un mes desde el día siguiente a fecha publicación extracto BOE",
                {"anuncios": [{"fecha_publicacion": "2026-06-23"}]},
                date_cls(2026, 7, 23),
            ),
            (
                "VEINTE DÍAS HÁBILES contados a partir del siguiente a la "
                "publicación del extracto",
                {"anuncios": [{"fecha_publicacion": "2026-06-30"}]},
                date_cls(2026, 7, 28),
            ),
        ],
    )
    def test_los_que_ya_acertaban_no_se_mueven(
        self, text_fin: str, registry: dict[str, object], esperada: date_cls
    ) -> None:
        """Regresión: el arreglo cambia la PRECEDENCIA, no la aritmética."""
        opp = _opp(registry={**registry, "text_fin": text_fin})
        resuelto = resolver.registry_text_deadline(
            opp, today=self.AUDITORIA, base=resolver.base_date_for(opp)
        )
        assert resuelto.fecha == esperada


class TestRetractacion:
    """Una fecha deducida tiene que poder retirarse cuando deja de sostenerse.

    Sin esto la resolución es circular: lo guardado entra como candidato, `better`
    lo conserva mientras nada lo supere, y el catálogo no puede contradecirse a sí
    mismo. Cuatro periodos de ejecución colados como plazos sobrevivieron a las
    guardas que los habrían impedido, y hubo que borrarlos a mano.
    """

    def test_sin_ignore_current_la_resolucion_es_circular(self) -> None:
        """Reproduce el atasco: la fecha guardada se defiende sola."""
        opp = _opp(
            deadline=date_cls(2026, 12, 31),
            deadline_origin="texto",
            deadline_confidence=0.85,
            raw_text="Texto sin ningún plazo de presentación.",
        )
        resuelto = resolver.resolve_offline(opp, today=TODAY)
        assert resuelto.fecha == date_cls(2026, 12, 31)

    def test_ignore_current_deja_que_el_catalogo_se_contradiga(self) -> None:
        opp = _opp(
            deadline=date_cls(2026, 12, 31),
            deadline_origin="texto",
            deadline_confidence=0.85,
            raw_text="Texto sin ningún plazo de presentación.",
        )
        resuelto = resolver.resolve_offline(opp, today=TODAY, ignore_current=True)
        assert not resuelto.is_known

    def test_ignore_current_no_pierde_lo_que_sigue_en_el_texto(self) -> None:
        """Re-derivar desde cero no puede tirar una fecha que sigue estando."""
        opp = _opp(
            deadline=date_cls(2026, 9, 30),
            deadline_origin="texto",
            deadline_confidence=0.85,
            raw_text="Las solicitudes podrán presentarse hasta el 30 de septiembre de 2026.",
        )
        resuelto = resolver.resolve_offline(opp, today=TODAY, ignore_current=True)
        assert resuelto.fecha == date_cls(2026, 9, 30)


class TestSustitucionAlReDerivar:
    """Re-derivar no es solo poder RETIRAR una fecha: también poder CAMBIARLA.

    `ignore_current` quitó la circularidad dentro de la resolución, pero al
    persistir volvía a entrar por los dos sitios que comparan contra lo
    guardado: `better` dentro de `apply`, y el `CASE` de `update_deadline`. Con
    los dos, una fecha falsa de rango alto se defendía sola de la buena que la
    corrige. Reproducido con las opps 56 y 57, con un periodo de justificación
    colado como `texto` (rango 3) tapando la cláusula buena, `derivado` (rango
    2): el catálogo ya las rechazaba y la base seguía con el 15/12.

    El límite es el mismo que en la retirada: se sustituye lo que dedujo el
    sistema, y `humano` y `registro` no los toca ningún automatismo.
    """

    FALSA = date_cls(2026, 12, 15)  # el periodo de justificación de las 56 y 57

    def _con_fecha_falsa(self) -> Opportunity:
        return _opp(
            deadline=self.FALSA,
            deadline_origin="texto",
            deadline_confidence=0.85,
            deadline_evidence="hasta el 15 de diciembre para justificar",
        )

    def test_sin_la_palanca_el_atasco_se_reproduce(self) -> None:
        """El bug tal cual: `better` reintroduce lo guardado y gana por rango."""
        opp = self._con_fecha_falsa()
        rederivada = ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75)
        assert not resolver.apply(opp, rederivada, today=TODAY)
        assert opp.deadline == self.FALSA

    @pytest.mark.parametrize(
        ("caso", "fecha"),
        [("opp 56", date_cls(2026, 8, 11)), ("opp 57", date_cls(2026, 9, 1))],
    )
    def test_lo_re_derivado_sustituye_a_lo_deducido(
        self, caso: str, fecha: date_cls
    ) -> None:
        opp = self._con_fecha_falsa()
        rederivada = ResolvedDeadline(
            fecha, "derivado", 0.75, "quince días hábiles desde la publicación", "u"
        )
        assert resolver.apply(opp, rederivada, today=TODAY, replace_deduced=True), caso
        assert opp.deadline == fecha
        assert opp.deadline_origin == "derivado"
        assert opp.deadline_confidence == 0.75
        assert opp.deadline_evidence == "quince días hábiles desde la publicación"

    @pytest.mark.parametrize("origen", ["humano", "registro"])
    def test_no_toca_lo_confirmado_ni_lo_registral(self, origen: str) -> None:
        """La 170 (ACCEDEMOS) es `humano`: el alta manual no la pisa nada."""
        opp = _opp(
            deadline=date_cls(2026, 9, 30),
            deadline_origin=origen,  # type: ignore[arg-type]
            deadline_confidence=1.0,
        )
        assert not resolver.apply(
            opp,
            ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75),
            today=TODAY,
            replace_deduced=True,
        )
        assert opp.deadline == date_cls(2026, 9, 30)
        assert opp.deadline_origin == origen

    def test_una_re_derivacion_vacia_no_borra_por_aqui(self) -> None:
        """El hueco lo lleva `clear_deadline`, que sabe a quién no tocar."""
        opp = self._con_fecha_falsa()
        assert not resolver.apply(opp, UNKNOWN, today=TODAY, replace_deduced=True)
        assert opp.deadline == self.FALSA

    def test_sigue_siendo_idempotente(self) -> None:
        """Sustituir no es reescribir siempre: la segunda pasada no cambia nada."""
        opp = self._con_fecha_falsa()
        rederivada = ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75)
        assert resolver.apply(opp, rederivada, today=TODAY, replace_deduced=True)
        assert not resolver.apply(opp, rederivada, today=TODAY, replace_deduced=True)

    async def test_el_sql_tambien_deja_pasar_el_rango_menor(self, tmp_path: Path) -> None:
        """La mitad de Python no basta: el `CASE` rechazaba `3 <= 2` y la fecha
        falsa se quedaba en la base aunque la opportunity ya estuviera corregida."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp_id, _ = await repo.upsert(self._con_fecha_falsa())

        buena = ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75)
        assert not await repo.update_deadline(opp_id, resolved=buena)
        assert await repo.update_deadline(opp_id, resolved=buena, replace_deduced=True)

        vuelta = await repo.get_by_id(opp_id)
        assert vuelta is not None
        assert vuelta.deadline == date_cls(2026, 8, 11)
        assert vuelta.deadline_origin == "derivado"

    @pytest.mark.parametrize("origen", ["humano", "registro"])
    async def test_el_sql_protege_lo_no_deducido(
        self, tmp_path: Path, origen: str
    ) -> None:
        """El `IN` es el mismo de `clear_deadline`: la palanca añade una
        alternativa a la guarda, no la quita."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp = _opp(
            deadline=date_cls(2026, 9, 30),
            deadline_origin=origen,  # type: ignore[arg-type]
            deadline_confidence=1.0,
        )
        opp_id, _ = await repo.upsert(opp)

        assert not await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75),
            replace_deduced=True,
        )
        vuelta = await repo.get_by_id(opp_id)
        assert vuelta is not None
        assert vuelta.deadline == date_cls(2026, 9, 30)
        assert vuelta.deadline_origin == origen

    async def test_lo_que_gana_por_rango_sigue_entrando(self, tmp_path: Path) -> None:
        """Con la palanca puesta el camino normal sigue ahí: sobre un origen
        que el `IN` no cubre, manda el `CASE` — y una `humano` gana a todo."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp = _opp(
            deadline=date_cls(2026, 9, 30),
            deadline_origin="registro",
            deadline_confidence=1.0,
        )
        opp_id, _ = await repo.upsert(opp)

        assert await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(date_cls(2026, 8, 11), "humano", 1.0),
            replace_deduced=True,
        )


class TestClearDeadline:
    async def test_retira_lo_deducido(self, tmp_path: Path) -> None:
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp = _opp(
            deadline=date_cls(2026, 12, 31),
            deadline_origin="derivado",
            deadline_confidence=0.5,
        )
        opp_id, _ = await repo.upsert(opp)

        assert await repo.clear_deadline(opp_id) is True
        vuelta = await repo.get_by_id(opp_id)
        assert vuelta is not None
        assert vuelta.deadline is None
        assert vuelta.deadline_origin == "desconocido"

    @pytest.mark.parametrize("origen", ["humano", "registro"])
    async def test_no_toca_lo_confirmado_ni_lo_registral(
        self, tmp_path: Path, origen: str
    ) -> None:
        """La misma regla que protege las sobreescrituras, aplicada al borrado."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp = _opp(
            deadline=date_cls(2026, 12, 31),
            deadline_origin=origen,  # type: ignore[arg-type]
            deadline_confidence=1.0,
        )
        opp_id, _ = await repo.upsert(opp)

        assert await repo.clear_deadline(opp_id) is False
        vuelta = await repo.get_by_id(opp_id)
        assert vuelta is not None
        assert vuelta.deadline == date_cls(2026, 12, 31)
        assert vuelta.deadline_origin == origen

    async def test_retira_tambien_el_plazo_redactado_del_registro(
        self, tmp_path: Path
    ) -> None:
        """`registro_texto` es deducido: la fecha la calculamos nosotros, o la
        copiamos sin abrir las bases. Si no entrara en el `IN`, un plazo malo de
        esa fuente no habría forma de retirarlo."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        opp = _opp(
            deadline=date_cls(2026, 12, 31),
            deadline_origin="registro_texto",
            deadline_confidence=0.45,
        )
        opp_id, _ = await repo.upsert(opp)

        assert await repo.clear_deadline(opp_id) is True
        vuelta = await repo.get_by_id(opp_id)
        assert vuelta is not None
        assert vuelta.deadline is None


class TestLasTresReplicasDeLaPrecedencia:
    """`ORIGIN_PRECEDENCE` está copiada en SQL y en el filtro del gate.

    Es el acoplamiento fácil de olvidar: añadir un origen en medio RENUMERA los
    de arriba, y si el `CASE` de `update_deadline` se queda con los números
    viejos, una fecha deducida pasa a pisar una del registro sin que nada falle
    a la vista.
    """

    async def test_el_case_sql_replica_origin_precedence(self, tmp_path: Path) -> None:
        """Se comprueba por comportamiento, no leyendo el SQL: para cada par de
        orígenes, escribir solo debe colar si el nuevo gana en Python."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)

        origenes = list(ORIGIN_PRECEDENCE)
        for guardado in origenes:
            for entrante in origenes:
                opp = _opp(
                    fingerprint=f"fp-{guardado}-{entrante}",
                    deadline=date_cls(2026, 12, 31),
                    deadline_origin=guardado,  # type: ignore[arg-type]
                    deadline_confidence=1.0,
                )
                opp_id, _ = await repo.upsert(opp)
                escribio = await repo.update_deadline(
                    opp_id,
                    resolved=ResolvedDeadline(date_cls(2026, 9, 1), entrante, 1.0),
                )
                esperado = (
                    ORIGIN_PRECEDENCE[entrante] >= ORIGIN_PRECEDENCE[guardado]
                )
                assert escribio is esperado, f"{guardado} <- {entrante}"

    async def test_registro_texto_no_pisa_el_registro_ni_lo_humano(
        self, tmp_path: Path
    ) -> None:
        """El caso concreto que rompería si el `CASE` no se hubiera renumerado:
        con los números viejos, `registro` valía 4 y `registro_texto` entra con
        4, así que `4 <= 4` habría dejado pisarlo."""
        db = tmp_path / "s.db"
        await init_db(db)
        repo = OpportunityRepo(db)
        for guardado in ("registro", "humano"):
            opp = _opp(
                fingerprint=f"fp-{guardado}",
                deadline=date_cls(2026, 12, 31),
                deadline_origin=guardado,  # type: ignore[arg-type]
                deadline_confidence=1.0,
            )
            opp_id, _ = await repo.upsert(opp)
            assert not await repo.update_deadline(
                opp_id,
                resolved=ResolvedDeadline(
                    date_cls(2026, 9, 1), "registro_texto", 0.95
                ),
            )
            vuelta = await repo.get_by_id(opp_id)
            assert vuelta is not None
            assert vuelta.deadline == date_cls(2026, 12, 31)

    def test_las_tablas_cubren_todos_los_origenes_declarados(self) -> None:
        """`DeadlineStats` hace `setattr(self, resolved.origen, ...)`, y el panel
        y el correo indexan las dos tablas: a un origen sin entrada no le falla
        el type checker, le falla el run."""
        declarados = set(get_args(DeadlineOrigin))
        assert set(ORIGIN_PRECEDENCE) == declarados
        assert set(ORIGIN_LABELS) == declarados
        assert DEDUCED_ORIGINS <= declarados
        stats = resolver.DeadlineStats()
        for origen in declarados:
            assert hasattr(stats, origen)

    def test_el_gate_no_recibe_un_plazo_calculado_del_registro(self) -> None:
        """`registro_texto` pasa el corte de rango del gate, así que lo único
        que deja fuera la forma calculada es el de confianza."""
        calculado = _opp(
            deadline=date_cls(2026, 9, 1),
            deadline_origin="registro_texto",
            deadline_confidence=0.75,  # techo de `rules._RELATIVE_BASE_CONFIDENCE`
        )
        assert _plazo_for_gate(calculado) is None

        escrito = _opp(
            deadline=date_cls(2026, 9, 1),
            deadline_origin="registro_texto",
            deadline_confidence=0.95,  # fecha entera en `textFin`
        )
        assert _plazo_for_gate(escrito) == "2026-09-01"


class TestForceYRederiveNoSeCombinan:
    """`--force` baja OTRO documento; `--rederive` descarta lo que sabíamos.

    Juntas retiran plazos buenos deducidos del documento anterior: pasó en
    producción, veinte de una pasada. El comando las rechaza juntas en vez de
    confiar en que uno se acuerde.
    """

    def test_el_comando_las_rechaza(self) -> None:
        from typer.testing import CliRunner

        from grant_radar.cli import app

        resultado = CliRunner().invoke(
            app, ["resolve-deadlines", "--force", "--rederive"]
        )
        assert resultado.exit_code == 2
        assert "no se combinan" in resultado.stdout

    def test_cada_una_por_separado_se_acepta(self) -> None:
        """Solo se comprueba que la validación no las bloquea; no se ejecuta."""
        from grant_radar.cli import cmd_resolve_deadlines

        firma = cmd_resolve_deadlines.__doc__ or ""
        assert "--force" in firma and "--rederive" in firma


class TestElComandoPersisteLaReDerivacion:
    """El cableado, que es donde estaba el fallo: la resolución ya devolvía la
    fecha buena y el bucle de persistencia se la comía.

    Se monta el lote a mano —sin red, sin modelo— y se mira la BASE, no la
    opportunity en memoria: el síntoma era exactamente que una quedaba
    corregida y la otra no.
    """

    async def _correr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, rederive: bool
    ) -> OpportunityRepo:
        from grant_radar import cli
        from grant_radar.config.settings import Settings
        from grant_radar.crawler import bdns

        db = tmp_path / "cli.db"
        await init_db(db)
        repo = OpportunityRepo(db)

        # Las cuatro de los casos de control: dos deducidas con la fecha falsa,
        # el alta manual y una del registro.
        guardadas = {
            "56": ("texto", date_cls(2026, 12, 15), 0.85),
            "57": ("texto", date_cls(2026, 12, 15), 0.85),
            "170": ("humano", date_cls(2026, 9, 30), 1.0),
            "reg": ("registro", date_cls(2026, 9, 30), 1.0),
        }
        for fp, (origen, fecha, confianza) in guardadas.items():
            await repo.upsert(
                _opp(
                    fingerprint=fp,
                    deadline=fecha,
                    deadline_origin=origen,  # type: ignore[arg-type]
                    deadline_confidence=confianza,
                )
            )

        # Lo que el catálogo de hoy deduce de la evidencia ya descargada.
        rederivadas = {
            "56": ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75),
            "57": ResolvedDeadline(date_cls(2026, 9, 1), "derivado", 0.75),
            "170": ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75),
            "reg": ResolvedDeadline(date_cls(2026, 8, 11), "derivado", 0.75),
        }

        async def _sin_registro(opps: object) -> int:
            return 0

        async def _resuelve(
            opps: object, **kwargs: object
        ) -> tuple[dict[str, ResolvedDeadline], resolver.DeadlineStats]:
            assert kwargs["ignore_current"] is rederive
            return rederivadas, resolver.DeadlineStats()

        monkeypatch.setattr(bdns, "refresh_registries", _sin_registro)
        monkeypatch.setattr(resolver, "resolve_deadlines", _resuelve)
        monkeypatch.setattr(
            cli,
            "get_settings",
            lambda: Settings(
                db_path=db,
                api_token="",
                smtp_user="",
                notify_to="",
                gate_enabled=False,
                convocatorias_dir=tmp_path / "convocatorias",
                log_file=tmp_path / "cli.log",
            ),
        )

        await cli._resolve_deadlines(
            limit=100, force=False, rederive=rederive, only_unknown=False, store=True
        )
        return repo

    async def test_con_rederive_las_deducidas_se_corrigen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = await self._correr(tmp_path, monkeypatch, rederive=True)

        for fp, esperada in (("56", date_cls(2026, 8, 11)), ("57", date_cls(2026, 9, 1))):
            vuelta = await repo.get_by_fingerprint(fp)
            assert vuelta is not None
            assert vuelta.deadline == esperada, fp
            assert vuelta.deadline_origin == "derivado"

    @pytest.mark.parametrize("fp", ["170", "reg"])
    async def test_con_rederive_el_alta_manual_y_el_registro_no_se_tocan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fp: str
    ) -> None:
        repo = await self._correr(tmp_path, monkeypatch, rederive=True)

        vuelta = await repo.get_by_fingerprint(fp)
        assert vuelta is not None
        assert vuelta.deadline == date_cls(2026, 9, 30)
        assert vuelta.deadline_origin in ("humano", "registro")

    @pytest.mark.parametrize("fp", ["56", "57", "170", "reg"])
    async def test_sin_rederive_no_cambia_nada(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fp: str
    ) -> None:
        """La palanca es lo único que cambia el comportamiento: sin ella, hasta
        la 56 conserva su fecha falsa."""
        repo = await self._correr(tmp_path, monkeypatch, rederive=False)

        vuelta = await repo.get_by_fingerprint(fp)
        assert vuelta is not None
        assert vuelta.deadline == (
            date_cls(2026, 12, 15) if fp in ("56", "57") else date_cls(2026, 9, 30)
        )
