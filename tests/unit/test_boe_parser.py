"""Tests del parser de sumario BOE."""

from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grant_radar.crawler.boe import BOECrawler, parse_sumario

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "boe_sample.xml"


@pytest.fixture
def xml_bytes() -> bytes:
    return FIXTURE.read_bytes()


KEYWORDS = ["subvención", "subvenciones", "ayudas", "convocatoria"]


class TestParseSumario:
    def test_filters_by_keyword(self, xml_bytes: bytes) -> None:
        # El item BOE-A-2026-1236 (seguridad alimentaria) NO matchea las keywords.
        opps = parse_sumario(xml_bytes, keywords=KEYWORDS)
        titles = [o.title for o in opps]
        assert any("infancia" in t.lower() for t in titles)
        assert any("cooperación internacional" in t.lower() for t in titles)
        assert any("juveniles" in t.lower() for t in titles)
        assert not any("seguridad alimentaria" in t.lower() for t in titles)

    def test_extracts_organism(self, xml_bytes: bytes) -> None:
        opps = parse_sumario(xml_bytes, keywords=KEYWORDS)
        organisms = {o.organism for o in opps}
        assert "MINISTERIO DE DERECHOS SOCIALES, CONSUMO Y AGENDA 2030" in organisms
        assert "COMUNIDAD AUTONOMA DE ANDALUCIA" in organisms

    def test_url_present(self, xml_bytes: bytes) -> None:
        opps = parse_sumario(xml_bytes, keywords=KEYWORDS)
        for o in opps:
            assert o.url.startswith("https://www.boe.es")

    def test_section_filter(self, xml_bytes: bytes) -> None:
        # Solo sección 3 (III): descarta el item de la 5 (V).
        opps_iii = parse_sumario(xml_bytes, keywords=KEYWORDS, sections=["3"])
        assert all("juveniles" not in o.title.lower() for o in opps_iii)
        # Solo sección 5 (V): solo el item juveniles.
        opps_v = parse_sumario(xml_bytes, keywords=KEYWORDS, sections=["5"])
        assert len(opps_v) == 1
        assert "juveniles" in opps_v[0].title.lower()

    def test_fingerprints_unique(self, xml_bytes: bytes) -> None:
        opps = parse_sumario(xml_bytes, keywords=KEYWORDS)
        fps = [o.fingerprint for o in opps]
        assert len(fps) == len(set(fps))

    def test_source_is_boe(self, xml_bytes: bytes) -> None:
        opps = parse_sumario(xml_bytes, keywords=KEYWORDS)
        assert all(o.source == "boe" for o in opps)

    def test_empty_xml_returns_empty(self) -> None:
        empty = b'<?xml version="1.0"?><sumario></sumario>'
        assert parse_sumario(empty, keywords=KEYWORDS) == []


@pytest.mark.asyncio
class TestBOECrawler404Handling:
    async def test_404_returns_empty_list(self) -> None:
        """Domingos/festivos: BOE no publica → 404. No debe crashear."""
        crawler = BOECrawler(
            keywords=KEYWORDS,
            target_date=date(2026, 4, 26),  # un domingo
        )
        # Mock httpx para devolver 404
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=404,
                request=httpx.Request("GET", "https://boe.es/x"),
            )
            result = await crawler.discover()
        assert result == []

    async def test_500_still_raises(self) -> None:
        """500 sí debe propagar — es error operativo, no comportamiento normal."""
        crawler = BOECrawler(keywords=KEYWORDS, target_date=date(2026, 4, 25))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=500,
                request=httpx.Request("GET", "https://boe.es/x"),
            )
            with pytest.raises(httpx.HTTPStatusError):
                await crawler.discover()
