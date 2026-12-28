"""La fecha de publicación resuelta contra el archivo del DOCM.

El caso de control es el mismo de siempre, la BDNS 900123: el registro da el
alta (22/07/2026) y no la publicación (28/07/2026), y contar los quince días
hábiles desde el alta enseña vencida una convocatoria que está viva. Lo que
cambia aquí es de dónde sale la fecha buena — del sumario que archivamos
nosotros, sin red, sin cuota y sin modelo.

Ningún test toca el DOCM: el índice entra por un doble o por el repo real sobre
SQLite en tmp_path.
"""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_cls
from pathlib import Path
from typing import Any

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import resolver
from grant_radar.deadline.archive import (
    ORGANISMO_MIN_SCORE,
    TITULO_MIN_SCORE,
    DOCMArchive,
    contencion,
    fecha_en_url_docm,
    tokens,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import DOCMSumarioRepo

TODAY = date_cls(2026, 8, 15)
ALTA = date_cls(2026, 7, 22)
PUBLICACION = date_cls(2026, 7, 28)
TEXT_FIN = "15 días hábiles desde el día siguiente a su publicación en el DOCM"

DISPOSICION_URL = (
    "https://docm.jccm.es/docm/descargarArchivo.do"
    "?ruta=2026/07/28/pdf/2026_5123.pdf&tipo=rutaDocm"
)

# Caso real con el organismo y el colectivo cambiados.
# El título tal y como lo imprime el sumario del 28/07/2026, verificado contra
# docm.jccm.es: la resolución que ORDENA la publicación envuelve a la que
# convoca, el registro solo conoce la segunda, y el código BDNS va al final.
TITULO_DOCM = (
    "Ayudas y Subvenciones. Resolución de 22/07/2026 , de la Secretaría General, "
    "por la que se ordena la publicación en el Diario Oficial de Castilla-La "
    "Mancha de la Resolución de 22/07/2026, de la Fundación Asistencial de "
    "Castilla-La Mancha, por la que se aprueba la convocatoria de concesión de "
    "subvenciones destinadas a la adquisición de bienes de inversión y reformas "
    "en los recursos destinados a la atención de personas con daño cerebral "
    "adquirido, personas con enfermedades crónicas en situación d"
)
TITULO_BDNS = (
    "Convocatoria de concesión de subvenciones destinadas a adquisición de "
    "bienes de inversión y reformas en recursos de atención a personas con DCA, "
    "exclusión social y dependencia en C-LM"
)
ORGANISMO_BDNS = "FUNDACIÓN ASISTENCIAL DE CASTILLA-LA MANCHA"


def _entrada(**overrides: Any) -> dict[str, str]:
    base = {
        "url": DISPOSICION_URL,
        "titulo": TITULO_DOCM,
        "organismo": "Consejería de Sanidad",
        "bdns": "900123",
    }
    base.update(overrides)
    return base


class _FakeIndex:
    """Doble del archivo. Cuenta las veces que se le pide el índice."""

    def __init__(self, *dias: tuple[date_cls, list[dict[str, str]]]) -> None:
        self._dias = list(dias)
        self.lecturas = 0

    async def disposiciones(
        self, *, desde: date_cls, hasta: date_cls
    ) -> list[tuple[date_cls, list[dict[str, str]]]]:
        self.lecturas += 1
        return [(f, e) for f, e in self._dias if desde <= f <= hasta]


def _archivo_del_caso(**entrada: Any) -> DOCMArchive:
    return DOCMArchive(_FakeIndex((PUBLICACION, [_entrada(**entrada)])))


@pytest.mark.asyncio
class TestCruzePorCodigoBDNS:
    """El camino bueno: el boletín cita el código del registro, y eso es una
    clave exacta, no un parecido."""

    async def test_el_codigo_une_las_dos_mitades(self) -> None:
        found = await _archivo_del_caso().lookup(
            titulo="cualquier cosa que no se parezca al boletín",
            organismo="Ninguno",
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is not None
        assert found.fecha == PUBLICACION
        assert found.url == DISPOSICION_URL
        assert found.via == "archivo"
        assert "900123" in found.evidencia

    async def test_otro_codigo_no_es_esta_convocatoria(self) -> None:
        found = await _archivo_del_caso().lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="999999",
        )
        # Cae al cruce por texto, que sí la reconoce: el código no la descarta,
        # solo deja de ser el que responde.
        assert found is not None and found.fecha == PUBLICACION

    async def test_si_sale_dos_veces_cuenta_la_primera(self) -> None:
        """La segunda aparición suele ser la ampliación de su propio plazo o una
        corrección de errores, y el plazo cuenta desde la primera."""
        archivo = DOCMArchive(
            _FakeIndex(
                (PUBLICACION, [_entrada()]),
                (date_cls(2026, 8, 5), [_entrada(url="https://docm.jccm.es/x")]),
            )
        )
        found = await archivo.lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is not None and found.fecha == PUBLICACION

    async def test_una_disposicion_sin_codigo_no_responde_por_ninguna(self) -> None:
        found = await _archivo_del_caso(bdns="").lookup(
            titulo="Convocatoria sin ningún parecido con el boletín archivado",
            organismo="Consejería de Otra Cosa",
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is None


@pytest.mark.asyncio
class TestCruzePorTexto:
    """El respaldo, para lo que no trae código. Va estrecho porque una fecha
    equivocada aquí sale en el correo con la misma pinta que una buena."""

    async def test_reconoce_el_caso_de_control(self) -> None:
        found = await _archivo_del_caso(bdns="").lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=ALTA,
        )
        assert found is not None and found.fecha == PUBLICACION

    async def test_el_organismo_tiene_que_estar_entero(self) -> None:
        """La guarda que tira las de diputaciones y ayuntamientos, que publican
        en el BOP: sus palabras sueltas («provincial», «Ciudad Real») sí salen
        en el DOCM, pero el nombre completo no."""
        found = await _archivo_del_caso(bdns="").lookup(
            titulo=TITULO_BDNS,
            organismo="DIPUTACIÓN PROVINCIAL DE CIUDAD REAL",
            today=TODAY,
            alta_bdns=ALTA,
        )
        assert found is None

    async def test_un_titulo_corto_no_da_para_cruzar(self) -> None:
        """Medido: «CONVOCATORIA SUBVENCIONES CONCILIA 2026» puntúa 0,75 contra
        cualquier cosa porque solo tiene cuatro palabras que digan algo."""
        found = await _archivo_del_caso(bdns="").lookup(
            titulo="CONVOCATORIA SUBVENCIONES CONCILIA 2026",
            organismo="Consejería de Sanidad",
            today=TODAY,
            alta_bdns=ALTA,
        )
        assert found is None

    async def test_sin_organismo_no_se_intenta(self) -> None:
        found = await _archivo_del_caso(bdns="").lookup(
            titulo=TITULO_BDNS, organismo=None, today=TODAY, alta_bdns=ALTA
        )
        assert found is None

    async def test_el_solape_del_caso_de_control_pasa_el_liston(self) -> None:
        """Lo que separa las dos poblaciones medidas: el título del registro
        está contenido en el del boletín aunque el boletín lo redacte con otras
        palabras («DCA» → «daño cerebral adquirido») y lo recorte a 500."""
        score = contencion(tokens(TITULO_BDNS), tokens(TITULO_DOCM))
        assert score >= TITULO_MIN_SCORE
        assert contencion(tokens(ORGANISMO_BDNS), tokens(TITULO_DOCM)) >= (
            ORGANISMO_MIN_SCORE
        )


@pytest.mark.asyncio
class TestGuardasDePlausibilidad:
    """Las mismas que aplica `publication.parse_answer` a la búsqueda. Lo que no
    se aceptaría de un modelo tampoco puede colarse por el archivo."""

    async def test_no_puede_ser_anterior_al_alta(self) -> None:
        """Art. 20.8 de la Ley 38/2003: registrar precede a publicar."""
        found = await _archivo_del_caso().lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=date_cls(2026, 8, 1),
            codigo_bdns="900123",
        )
        assert found is None

    async def test_ni_mucho_despues_del_alta(self) -> None:
        """Dos meses después es otra edición de la misma convocatoria."""
        found = await _archivo_del_caso().lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=date_cls(2026, 3, 1),
            codigo_bdns="900123",
        )
        assert found is None

    async def test_ni_del_futuro(self) -> None:
        found = await _archivo_del_caso().lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=date_cls(2026, 7, 27),
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is None

    async def test_un_archivo_vacio_no_inventa_nada(self) -> None:
        found = await DOCMArchive(_FakeIndex()).lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is None


