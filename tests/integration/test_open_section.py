"""La sección de abiertas se lee de la BASE, no de la pasada.

Es el arreglo del hallazgo 10 de la auditoría del 12-13/08/2026. Los tres tests
que importan reproducen los tres agujeros del diseño anterior:

- `test_lo_de_ayer_sigue_saliendo_hoy`: descubierta el lunes, abierta el
  viernes, y el viernes seguía sin mencionarse.
- `test_el_alta_a_mano_sale_aunque_no_pase_por_el_gate`: el caso ACCEDEMOS —
  registrada a mano porque el crawler no la encontraba, y perdida igual porque
  nunca era «nueva» en una pasada.
- `test_corregir_la_fecha_al_alza_revive_la_convocatoria`: el caso de la 54.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import structlog.testing

from grant_radar.config.settings import Settings, load_ong_profile
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import ResolvedDeadline
from grant_radar.gate.prefilter import (
    MOTIVO_DOMINIO,
    MOTIVO_OTRA_CCAA,
    MOTIVO_SIN_TEMAS,
    MOTIVO_VIEJO,
)
from grant_radar.gate.schema import GateVerdict
from grant_radar.notifier.open_set import collect_open_undecided
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo
from grant_radar.triage.service import apply_triage

TODAY = date(2026, 8, 16)

# El perfil REAL, no uno de mentira: la sección lo usa para reevaluar la regla 4
# sobre filas ya guardadas, y contra un perfil sintético estos tests no dirían
# nada sobre lo que hace la pasada de verdad. Los seeds de aquí que no son de
# registro son dos —una que encaja y otra que no— y ninguna depende de una
# keyword de borde: ver `TestElAvisoDeRetencion`.
PERFIL = load_ong_profile()


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "test.db"
    await init_db(db)
    return Settings(
        smtp_user="",
        notify_to="",
        api_token="",
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )


def _verdict(
    item_id: str,
    *,
    encaje: float = 0.8,
    plazo_vigente: bool = True,
    tipo: str = "convocatoria_abierta",
) -> GateVerdict:
    return GateVerdict(
        item_id=item_id,
        tipo_pagina=tipo,  # type: ignore[arg-type]
        elegible_entidades_sin_animo_lucro=True,
        territorio_aplica=True,
        plazo_vigente=plazo_vigente,
        encaje_perfil=encaje,
        titulo_limpio="",
        deadline_iso=None,
        resumen_1_linea="Resumen de prueba",
    )


async def _seed(
    settings: Settings,
    *,
    fingerprint: str,
    title: str,
    deadline: date | None,
    source: str = "bdns",
    detected_days_ago: int = 0,
    verdict: GateVerdict | None = None,
    deadline_origin: str = "registro",
    entry_origin: str = "crawler",
    matches_ong_profile: bool = True,
    url: str | None = None,
) -> int:
    repo = OpportunityRepo(settings.db_path)
    opp_id, _ = await repo.upsert(
        Opportunity(
            fingerprint=fingerprint,
            source=source,
            url=url or f"https://example.test/{fingerprint}",
            title=title,
            deadline=deadline,
            deadline_origin=deadline_origin,  # type: ignore[arg-type]
            entry_origin=entry_origin,  # type: ignore[arg-type]
            detected_at=datetime.now(UTC) - timedelta(days=detected_days_ago),
            matches_ong_profile=matches_ong_profile,
        )
    )
    if verdict is not None:
        await GateVerdictRepo(settings.db_path).upsert(opp_id, verdict)
    return opp_id


async def _titulos(settings: Settings, **kwargs) -> list[str]:
    items = await collect_open_undecided(
        settings.db_path, today=TODAY, profile=PERFIL, **kwargs
    )
    return [i["title"] for i in items]


class TestLosTresAgujeros:
    async def test_lo_de_ayer_sigue_saliendo_hoy(self, settings: Settings) -> None:
        """Descubierta hace cinco días, abierta hasta septiembre: sigue estando.

        Antes desaparecía del correo al día siguiente de descubrirla, sin que
        nadie la retirara.
        """
        await _seed(
            settings,
            fingerprint="de-hace-cinco-dias",
            title="Convocatoria del lunes",
            deadline=date(2026, 9, 30),
            detected_days_ago=5,
            verdict=_verdict("de-hace-cinco-dias"),
        )
        assert await _titulos(settings) == ["Convocatoria del lunes"]

    async def test_el_alta_a_mano_sale_aunque_no_pase_por_el_gate(
        self, settings: Settings
    ) -> None:
        """El caso ACCEDEMOS: sin veredicto del gate, y aun así al correo.

        Exigir veredicto dejaría fuera todo lo registrado a mano, que es
        justamente lo que se registra porque el crawler no lo encuentra.
        """
        await _seed(
            settings,
            fingerprint="accedemos-2026",
            title="Ayudas al empleo Accedemos 2026",
            deadline=date(2026, 9, 30),
            source="manual",
            deadline_origin="humano",
            entry_origin="humano",
            verdict=None,
        )
        assert await _titulos(settings) == ["Ayudas al empleo Accedemos 2026"]

    async def test_corregir_la_fecha_al_alza_revive_la_convocatoria(
        self, settings: Settings
    ) -> None:
        """El caso de la 54: 12/08 → 18/08.

        Con la fecha vieja está vencida y no sale. Al corregirla vuelve, y el
        veredicto del gate sigue diciendo lo que dijo el día que se evaluó —
        por eso la vigencia se calcula contra la base y no contra el veredicto.
        """
        opp_id = await _seed(
            settings,
            fingerprint="fecha-corregida",
            title="Convocatoria con fecha corregida",
            deadline=date(2026, 8, 12),
            verdict=_verdict("fecha-corregida", plazo_vigente=False),
        )
        assert await _titulos(settings) == []

        repo = OpportunityRepo(settings.db_path)
        escrito = await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(
                fecha=date(2026, 8, 18),
                origen="humano",
                confianza=1.0,
                evidencia="Corregida a mano en el panel",
            ),
        )
        assert escrito
        assert await _titulos(settings) == ["Convocatoria con fecha corregida"]


class TestLasDosAusenciasDeVeredicto:
    """No tener veredicto significa dos cosas, y solo una de ellas entra.

    La regla vieja —«lo que no tiene veredicto entra»— era correcta en
    intención y demasiado ancha en extensión: no distinguía «lo aprobó una
    persona» de «al gate no le ha dado tiempo». Lo primero está aprobado; lo
    segundo está pendiente.
    """

    async def test_lo_del_crawler_sin_evaluar_no_entra(
        self, settings: Settings
    ) -> None:
        """Una portada de portal que el gate no ha mirado no es una
        convocatoria aprobada: es material sin evaluar."""
        await _seed(
            settings,
            fingerprint="portal-sin-evaluar",
            title="Buscar subvenciones y ayudas para entidades sin ánimo de lucro",
            deadline=date(2027, 12, 31),
            source="tavily:convocatoria ayudas",
            deadline_origin="texto",
            verdict=None,
        )
        assert await _titulos(settings) == []

    async def test_el_camino_normal_sigue_abierto(self, settings: Settings) -> None:
        """No se pierde: entra el día que el gate la aprueba, que es su camino.

        Es la mitad que hace aceptable retenerla. Si evaluar no la reintrodujera,
        el arreglo sería otro descarte silencioso.
        """
        opp_id = await _seed(
            settings,
            fingerprint="pendiente-de-gate",
            title="Convocatoria que el gate aún no ha visto",
            deadline=date(2026, 9, 30),
            verdict=None,
        )
        assert await _titulos(settings) == []

        await GateVerdictRepo(settings.db_path).upsert(
            opp_id, _verdict("pendiente-de-gate")
        )
        assert await _titulos(settings) == [
            "Convocatoria que el gate aún no ha visto"
        ]

    async def test_al_alta_a_mano_no_la_tumba_el_gate(
        self, settings: Settings
    ) -> None:
        """La metió una persona: quien la saca es esa persona desde el panel.

        Puede acabar teniendo veredicto si el crawler encuentra la misma URL y
        cae en el mismo fingerprint. Que ese veredicto la borrase sería volver
        a perder ACCEDEMOS por el otro extremo.
        """
        await _seed(
            settings,
            fingerprint="a-mano-mal-juzgada",
            title="Alta a mano que el gate llama portal",
            deadline=date(2026, 9, 30),
            source="manual",
            entry_origin="humano",
            verdict=_verdict("a-mano-mal-juzgada", tipo="portal", encaje=0.0),
        )
        assert await _titulos(settings) == ["Alta a mano que el gate llama portal"]

    async def test_el_discriminante_es_el_alta_y_no_el_plazo(
        self, settings: Settings
    ) -> None:
        """`deadline_origin='humano'` NO sirve para distinguirlas.

        Habla del plazo, no del alta. Los dos casos que lo delatan van juntos
        aquí porque son la misma equivocación por sus dos lados:

        - una fecha corregida a mano en el panel sobre material del crawler
          lleva `deadline_origin='humano'` sin que nadie haya dado de alta nada;
        - un alta a mano SIN fecha no lo lleva, y con ese criterio se perdería.
        """
        await _seed(
            settings,
            fingerprint="crawler-con-fecha-corregida",
            title="Del crawler, con el plazo corregido a mano",
            deadline=date(2026, 9, 30),
            deadline_origin="humano",
            entry_origin="crawler",
            verdict=None,
        )
        await _seed(
            settings,
            fingerprint="a-mano-sin-fecha",
            title="A mano y sin fecha",
            deadline=None,
            source="manual",
            deadline_origin="desconocido",
            entry_origin="humano",
            verdict=None,
        )
        assert await _titulos(settings) == ["A mano y sin fecha"]

    async def test_el_valor_por_defecto_es_el_seguro(
        self, settings: Settings
    ) -> None:
        """Lo que no diga expresamente que lo metió una persona, no lo hizo.

        Importa porque la columna es nueva: una fila escrita por un camino que
        todavía no la rellene tiene que caer del lado que no inventa
        aprobaciones.
        """
        repo = OpportunityRepo(settings.db_path)
        await repo.upsert(
            Opportunity(
                fingerprint="sin-decir-nada",
                source="tavily:lo que sea",
                url="https://example.test/sin-decir-nada",
                title="No dice quién la metió",
                deadline=date(2026, 9, 30),
                detected_at=datetime.now(UTC),
                matches_ong_profile=True,
            )
        )
        guardada = await repo.get_by_fingerprint("sin-decir-nada")
        assert guardada is not None
        assert guardada.entry_origin == "crawler"
        assert await _titulos(settings) == []


class TestCriterioDeSeleccion:
    async def test_el_silencio_no_es_un_descarte(self, settings: Settings) -> None:
        """Sin tocar nada en el panel, sigue saliendo."""
        await _seed(
            settings,
            fingerprint="sin-tocar",
            title="Nadie la ha tocado",
            deadline=date(2026, 9, 30),
            verdict=_verdict("sin-tocar"),
        )
        assert await _titulos(settings) == ["Nadie la ha tocado"]

    @pytest.mark.parametrize("status", ["preparing", "ignored", "presented"])
    async def test_decidirla_la_saca_de_la_seccion(
        self, settings: Settings, status: str
    ) -> None:
        """Criterio de aceptación: marcarla «en proceso» la saca del siguiente
        envío. Igual con «descartada» y «presentada»."""
        opp_id = await _seed(
            settings,
            fingerprint="decidida",
            title="Ya decidida",
            deadline=date(2026, 9, 30),
            verdict=_verdict("decidida"),
        )
        assert await _titulos(settings) == ["Ya decidida"]

        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status=status,
            reason="",
            note="",
        )
        assert await _titulos(settings) == []

    async def test_lo_vencido_no_sale(self, settings: Settings) -> None:
        await _seed(
            settings,
            fingerprint="vencida",
            title="Cerró ayer",
            deadline=date(2026, 8, 15),
            verdict=_verdict("vencida"),
        )
        assert await _titulos(settings) == []

    async def test_lo_que_cierra_hoy_todavia_sale(self, settings: Settings) -> None:
        """Cerrar hoy es estar abierta: el último día cuenta."""
        await _seed(
            settings,
            fingerprint="cierra-hoy",
            title="Cierra hoy",
            deadline=TODAY,
            verdict=_verdict("cierra-hoy"),
        )
        assert await _titulos(settings) == ["Cierra hoy"]

    async def test_sin_fecha_no_se_esconde(self, settings: Settings) -> None:
        """`deadline IS NULL` no es «no urgente», es «no supimos fecharla»."""
        await _seed(
            settings,
            fingerprint="sin-fecha",
            title="Sin fecha conocida",
            deadline=None,
            deadline_origin="desconocido",
            verdict=_verdict("sin-fecha"),
        )
        assert await _titulos(settings) == ["Sin fecha conocida"]

    async def test_lo_que_el_gate_descarto_por_encaje_no_vuelve(
        self, settings: Settings
    ) -> None:
        """La sección no re-litiga al gate: si no daba el corte de encaje, no
        entra por aquí. Lo que se recalcula es la vigencia, no la relevancia."""
        await _seed(
            settings,
            fingerprint="encaje-bajo",
            title="No encaja",
            deadline=date(2026, 9, 30),
            verdict=_verdict("encaje-bajo", encaje=0.05),
        )
        assert await _titulos(settings) == []

    async def test_una_noticia_no_es_una_convocatoria(
        self, settings: Settings
    ) -> None:
        await _seed(
            settings,
            fingerprint="noticia",
            title="Noticia sobre ayudas",
            deadline=date(2026, 9, 30),
            verdict=_verdict("noticia", tipo="noticia"),
        )
        assert await _titulos(settings) == []

    async def test_el_perfil_de_palabras_clave_no_esconde_lo_que_el_gate_aprueba(
        self, settings: Settings
    ) -> None:
        """El caso de la 70: `matches_ong_profile = 0` y el gate diciendo 0,80.

        El filtro de perfil es el criterio de palabras clave de la fase 1, el
        que el gate vino a sustituir. Mientras estuvo en la consulta, un
        desacuerdo entre los dos lo ganaba el jubilado y en silencio: la
        convocatoria no llegaba ni a evaluarse contra el veredicto que ya
        existía y que decía que encajaba.
        """
        await _seed(
            settings,
            fingerprint="perfil-cero",
            title="Mujeres que lideran",
            deadline=date(2026, 9, 30),
            matches_ong_profile=False,
            verdict=_verdict("perfil-cero", encaje=0.8),
        )
        assert await _titulos(settings) == ["Mujeres que lideran"]

    async def test_sin_perfil_y_sin_veredicto_sigue_sin_entrar(
        self, settings: Settings
    ) -> None:
        """Quitar el filtro de perfil no abre la puerta a lo no evaluado.

        Quien retiene aquí es la falta de veredicto sobre algo del crawler, no
        las palabras clave: por eso quitarlo no ensancha el correo. Medido
        sobre producción el 19/08/2026, las 138 filas que dejó pasar se
        quedaron todas en este paso o en el del encaje.
        """
        await _seed(
            settings,
            fingerprint="perfil-cero-sin-veredicto",
            title="Portada de un portal",
            deadline=date(2026, 9, 30),
            matches_ong_profile=False,
            verdict=None,
        )
        assert await _titulos(settings) == []


class TestNoDuplica:
    async def test_lo_que_ya_va_como_novedad_no_se_repite(
        self, settings: Settings
    ) -> None:
        """Una recién descubierta es a la vez nueva y abierta sin decidir: si
        no se excluye, sale dos veces en el mismo correo."""
        await _seed(
            settings,
            fingerprint="recien-descubierta",
            title="Recién descubierta",
            deadline=date(2026, 9, 30),
            verdict=_verdict("recien-descubierta"),
        )
        await _seed(
            settings,
            fingerprint="ya-conocida",
            title="Ya conocida",
            deadline=date(2026, 9, 30),
            verdict=_verdict("ya-conocida"),
        )
        titulos = await _titulos(
            settings, exclude_fingerprints={"recien-descubierta"}
        )
        assert titulos == ["Ya conocida"]


class TestElAvisoDeRetencion:
    """El warning solo habla de lo que espera a alguien.

    Al jubilar el filtro de `matches_ong_profile` en la consulta, el recuento de
    «sin veredicto» pasó a ver 93 filas por pasada sobre producción. No eran una
    cola: las había tirado el pre-filtro a propósito y no iban a tener veredicto
    nunca. Un aviso que salta 93 veces al día no se lee, y ahí dentro se pierde
    el día que la retención sea real — el mismo descarte silencioso que el aviso
    venía a impedir.
    """

    async def _pasada(self, settings: Settings) -> tuple[dict, list[dict]]:
        """Devuelve (evento info de la pasada, warnings de retención)."""
        with structlog.testing.capture_logs() as logs:
            await collect_open_undecided(settings.db_path, today=TODAY, profile=PERFIL)
        info = [e for e in logs if e["event"] == "notifier.open_set.collected"]
        assert len(info) == 1
        return info[0], [
            e for e in logs if e["event"] == "notifier.open_set.en_cola_de_gate"
        ]

    async def _sembrar_ruido_del_prefiltro(self, settings: Settings) -> None:
        """Las cuatro familias que el pre-filtro tira, una de cada."""
        await _seed(
            settings, fingerprint="yt", title="Charla sobre inclusión social",
            deadline=None, source="tavily",
            url="https://www.youtube.com/watch?v=xyz",
        )
        await _seed(
            settings, fingerprint="ccaa", title="Ayudas de la Generalitat",
            deadline=None, source="tavily",
            url="https://www.gva.es/es/inicio/procedimientos?id=1",
        )
        await _seed(
            settings, fingerprint="viejo", title="Bases reguladoras 2019",
            deadline=None, source="tavily",
            url="https://ejemplo.es/bases_2019.pdf",
        )
        await _seed(
            settings, fingerprint="sin-temas", title="Ayudas a pymes industriales",
            deadline=None, source="tavily", matches_ong_profile=False,
            url="https://ejemplo.es/pymes",
        )

    async def test_lo_que_tiro_el_prefiltro_no_es_una_alarma(
        self, settings: Settings
    ) -> None:
        """Cuatro descartadas a propósito: se cuentan, con su motivo, y en info.

        Que salgan agregadas y no calladas importa — el pre-filtro que recorta
        en silencio es indistinguible del que no filtra.
        """
        await self._sembrar_ruido_del_prefiltro(settings)
        info, warnings = await self._pasada(settings)

        assert warnings == []
        assert info["en_cola_de_gate"] == 0
        assert info["rechazadas_por_prefiltro"] == 4
        assert info["por_motivo"] == {
            MOTIVO_DOMINIO: 1,
            MOTIVO_OTRA_CCAA: 1,
            MOTIVO_VIEJO: 1,
            MOTIVO_SIN_TEMAS: 1,
        }

    async def test_el_aviso_sube_de_cero_a_uno_y_significa_algo(
        self, settings: Settings
    ) -> None:
        """El criterio entero, en un test.

        Con la base llena de ruido del pre-filtro el aviso vale 0. La primera
        convocatoria que pasa el pre-filtro y se queda sin veredicto —el gate
        caído, sin cuota, o sin llegar a verla— lo sube a 1. Ese 1 es el que hay
        que poder ver, y antes nacía dentro de un 93.
        """
        await self._sembrar_ruido_del_prefiltro(settings)
        _, warnings = await self._pasada(settings)
        assert warnings == []

        await _seed(
            settings,
            fingerprint="retenida",
            title="Convocatoria de inclusión social",
            deadline=date(2026, 9, 30),
            source="tavily",
            matches_ong_profile=True,
            url="https://www.fundacionejemplo.org/convocatoria-2026",
        )
        info, warnings = await self._pasada(settings)

        assert len(warnings) == 1
        assert warnings[0]["n"] == 1
        assert warnings[0]["log_level"] == "warning"
        assert info["en_cola_de_gate"] == 1
        # El ruido no se ha movido: sigue contado aparte y sin gritar.
        assert info["rechazadas_por_prefiltro"] == 4

    async def test_el_registro_sin_veredicto_si_espera(
        self, settings: Settings
    ) -> None:
        """BDNS salta el pre-filtro entero, así que una suya sin veredicto no la
        tiró nadie: está esperando. Aunque su `matches_ong_profile` sea 0, que
        en el registro es señal y no veto."""
        await _seed(
            settings,
            fingerprint="bdns-sin-juzgar",
            title="Subvención nominativa de la Junta",
            deadline=date(2026, 9, 30),
            source="bdns",
            matches_ong_profile=False,
            url="https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/924300",
        )
        info, warnings = await self._pasada(settings)

        assert info["rechazadas_por_prefiltro"] == 0
        assert info["en_cola_de_gate"] == 1
        assert len(warnings) == 1
