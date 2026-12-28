"""Tests de extracción heurística de metadata."""

from grant_radar.corpus.metadata import (
    extract_amount,
    extract_metadata,
    extract_organism,
    extract_year,
)


class TestExtractYear:
    def test_from_filename(self) -> None:
        assert extract_year("texto irrelevante", filename="memoria_2024_infancia.docx") == 2024

    def test_from_text_picks_most_recent(self) -> None:
        text = "Datos del 2019 y comparativa con 2023 y 2024."
        assert extract_year(text) == 2024

    def test_returns_none_when_no_year(self) -> None:
        assert extract_year("sin fechas aquí") is None


class TestExtractAmount:
    def test_eur_with_dot(self) -> None:
        assert extract_amount("La subvención solicitada es 35.000 €") == 35000

    def test_eur_with_comma_decimals(self) -> None:
        assert extract_amount("Importe: 12.345,67 EUR") == 12345

    def test_picks_max(self) -> None:
        text = "Inicial 5.000 €. Total 80.000 €. Cofinanciación 15.000 euros."
        assert extract_amount(text) == 80000

    def test_returns_none_when_no_amount(self) -> None:
        assert extract_amount("sin importes mencionados") is None


class TestExtractOrganism:
    def test_known_organism(self) -> None:
        assert extract_organism("Convocada por el Ministerio de Derechos Sociales") is not None

    def test_unknown_returns_none(self) -> None:
        assert extract_organism("Convocada por una entidad anónima") is None


class TestExtractMetadata:
    def test_full_extract(self) -> None:
        text = "Memoria 2024 del Ministerio. Subvención solicitada: 35.000 €."
        meta = extract_metadata(text, filename="proyecto_2024.docx")
        assert meta.year == 2024
        assert meta.amount_eur == 35000
        assert meta.organism is not None