class TestFechaEnLaUrlDelDOCM:
    """Para una disposición del propio boletín no hay nada que cruzar."""

    def test_la_lee_de_la_ruta(self) -> None:
        assert fecha_en_url_docm(DISPOSICION_URL) == PUBLICACION

    def test_otro_host_con_fecha_en_la_ruta_no_cuenta(self) -> None:
        """`date_in_url` encuentra un YYYY/MM/DD en la URL de cualquier
        periódico, y ahí esa fecha no significa lo mismo."""
        assert (
            fecha_en_url_docm("https://prensa.example/2026/07/28/nota.html") is None
        )

    def test_una_url_del_registro_no_lleva_fecha(self) -> None:
        assert (
            fecha_en_url_docm(
                "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/900123"
            )
            is None
        )


@pytest.mark.asyncio
class TestIndiceEnMemoria:
    async def test_el_indice_se_lee_una_vez_por_pasada(self) -> None:
        """Son 180 días de sumarios: leerlos y parsearlos por convocatoria
        serían 180 aperturas de la base cada vez."""
        index = _FakeIndex((PUBLICACION, [_entrada()]))
        archivo = DOCMArchive(index)
        for _ in range(3):
            await archivo.lookup(
                titulo=TITULO_BDNS,
                organismo=ORGANISMO_BDNS,
                today=TODAY,
                alta_bdns=ALTA,
                codigo_bdns="900123",
            )
        assert index.lecturas == 1


