"""Tests del diff engine de convocatorias."""

from datetime import date

from grant_radar.diff_engine.change_summary import summarize_changes
from grant_radar.diff_engine.pdf_diff import diff_texts


class TestDiffTexts:
    def test_added_blocks(self) -> None:
        old = "Bloque uno con suficiente contenido para no ser filtrado."
        new = (
            "Bloque uno con suficiente contenido para no ser filtrado.\n\n"
            "Bloque nuevo añadido en la nueva versión con suficiente texto."
        )
        d = diff_texts(old, new)
        assert d.n_added_blocks == 1

    def test_removed_blocks(self) -> None:
        old = (
            "Bloque uno con suficiente contenido para no ser filtrado.\n\n"
            "Bloque a eliminar con suficiente texto para superar el filtro."
        )
        new = "Bloque uno con suficiente contenido para no ser filtrado."
        d = diff_texts(old, new)
        assert d.n_removed_blocks == 1

    def test_no_changes(self) -> None:
        text = "Bloque idéntico con contenido suficiente para no ser descartado."
        d = diff_texts(text, text)
        assert d.n_added_blocks == 0
        assert d.n_removed_blocks == 0


class TestSummarizeChanges:
    def test_amount_change_detected(self) -> None:
        old = "El importe total de la subvención asciende a 50.000 € por proyecto."
        new = "El importe total de la subvención asciende a 75.000 € por proyecto."
        diff = summarize_changes(old, new)
        assert diff.amount_changed == (50000, 75000)
        assert "↑" in diff.summary_human

    def test_amount_decrease(self) -> None:
        old = "Importe total: 100.000 EUR."
        new = "Importe total: 60.000 EUR."
        diff = summarize_changes(old, new)
        assert diff.amount_changed == (100000, 60000)
        assert "↓" in diff.summary_human

    def test_deadline_change(self) -> None:
        old = "El plazo de presentación finaliza hasta el 15 de mayo de 2024."
        new = "El plazo de presentación finaliza hasta el 30 de junio de 2025."
        diff = summarize_changes(old, new)
        assert diff.deadline_changed is not None
        old_d, new_d = diff.deadline_changed
        assert old_d == date(2024, 5, 15)
        assert new_d == date(2025, 6, 30)

    def test_new_requirement_detected(self) -> None:
        old = (
            "Las entidades beneficiarias deberán cumplir los siguientes requisitos básicos.\n\n"
            "El plazo se inicia el día siguiente a la publicación en el BOE."
        )
        new = (
            "Las entidades beneficiarias deberán cumplir los siguientes requisitos básicos.\n\n"
            "Nuevo requisito: las entidades deberán acreditar experiencia previa de tres años en el sector.\n\n"
            "El plazo se inicia el día siguiente a la publicación en el BOE."
        )
        diff = summarize_changes(old, new)
        assert diff.new_requirements
        assert any("experiencia previa" in r for r in diff.new_requirements)

    def test_no_changes_returns_clean_summary(self) -> None:
        text = (
            "Convocatoria con importe 50.000 €. "
            "Plazo hasta el 15 de mayo de 2025. "
            "Requisitos estándar de la entidad solicitante."
        )
        diff = summarize_changes(text, text)
        assert diff.amount_changed is None
        assert diff.deadline_changed is None
        assert not diff.has_changes
        assert "Sin cambios" in diff.summary_human

    def test_has_changes_flag(self) -> None:
        old = "Importe total: 50.000 €."
        new = "Importe total: 75.000 €."
        diff = summarize_changes(old, new)
        assert diff.has_changes is True
