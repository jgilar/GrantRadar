"""Marcadores de texto que el sistema inserta en starter docs para que la usuaria
y Copilot sepan qué partes redactar/revisar.

Convención: los marcadores empiezan por `[` y terminan en `]`. Son texto plano
(no estilos Word) para que sigan visibles en cualquier renderer y para que
Copilot los lea como instrucciones literales sin confundirlos con contenido
formateado.

Tipos:
- `[COPILOT: redacta — <razón>]` → Copilot debe redactar la sección.
- `[REVISAR: <razón>]`           → la usuaria revisa manualmente; dato puede
                                    requerir actualización (cifras del año,
                                    beneficiarios concretos).
- `[PENDIENTE: <campo>]`         → placeholder para un dato concreto que
                                    aún no se conoce (importe, fecha, equipo).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Marker:
    kind: str             # "COPILOT" | "REVISAR" | "PENDIENTE"
    section: str | None   # SectionLabel afectada, si aplica
    reason: str           # texto humano que se mostrará entre corchetes

    @property
    def text(self) -> str:
        return f"[{self.kind}: {self.reason}]"


def copilot_redact(reason: str, *, section: str | None = None) -> Marker:
    return Marker(kind="COPILOT", section=section, reason=f"redacta — {reason}")


def revisar(reason: str, *, section: str | None = None) -> Marker:
    return Marker(kind="REVISAR", section=section, reason=reason)


def pendiente(field: str, *, section: str | None = None) -> Marker:
    return Marker(kind="PENDIENTE", section=section, reason=field)


# === Helpers para construir el preamble del starter doc ===

def build_header_block(
    opp_title: str,
    *,
    organism: str | None,
    deadline: str | None,
    amount_eur: int | None,
    mode: str,
    base_label: str | None = None,
) -> list[str]:
    """Bloque de cabecera con datos de la convocatoria. Devuelve una lista de
    párrafos (strings) que el docx_builder convertirá en paragraphs Word.
    """
    lines = [
        f"GrantRadar — Starter doc generado el modo {mode}.",
        f"Convocatoria: {opp_title}",
    ]
    if organism:
        lines.append(f"Organismo: {organism}")
    if deadline:
        lines.append(f"Plazo: {deadline}")
    if amount_eur is not None:
        amount_fmt = f"{amount_eur:,}€".replace(",", ".")
        lines.append(f"Importe orientativo: {amount_fmt}")
    if base_label:
        lines.append(f"Base utilizada: {base_label}")
    # Nota: evitamos los literales "[COPILOT:" / "[REVISAR:" en este texto para
    # que el conteo de marcadores en el doc no se contamine con la cabecera.
    lines.append(
        "Instrucciones: completa las secciones con marca COPILOT y revisa "
        "cuidadosamente las marcadas REVISAR."
    )
    return lines


def build_diff_summary_block(diff_summary_human: str) -> list[str]:
    """Bloque visible al inicio del doc con el resumen de cambios respecto al
    año anterior (solo modo from_previous_exact)."""
    return [
        "Cambios detectados respecto a la convocatoria del año pasado:",
        diff_summary_human,
    ]