@pytest.mark.asyncio
class TestContraElRepoDeVerdad:
    """El repo real implementa el protocolo que espera el archivo."""

    async def test_de_punta_a_punta_sobre_sqlite(self, tmp_path: Path) -> None:
        db = tmp_path / "store.db"
        await init_db(db)
        repo = DOCMSumarioRepo(db)
        await repo.save(
            fecha=PUBLICACION,
            numero="142",
            url="https://docm.jccm.es/docm/cambiarBoletin.do?fecha=20260728",
            entries=[_entrada(), _entrada(url="https://docm.jccm.es/otra", bdns="1")],
        )
        found = await DOCMArchive(repo).lookup(
            titulo=TITULO_BDNS,
            organismo=ORGANISMO_BDNS,
            today=TODAY,
            alta_bdns=ALTA,
            codigo_bdns="900123",
        )
        assert found is not None
        assert found.fecha == PUBLICACION
        assert found.url == DISPOSICION_URL

    async def test_solo_devuelve_los_dias_del_tramo(self, tmp_path: Path) -> None:
        db = tmp_path / "store.db"
        await init_db(db)
        repo = DOCMSumarioRepo(db)
        for fecha in (date_cls(2026, 7, 27), PUBLICACION, date_cls(2026, 7, 29)):
            await repo.save(fecha=fecha, numero="x", url="u", entries=[_entrada()])
        tramo = await repo.disposiciones(desde=PUBLICACION, hasta=PUBLICACION)
        assert [f for f, _ in tramo] == [PUBLICACION]


def _opp_900123() -> Opportunity:
    """La convocatoria del caso de control, tal y como llega del registro."""
    return Opportunity(
        fingerprint="fp-900123",
        source="bdns",
        url="https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/900123",
        title=TITULO_BDNS,
        organism=ORGANISMO_BDNS,
        detected_at=datetime(2026, 8, 12, tzinfo=UTC),
        raw_text=f"Convocatoria\n\n{TEXT_FIN}",
        registry={
            "codigo_bdns": "900123",
            "fecha_fin": None,
            "fecha_recepcion": ALTA.isoformat(),
            "text_fin": TEXT_FIN,
        },
    )


