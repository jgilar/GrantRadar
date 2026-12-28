"""Tests del section_editor (M8): construcción de prompts + parsing del output LLM."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.diff_engine.change_summary import ConvocatoriaDiff
from grant_radar.drafter.section_editor import (
    SectionEditor,
    _build_user_prompt,
    _format_diff_for_prompt,
    _parse_llm_response,
)
from grant_radar.llm.ollama_client import (
    ChatResponse,
    OllamaClient,
    OllamaError,
)


@pytest.fixture
def opp() -> Opportunity:
    return Opportunity(
        fingerprint="fp",
        source="boe",
        url="https://x",
        title="Convocatoria infancia 2026",
        organism="Ministerio de Derechos Sociales",
        amount_eur=150_000,
        raw_text="",
        detected_at=datetime.now(UTC),
    )


@pytest.fixture
def diff_with_changes() -> ConvocatoriaDiff:
    return ConvocatoriaDiff(
        amount_changed=(100_000, 150_000),
        new_requirements=["Certificado de transparencia"],
        summary_human="Importe sube; nuevo requisito de transparencia.",
        n_added_blocks=1,
    )


@pytest.fixture
def diff_empty() -> ConvocatoriaDiff:
    return ConvocatoriaDiff()


@pytest.fixture
def ollama_mock() -> OllamaClient:
    client = OllamaClient()
    client.chat = AsyncMock()  # type: ignore[method-assign]
    return client


class TestParseLlmResponse:
    def test_keep_as_is_exact(self) -> None:
        action, proposed, pairs, _ = _parse_llm_response("KEEP_AS_IS", "original")
        assert action == "keep"
        assert proposed is None
        assert pairs == []

    def test_keep_as_is_lowercase_with_dot(self) -> None:
        action, _, _, _ = _parse_llm_response("keep_as_is.", "original")
        assert action == "keep"

    def test_keep_as_is_with_spaces(self) -> None:
        action, _, _, _ = _parse_llm_response("Keep As Is", "original")
        assert action == "keep"

    def test_old_new_pair_valid(self) -> None:
        original = "El presupuesto total es de 100.000 euros."
        raw = "[OLD]100.000 euros[/OLD][NEW]150.000 euros[/NEW]"
        action, proposed, pairs, _ = _parse_llm_response(raw, original)
        assert action == "replace"
        assert pairs == [("100.000 euros", "150.000 euros")]
        assert proposed == raw

    def test_multiple_pairs(self) -> None:
        original = "Plazo: 30 sept. Importe: 100.000."
        raw = (
            "[OLD]30 sept[/OLD][NEW]15 oct[/NEW]\n"
            "[OLD]100.000[/OLD][NEW]150.000[/NEW]"
        )
        action, _, pairs, _ = _parse_llm_response(raw, original)
        assert action == "replace"
        assert len(pairs) == 2

    def test_old_does_not_match_original_marked_error(self) -> None:
        """Si el LLM devuelve un OLD que no aparece en el original, lo marcamos
        como error para no aplicar cambios fantasma."""
        original = "Texto sobre infancia."
        raw = "[OLD]TextoInventado[/OLD][NEW]Otro[/NEW]"
        action, _, _, reason = _parse_llm_response(raw, original)
        assert action == "error"
        assert "ninguno encaja" in reason

    def test_partial_match_keeps_valid_pairs(self) -> None:
        """Si una pareja matchea y otra no, conservamos la válida."""
        original = "Importe 100.000 euros."
        raw = (
            "[OLD]100.000 euros[/OLD][NEW]150.000 euros[/NEW]\n"
            "[OLD]NoExiste[/OLD][NEW]Y[/NEW]"
        )
        action, _, pairs, _ = _parse_llm_response(raw, original)
        assert action == "replace"
        assert pairs == [("100.000 euros", "150.000 euros")]

    def test_empty_response_is_error(self) -> None:
        action, _, _, reason = _parse_llm_response("", "x")
        assert action == "error"
        assert "vacía" in reason.lower()

    def test_text_without_marks_is_error(self) -> None:
        """LLM ignora el formato y devuelve texto libre — conservadurismo."""
        action, _, _, reason = _parse_llm_response(
            "Esta es una nueva versión de la sección, mucho mejor.",
            "original",
        )
        assert action == "error"
        assert "sin formato" in reason.lower()

    def test_whitespace_normalization_in_match(self) -> None:
        """Comparación tolerante a saltos de línea y espacios extra."""
        original = "El programa  tiene\n\nun presupuesto de  100.000 euros."
        raw = "[OLD]presupuesto de 100.000 euros[/OLD][NEW]presupuesto de 150.000 euros[/NEW]"
        action, _, pairs, _ = _parse_llm_response(raw, original)
        assert action == "replace"
        assert len(pairs) == 1


class TestFormatDiff:
    def test_empty_diff(self, diff_empty: ConvocatoriaDiff) -> None:
        text = _format_diff_for_prompt(diff_empty)
        assert "No hay cambios" in text

    def test_diff_with_amount_change(self, diff_with_changes: ConvocatoriaDiff) -> None:
        text = _format_diff_for_prompt(diff_with_changes)
        assert "100000€ → 150000€" in text or "100000" in text
        assert "transparencia" in text


class TestBuildUserPrompt:
    def test_includes_section_text_and_opp_metadata(
        self, opp: Opportunity, diff_with_changes: ConvocatoriaDiff
    ) -> None:
        prompt = _build_user_prompt(
            "presupuesto",
            "Presupuesto del proyecto",
            "El proyecto tiene presupuesto de 100.000 euros.",
            diff_with_changes,
            opp,
        )
        assert "presupuesto" in prompt
        assert "100.000 euros" in prompt
        assert "Convocatoria infancia 2026" in prompt
        assert "Ministerio de Derechos Sociales" in prompt
        assert "150000" in prompt or "150.000" in prompt or "Importe" in prompt


@pytest.mark.asyncio
class TestSectionEditorPropose:
    async def test_empty_section_keeps(self, ollama_mock, opp, diff_with_changes) -> None:
        editor = SectionEditor(ollama_mock)
        edit = await editor.propose("entidad", "Entidad", "", diff_with_changes, opp)
        assert edit.action == "keep"
        ollama_mock.chat.assert_not_called()

    async def test_no_changes_in_diff_skips_llm(
        self, ollama_mock, opp, diff_empty
    ) -> None:
        editor = SectionEditor(ollama_mock)
        edit = await editor.propose(
            "presupuesto", "Presupuesto", "100.000 euros.", diff_empty, opp
        )
        assert edit.action == "keep"
        ollama_mock.chat.assert_not_called()

    async def test_llm_keep_response(self, ollama_mock, opp, diff_with_changes) -> None:
        ollama_mock.chat.return_value = ChatResponse(
            content="KEEP_AS_IS", model="qwen", eval_count=5
        )
        editor = SectionEditor(ollama_mock)
        edit = await editor.propose(
            "mision", "Misión", "Promover la infancia.", diff_with_changes, opp
        )
        assert edit.action == "keep"
        assert edit.proposed_text is None

    async def test_llm_proposes_replacement(
        self, ollama_mock, opp, diff_with_changes
    ) -> None:
        ollama_mock.chat.return_value = ChatResponse(
            content="[OLD]100.000 euros[/OLD][NEW]150.000 euros[/NEW]",
            model="qwen",
        )
        editor = SectionEditor(ollama_mock)
        edit = await editor.propose(
            "presupuesto",
            "Presupuesto",
            "El proyecto tiene un presupuesto de 100.000 euros.",
            diff_with_changes,
            opp,
        )
        assert edit.action == "replace"
        assert edit.replacement_pairs == [("100.000 euros", "150.000 euros")]

    async def test_ollama_error_returns_error_action(
        self, ollama_mock, opp, diff_with_changes
    ) -> None:
        ollama_mock.chat.side_effect = OllamaError("timeout")
        editor = SectionEditor(ollama_mock)
        edit = await editor.propose(
            "objetivos", "Objetivos", "Objetivo X.", diff_with_changes, opp
        )
        assert edit.action == "error"
        assert "timeout" in edit.reason.lower()
        assert edit.proposed_text is None  # original intacto

    async def test_log_prompts_disabled_by_default(
        self, ollama_mock, opp, diff_with_changes
    ) -> None:
        ollama_mock.chat.return_value = ChatResponse(content="KEEP_AS_IS", model="qwen")
        editor = SectionEditor(ollama_mock)  # log_prompts=False default
        edit = await editor.propose(
            "entidad", "Entidad", "Asociación Ejemplo.", diff_with_changes, opp
        )
        assert edit.raw_llm_output is None
