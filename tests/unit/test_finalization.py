"""Tests del módulo finalization (M8 sesión 3): ratio + outcome detection."""

from __future__ import annotations

from pathlib import Path

import pytest

from grant_radar.drafter.finalization import (
    _best_similarity,
    _docx_plain_text,
    _extract_revision_pairs,
    _ratio_to_outcome,
)
from grant_radar.drafter.section_editor import SectionEdit
from grant_radar.drafter.track_changes import apply_track_changes


def _build_test_docx(path: Path) -> None:
    """DOCX trivial con 2 secciones + texto identificable."""
    from docx import Document
    doc = Document()
    doc.add_heading("Presupuesto", level=1)
    doc.add_paragraph("El proyecto tiene un presupuesto de 100.000 euros.")
    doc.add_paragraph("Las partidas son: personal, material y dietas.")
    doc.add_heading("Objetivos", level=1)
    doc.add_paragraph("Atender a 200 menores en situación de vulnerabilidad.")
    doc.save(str(path))


@pytest.fixture
def borrador_with_changes(tmp_path: Path) -> Path:
    """Construye un borrador con 2 propuestas Track Changes."""
    base = tmp_path / "base.docx"
    _build_test_docx(base)
    output = tmp_path / "borrador.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[
                ("100.000 euros", "150.000 euros"),
            ],
        ),
        SectionEdit(
            section_label="objetivos",
            section_title="Objetivos",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[("200 menores", "300 menores")],
        ),
    ]
    apply_track_changes(base, edits, output)
    return output


class TestExtractRevisionPairs:
    def test_extracts_all_pairs(self, borrador_with_changes: Path) -> None:
        pairs = _extract_revision_pairs(borrador_with_changes)
        assert len(pairs) == 2
        # Cada par tiene ins y del con texto razonable
        for p in pairs:
            assert p.inserted_text
            assert p.deleted_text
            assert p.rev_id_del == p.rev_id_ins + 1


class TestBestSimilarity:
    def test_identical_text_yields_1(self) -> None:
        text = "El presupuesto del proyecto es de 100.000 euros para programas de infancia."
        assert _best_similarity(text, text) == pytest.approx(1.0, abs=0.05)

    def test_completely_different_yields_low(self) -> None:
        # Frase corta NO está en el texto destino — no hay overlap
        proposed = "Quantum mechanics applied to financial derivatives valuation."
        finalized = "El presupuesto del proyecto es de 100.000 euros para programas de infancia."
        ratio = _best_similarity(proposed, finalized)
        assert ratio < 0.4

    def test_partial_match_high(self) -> None:
        proposed = "El presupuesto del proyecto es de 100.000 euros para programas de infancia."
        finalized = "El presupuesto del proyecto es de 150.000 euros para programas de infancia."
        # Cambio de un número → ratio alto pero <1.0
        ratio = _best_similarity(proposed, finalized)
        assert 0.85 < ratio < 1.0

    def test_empty_proposed_is_zero(self) -> None:
        assert _best_similarity("", "cualquier texto") == 0.0


class TestRatioToOutcome:
    @pytest.mark.parametrize(
        "ratio,expected",
        [
            (1.0, "accepted"),
            (0.85, "accepted"),
            (0.84, "modified"),
            (0.40, "modified"),
            (0.39, "rejected"),
            (0.01, "rejected"),
            (0.0, "rejected_clean"),
        ],
    )
    def test_thresholds(self, ratio: float, expected: str) -> None:
        assert _ratio_to_outcome(ratio) == expected


class TestDocxPlainText:
    def test_extracts_visible_text(self, tmp_path: Path) -> None:
        p = tmp_path / "test.docx"
        _build_test_docx(p)
        text = _docx_plain_text(p)
        assert "Presupuesto" in text
        assert "100.000 euros" in text
        assert "200 menores" in text
