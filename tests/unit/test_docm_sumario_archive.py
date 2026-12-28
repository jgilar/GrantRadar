"""Tests del archivo del sumario DOCM y de la config de watchers (hallazgos 8 y 9).

Sin red: el repo es SQLite en tmp_path y los watchers se leen del YAML.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from grant_radar.config.settings import load_watchers
from grant_radar.crawler.watchers import load_watcher_entries
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import DOCMSumarioRepo

ENTRIES = [
    {
        "url": "https://docm.jccm.es/docm/descargarArchivo.do?ruta=2026/07/28/pdf/2026_5123.pdf&tipo=rutaDocm",
        "titulo": "Ayudas y Subvenciones. Resolución de la Fundación Asistencial",
        "organismo": "Consejería de Sanidad",
    },
    {
        "url": "https://docm.jccm.es/docm/descargarArchivo.do?ruta=2026/07/28/pdf/2026_5659.pdf&tipo=rutaDocm",
        "titulo": "Personal. Resolución de nombramiento",
        "organismo": "Consejería de Hacienda",
    },
]


@pytest.fixture
async def repo(tmp_path: Path) -> DOCMSumarioRepo:
    db = tmp_path / "store.db"
    await init_db(db)
    return DOCMSumarioRepo(db)


@pytest.mark.asyncio
class TestDOCMSumarioRepo:
    async def test_guarda_y_recupera(self, repo: DOCMSumarioRepo) -> None:
        await repo.save(
            fecha=date(2026, 7, 28),
            numero="142",
            url="https://docm.jccm.es/docm/cambiarBoletin.do?fecha=20260728",
            entries=ENTRIES,
        )
        fila = await repo.get(date(2026, 7, 28))
        assert fila is not None
        assert fila["numero"] == "142"
        assert fila["n_disposiciones"] == 2
        assert fila["disposiciones"][0]["organismo"] == "Consejería de Sanidad"

    async def test_dia_no_archivado_es_none(self, repo: DOCMSumarioRepo) -> None:
        assert await repo.get(date(2026, 7, 27)) is None

    async def test_re_descarga_actualiza_sin_duplicar(
        self, repo: DOCMSumarioRepo
    ) -> None:
        for numero in ("142", "142-bis"):
            await repo.save(
                fecha=date(2026, 7, 28), numero=numero, url="u", entries=ENTRIES
            )
        assert await repo.fechas_archivadas() == [date(2026, 7, 28)]
        fila = await repo.get(date(2026, 7, 28))
        assert fila is not None and fila["numero"] == "142-bis"

    async def test_find_publication_date(self, repo: DOCMSumarioRepo) -> None:
        """La pregunta que hoy cuesta una búsqueda LLM, respondida de la BD."""
        await repo.save(
            fecha=date(2026, 7, 28), numero="142", url="u", entries=ENTRIES
        )
        encontrada = await repo.find_publication_date(
            "ruta=2026/07/28/pdf/2026_5123.pdf"
        )
        assert encontrada == date(2026, 7, 28)

    async def test_find_publication_date_desconocida(
        self, repo: DOCMSumarioRepo
    ) -> None:
        await repo.save(
            fecha=date(2026, 7, 28), numero="142", url="u", entries=ENTRIES
        )
        assert await repo.find_publication_date("ruta=2020/01/01/pdf/x.pdf") is None

    async def test_purga_lo_mas_viejo_que_la_retencion(
        self, repo: DOCMSumarioRepo
    ) -> None:
        hoy = date(2026, 7, 28)
        viejo = hoy - timedelta(days=DOCMSumarioRepo.RETENTION_DAYS + 1)
        dentro = hoy - timedelta(days=DOCMSumarioRepo.RETENTION_DAYS - 1)
        for f in (viejo, dentro):
            await repo.save(fecha=f, numero="x", url="u", entries=[])
        await repo.save(fecha=hoy, numero="142", url="u", entries=ENTRIES)

        archivadas = await repo.fechas_archivadas()
        assert viejo not in archivadas
        assert dentro in archivadas
        assert hoy in archivadas


class TestWatchersConfig:
    """Hallazgo 9: MAPFRE no tenía watcher y tres siguen bloqueados por WAF."""

    def test_mapfre_vigilado_y_apuntando_al_indice(self) -> None:
        entries = {e.key: e for e in load_watcher_entries(load_watchers())}
        mapfre = entries["fundacion-mapfre"]
        assert mapfre.enabled is True
        # Al ÍNDICE, no a una convocatoria concreta: el índice lista las dos,
        # así que una edición nueva mueve el hash.
        assert mapfre.url.rstrip("/").endswith("/premios-ayudas/convocatorias")

    @pytest.mark.parametrize(
        "key",
        ["caixa-social", "fundacion-mutua-madrilena", "leroy-merlin-social"],
    )
    def test_los_bloqueados_por_waf_siguen_apagados(self, key: str) -> None:
        """Re-verificado el 13/08/2026: los tres siguen dando 403 con el UA del
        proyecto. No se falsea el cliente para saltar un WAF, así que se quedan
        deshabilitados — y eso se afirma aquí para que nadie los reactive sin
        volver a comprobarlo."""
        entries = {e.key: e for e in load_watcher_entries(load_watchers())}
        assert entries[key].enabled is False

    def test_load_watcher_entries_solo_devuelve_los_habilitados_al_crawler(
        self,
    ) -> None:
        """`load_watcher_entries` los devuelve todos; el filtro lo hace el
        crawler. Se fija aquí porque el test de arriba depende de ello."""
        keys = {e.key for e in load_watcher_entries(load_watchers())}
        assert "caixa-social" in keys
