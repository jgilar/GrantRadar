"""Descarga del documento de la convocatoria y salud de la caché de PDFs.

La primera pasada en producción se bajó las BASES REGULADORAS de ocho
convocatorias y no sacó ni una fecha, porque las bases por definición no fijan
plazo: remiten a la convocatoria. Quién elige el documento es
`deadline.resolver`; lo que se prueba aquí es que el extractor no ensucie la
caché por el camino.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.extractor import (
    _looks_like_pdf,
    _looks_like_pdf_url,
    extract_convocatoria_pdf,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo


class TestReconocimientoDePdf:
    def test_manda_la_cabecera_del_fichero_no_el_content_type(self) -> None:
        """Los servidores públicos mienten en las dos direcciones: BDNS sirve sus
        PDF como `application/octet-stream`, y más de una sede devuelve un HTML
        de error con `content-type: application/pdf`."""
        assert _looks_like_pdf(b"%PDF-1.5\n%\xe2\xe3")
        assert not _looks_like_pdf(b"<!DOCTYPE html><html>")
        assert not _looks_like_pdf(b"")

    def test_reconoce_el_endpoint_de_documentos_de_bdns(self) -> None:
        """No acaba en `.pdf` —el nombre del fichero va en la cabecera— pero
        sirve el PDF directo, así que no hace falta sondearlo antes."""
        assert _looks_like_pdf_url(
            "https://www.infosubvenciones.es/bdnstrans/api/convocatorias/"
            "documentos?idDocumento=1498372"
        )
        assert _looks_like_pdf_url("https://x.es/bases.pdf")
        assert not _looks_like_pdf_url("https://x.es/ficha")


@pytest.fixture
async def opp_persistida(tmp_path: Path) -> tuple[Opportunity, Path]:
    db = tmp_path / "store.db"
    await init_db(db)
    opp = Opportunity(
        fingerprint="fp", source="bdns",
        url="https://ejemplo.es/convocatoria",
        title="Convocatoria de prueba", detected_at=datetime.now(UTC),
    )
    opp.id, _ = await OpportunityRepo(db).upsert(opp)
    return opp, db


class TestCachePdf:
    async def test_no_guarda_html_como_pdf(
        self, opp_persistida: tuple[Opportunity, Path], tmp_path: Path
    ) -> None:
        """Sin esta guarda quedaba un `<sha256>.pdf` que era HTML. Como la caché
        va por hash y no caduca, se quedaba para siempre: pypdf avisaba con
        «invalid pdf header: b'<!DOC'» en cada pasada y el texto salía vacío.
        """
        opp, db = opp_persistida
        convocatorias = tmp_path / "conv"
        with respx.mock:
            respx.get("https://ejemplo.es/bases.pdf").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/pdf"},
                    content=b"<!DOCTYPE html><html>error</html>",
                )
            )
            async with httpx.AsyncClient() as client:
                result = await extract_convocatoria_pdf(
                    opp, db_path=db, convocatorias_dir=convocatorias,
                    client=client, source_urls=["https://ejemplo.es/bases.pdf"],
                )

        assert result.error is not None
        assert "no es un PDF" in result.error
        # Lo importante: no se ha escrito nada, así que la próxima pasada
        # reintenta en vez de releer basura.
        assert list(convocatorias.glob("*.pdf")) == []

    async def test_no_pide_los_valores_del_registro_que_no_son_url(
        self, opp_persistida: tuple[Opportunity, Path], tmp_path: Path
    ) -> None:
        """«DOCM» es el nombre del diario, no una dirección. Antes se pedía tal
        cual y el cliente lo rechazaba por no llevar esquema."""
        opp, db = opp_persistida
        with respx.mock(assert_all_called=False) as mock:
            ficha = mock.get("https://ejemplo.es/convocatoria").mock(
                return_value=httpx.Response(
                    200, headers={"content-type": "text/html"}, content=b"<html></html>"
                )
            )
            async with httpx.AsyncClient() as client:
                await extract_convocatoria_pdf(
                    opp, db_path=db, convocatorias_dir=tmp_path / "conv",
                    client=client, source_urls=["DOCM", "No procede"],
                )
            # Se comprueba DENTRO del contexto: respx limpia `calls` al salir.
            # Solo se ha pedido la ficha; los dos valores basura ni se intentaron.
            assert ficha.called
            assert len(mock.calls) == 1
