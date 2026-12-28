"""Tests de los parsers PDF/DOCX/ODT."""

from pathlib import Path

import pytest

from grant_radar.corpus.parsers import (
    SUPPORTED_EXTENSIONS,
    file_sha256,
    parse_document,
)


class TestParseDocx:
    def test_parses_text(self, memoria_docx: Path) -> None:
        parsed = parse_document(memoria_docx)
        assert parsed.mime_type == "docx"
        assert "infancia" in parsed.raw_text.lower()
        assert "presupuesto" in parsed.raw_text.lower()

    def test_detects_headings(self, memoria_docx: Path) -> None:
        parsed = parse_document(memoria_docx)
        headings = [p.text for p in parsed.paragraphs if p.is_heading]
        assert "Datos de la entidad" in headings
        assert "Misión y visión" in headings
        assert "Presupuesto del proyecto" in headings

    def test_title_is_first_heading(self, memoria_docx: Path) -> None:
        parsed = parse_document(memoria_docx)
        assert parsed.title == "Datos de la entidad"

    def test_file_hash_deterministic(self, memoria_docx: Path) -> None:
        h1 = file_sha256(memoria_docx)
        h2 = file_sha256(memoria_docx)
        assert h1 == h2
        assert len(h1) == 64


def test_unsupported_extension_raises(tmp_path: Path) -> None:
    fake = tmp_path / "fichero.txt"
    fake.write_text("hola")
    with pytest.raises(ValueError, match="no soportada"):
        parse_document(fake)


def test_supported_extensions_set() -> None:
    assert "pdf" in SUPPORTED_EXTENSIONS
    assert "docx" in SUPPORTED_EXTENSIONS
    assert "odt" in SUPPORTED_EXTENSIONS
