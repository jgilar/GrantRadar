"""Editor de sección de memoria.

Toma una sección + diff de convocatoria + metadata de la opp, llama al LLM
self-hosted (Ollama) y devuelve un `SectionEdit` con la propuesta.

Filosofía: extremadamente conservador. El LLM solo modifica si la sección está
directamente afectada por cambios de la convocatoria. En caso de duda devuelve
KEEP_AS_IS y no se toca el texto.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

import structlog

from grant_radar.corpus.base import SectionLabel
from grant_radar.crawler.base import Opportunity
from grant_radar.diff_engine.change_summary import ConvocatoriaDiff
from grant_radar.llm.ollama_client import OllamaClient, OllamaError

log = structlog.get_logger(__name__)

ActionType = Literal["keep", "replace", "augment", "error"]


@dataclass
class SectionEdit:
    section_label: SectionLabel
    section_title: str
    action: ActionType
    original_text: str
    proposed_text: str | None = None  # None si action=="keep"
    reason: str = ""
    raw_llm_output: str | None = None
    replacement_pairs: list[tuple[str, str]] = field(default_factory=list)


# System prompt — constante. Candidato a prompt cache de Ollama si lo soporta.
_SYSTEM_PROMPT = """\
Eres un asistente experto en redacción de memorias de subvenciones para ONGs en \
España. Tu tarea es decidir si una sección de la memoria del año pasado necesita \
modificación basándose en los cambios de la convocatoria de este año.

REGLAS ESTRICTAS:
1. Conservadurismo: si tienes la mínima duda, responde KEEP_AS_IS.
2. Solo modifica fragmentos directamente afectados por los cambios de la \
convocatoria que se enumeran en el prompt. No "mejores" el texto sin justificación.
3. Mantén el tono, registro y estilo originales del documento.
4. PROHIBIDO inventar datos cuantitativos (importes, número de beneficiarios, \
fechas, porcentajes) que no estén explícitamente en los cambios de la convocatoria \
o en el texto original.
5. Output:
   - Si la sección NO necesita cambios → responde EXACTAMENTE: KEEP_AS_IS
   - Si SÍ necesita cambios → devuelve la sección reescrita marcando los cambios \
con etiquetas:
       [OLD]texto antiguo a sustituir[/OLD][NEW]texto nuevo[/NEW]
     Puede haber varias parejas [OLD]/[NEW] en una sección. El texto fuera de \
etiquetas se considera inalterado y se concatena tal cual.

NO añadas explicaciones, encabezados, ni texto fuera del formato.\
"""


_OLD_NEW_RE = re.compile(
    r"\[OLD\](.*?)\[/OLD\]\s*\[NEW\](.*?)\[/NEW\]",
    re.DOTALL | re.IGNORECASE,
)


def _format_diff_for_prompt(diff: ConvocatoriaDiff) -> str:
    """Convierte un ConvocatoriaDiff en texto para el prompt user."""
    if not diff.has_changes:
        return "No hay cambios significativos respecto al año anterior."
    lines: list[str] = []
    if diff.summary_human:
        lines.append(diff.summary_human.strip())
    if diff.amount_changed:
        old, new = diff.amount_changed
        lines.append(f"- Importe convocatoria: {old}€ → {new}€")
    if diff.deadline_changed:
        old, new = diff.deadline_changed
        lines.append(f"- Plazo convocatoria: {old} → {new}")
    if diff.new_requirements:
        lines.append("- Nuevos requisitos:")
        for req in diff.new_requirements[:10]:
            lines.append(f"  · {req}")
    if diff.removed_requirements:
        lines.append("- Requisitos eliminados:")
        for req in diff.removed_requirements[:10]:
            lines.append(f"  · {req}")
    if diff.added_eligible_lines:
        lines.append("- Líneas elegibles añadidas:")
        for line in diff.added_eligible_lines[:10]:
            lines.append(f"  · {line}")
    if diff.removed_eligible_lines:
        lines.append("- Líneas elegibles eliminadas:")
        for line in diff.removed_eligible_lines[:10]:
            lines.append(f"  · {line}")
    return "\n".join(lines) if lines else "Cambios menores no estructurados."


def _build_user_prompt(
    section_label: SectionLabel,
    section_title: str,
    original_text: str,
    convo_diff: ConvocatoriaDiff,
    opp: Opportunity,
) -> str:
    diff_block = _format_diff_for_prompt(convo_diff)
    return f"""\
SECCIÓN ACTUAL (etiqueta semántica: {section_label}, título original: "{section_title}"):
---
{original_text}
---

CONVOCATORIA NUEVA — datos clave:
- Título: {opp.title}
- Organismo: {opp.organism or '(no especificado)'}
- Importe: {opp.amount_eur if opp.amount_eur else '(no especificado)'} euros
- Plazo: {opp.deadline.isoformat() if opp.deadline else '(no especificado)'}

