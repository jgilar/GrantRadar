"""Tests de markers + helpers del starter."""

from grant_radar.starter.markers import (
    build_diff_summary_block,
    build_header_block,
    copilot_redact,
    pendiente,
    revisar,
)


class TestMarkerText:
    def test_copilot_text_format(self) -> None:
        m = copilot_redact("nuevo importe", section="presupuesto")
        assert m.text.startswith("[COPILOT:")
        assert "nuevo importe" in m.text
        assert m.section == "presupuesto"

    def test_revisar_text(self) -> None:
        m = revisar("dato concreto requiere actualización")
        assert m.text.startswith("[REVISAR:")
        assert "dato concreto" in m.text

    def test_pendiente_text(self) -> None:
        m = pendiente("importe 2026")
        assert m.text == "[PENDIENTE: importe 2026]"


class TestHeaderBlock:
    def test_includes_title_and_organism(self) -> None:
        lines = build_header_block(
            "Convocatoria IRPF 2026",
            organism="MINISTERIO DE DERECHOS SOCIALES",
            deadline="2026-05-15",
            amount_eur=35000,
            mode="from_previous_exact",
            base_label="Memoria 2024 (id=42)",
        )
        joined = "\n".join(lines)
        assert "IRPF 2026" in joined
        assert "MINISTERIO DE DERECHOS SOCIALES" in joined
        assert "35.000€" in joined
        assert "2026-05-15" in joined
        assert "Memoria 2024" in joined
        assert "Instrucciones" in joined

    def test_omits_optional_fields(self) -> None:
        lines = build_header_block(
            "Convocatoria",
            organism=None,
            deadline=None,
            amount_eur=None,
            mode="from_outline",
        )
        joined = "\n".join(lines)
        assert "Importe" not in joined
        assert "Plazo" not in joined


class TestDiffBlock:
    def test_includes_summary(self) -> None:
        lines = build_diff_summary_block("Importe ↑ 50.000€ → 75.000€")
        assert any("50.000" in line for line in lines)
        assert any("Cambios detectados" in line for line in lines)