class _SearchQueNoSeUsa:
    """Si el archivo responde, la búsqueda no se llega a llamar. Si se llama,
    revienta y el test lo dice."""

    model = "no-deberia-usarse"

    async def search(self, **kwargs: Any) -> Any:
        raise AssertionError("se ha gastado una búsqueda teniendo el archivo")


@pytest.mark.asyncio
class TestEnElResolutor:
    """Lo que pedía el encargo: determinista y gratis antes que probabilístico
    y con cuota."""

    async def _resolver(self, opp: Opportunity, **kwargs: Any) -> Any:
        import httpx

        async with httpx.AsyncClient() as client:
            return await resolver.resolve_online(
                opp,
                today=TODAY,
                client=client,
                db_path=Path("no-usada.db"),
                convocatorias_dir=Path("no-usado"),
                allow_llm=False,
                **kwargs,
            )

    async def test_el_archivo_corrige_la_fecha_sesgada_por_el_alta(self) -> None:
        """El caso de control entero: 12/08 (contado desde el alta) → 18/08."""
        sin_archivo = resolver.resolve_offline(_opp_900123(), today=TODAY)
        assert sin_archivo.fecha == date_cls(2026, 8, 12)

        resuelto = await self._resolver(
            _opp_900123(), publication_archive=_archivo_del_caso()
        )
        assert resuelto.fecha == date_cls(2026, 8, 18)
        assert resuelto.origen == "registro_texto"
        assert resuelto.calculada

    async def test_no_se_gasta_la_busqueda_si_el_archivo_contesta(self) -> None:
        resuelto = await self._resolver(
            _opp_900123(),
            publication_archive=_archivo_del_caso(),
            publication_search=_SearchQueNoSeUsa(),
        )
        assert resuelto.fecha == date_cls(2026, 8, 18)

    async def test_la_evidencia_dice_que_sale_del_sumario_archivado(self) -> None:
        """Quien recibe el correo tiene que poder distinguir esta fecha de una
        que ha encontrado una búsqueda en internet, sin abrir nada."""
        resuelto = await self._resolver(
            _opp_900123(), publication_archive=_archivo_del_caso()
        )
        assert "sumario archivado" in resuelto.evidencia
        assert DISPOSICION_URL in resuelto.evidencia

    async def test_sin_archivo_util_se_queda_como_estaba(self) -> None:
        """Una instalación sin backfill no cambia de comportamiento."""
        resuelto = await self._resolver(
            _opp_900123(), publication_archive=DOCMArchive(_FakeIndex())
        )
        assert resuelto.fecha == date_cls(2026, 8, 12)

    async def test_un_archivo_roto_no_deja_sin_plazo_a_nadie(self) -> None:
        """El fallo que se coló al cablearlo: la excepción del archivo subía
        entera por `resolve_online` y dejaba la convocatoria en `desconocido`.
        Es un dato de conveniencia; no puede tumbar lo que se resuelve sin él."""

        class _ArchivoRoto:
            async def lookup(self, **kwargs: Any) -> Any:
                raise RuntimeError("no such table: docm_sumario")

        resuelto = await self._resolver(
            _opp_900123(), publication_archive=_ArchivoRoto()
        )
        assert resuelto.fecha == date_cls(2026, 8, 12)

    async def test_las_consultas_al_archivo_se_cuentan_aparte(
        self, tmp_path: Path
    ) -> None:
        """No salen a internet ni gastan cuota: mezclarlas con las búsquedas
        escondería justo el efecto que se buscaba."""
        from grant_radar.config.settings import Settings

        settings = Settings(db_path=tmp_path / "x.db", convocatorias_dir=tmp_path)
        _, stats = await resolver.resolve_deadlines(
            [_opp_900123()],
            settings=settings,
            today=TODAY,
            publication_archive=_archivo_del_caso(),
        )
        assert stats.publicaciones_en_archivo == 1
        assert stats.publicaciones_encontradas == 1
        assert stats.publicaciones_buscadas == 0