CAMBIOS RESPECTO AL AÑO ANTERIOR:
{diff_block}

¿Necesita modificación esta sección dados estos cambios? Responde KEEP_AS_IS \
o devuelve la sección reescrita con [OLD]/[NEW]."""


def _parse_llm_response(
    raw_output: str, original_text: str
) -> tuple[ActionType, str | None, list[tuple[str, str]], str]:
    """Parsea la respuesta del LLM. Devuelve (action, proposed_text, pairs, reason).

    Robustez: si formato es ambiguo, prefiere "keep" sobre "error".
    """
    stripped = raw_output.strip()

    if not stripped:
        return ("error", None, [], "Respuesta vacía del LLM")

    # Caso 1: KEEP_AS_IS (case-insensitive, tolerante a punctuation)
    if re.fullmatch(r"keep[_\s]*as[_\s]*is\.?", stripped, re.IGNORECASE):
        return ("keep", None, [], "El LLM determinó que la sección no necesita cambios.")

    # Caso 2: parejas OLD/NEW
    pairs = [
        (m.group(1).strip(), m.group(2).strip())
        for m in _OLD_NEW_RE.finditer(stripped)
    ]
    if pairs:
        # Verificación de cordura: cada OLD debe aparecer en el original
        # (con normalización de whitespace) — si ninguna lo hace, el LLM
        # se inventó las marcas y trataremos como error.
        normalized_orig = re.sub(r"\s+", " ", original_text).lower()
        valid_pairs = [
            (old, new)
            for old, new in pairs
            if re.sub(r"\s+", " ", old).lower() in normalized_orig
        ]
        if not valid_pairs:
            return (
                "error",
                None,
                [],
                f"LLM propuso {len(pairs)} cambios pero ninguno encaja en el original.",
            )
        return (
            "replace",
            stripped,
            valid_pairs,
            f"LLM propone {len(valid_pairs)} cambio(s) por sección.",
        )

    # Caso 3: el LLM no usó marcas pero devolvió texto largo — probable hallucination
    # de "augment" sin pedirlo. Conservadurismo: marcar como error y mantener original.
    return (
        "error",
        None,
        [],
        "LLM devolvió texto sin formato [OLD]/[NEW]; no se aplican cambios.",
    )


class SectionEditor:
    """Fachada minimalista. Una instancia puede reutilizarse para varias secciones."""

    def __init__(
        self,
        ollama: OllamaClient,
        *,
        log_prompts: bool = False,
        max_tokens: int = 3000,
        temperature: float = 0.2,
    ) -> None:
        self.ollama = ollama
        self.log_prompts = log_prompts
        self.max_tokens = max_tokens
        self.temperature = temperature

    async def propose(
        self,
        section_label: SectionLabel,
        section_title: str,
        original_text: str,
        convo_diff: ConvocatoriaDiff,
        opp: Opportunity,
    ) -> SectionEdit:
        """Llama al LLM y devuelve un SectionEdit. NUNCA levanta — en error,
        devuelve action='error' con el original intacto."""
        if not original_text.strip():
            return SectionEdit(
                section_label=section_label,
                section_title=section_title,
                action="keep",
                original_text=original_text,
                reason="Sección vacía, nada que modificar.",
            )

        # Si no hay cambios en la convocatoria, no llamamos al LLM.
        if not convo_diff.has_changes:
            return SectionEdit(
                section_label=section_label,
                section_title=section_title,
                action="keep",
                original_text=original_text,
                reason="Sin cambios en la convocatoria; no se invoca LLM.",
            )

        user_prompt = _build_user_prompt(
            section_label, section_title, original_text, convo_diff, opp
        )

        try:
            response = await self.ollama.chat(
                system=_SYSTEM_PROMPT,
                user=user_prompt,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
            raw = response.content
        except OllamaError as exc:
            log.warning(
                "drafter.section_editor.ollama_error",
                section_label=section_label,
                error=str(exc),
            )
            return SectionEdit(
                section_label=section_label,
                section_title=section_title,
                action="error",
                original_text=original_text,
                reason=f"OllamaError: {exc}",
            )

        action, proposed_text, pairs, reason = _parse_llm_response(raw, original_text)

        # Logging metadatos — NO el contenido salvo flag explícito.
        log.info(
            "drafter.section_editor.proposed",
            section_label=section_label,
            action=action,
            n_pairs=len(pairs),
            original_chars=len(original_text),
            proposed_chars=len(proposed_text or ""),
            eval_count=response.eval_count,
        )
        if self.log_prompts:
            log.debug(
                "drafter.section_editor.prompts",
                user_prompt=user_prompt,
                raw_output=raw,
            )

        return SectionEdit(
            section_label=section_label,
            section_title=section_title,
            action=action,
            original_text=original_text,
            proposed_text=proposed_text,
            reason=reason,
            raw_llm_output=raw if self.log_prompts else None,
            replacement_pairs=pairs,
        )
