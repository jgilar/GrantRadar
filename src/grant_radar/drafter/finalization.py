"""Análisis del DOCX finalizado por la usuaria — ratio de similitud LLM ↔ humano.

Tras editar los Track Changes en Word y guardar el DOCX final en
`Memorias-finalizadas/`, este módulo:

1. Extrae los pares <w:ins>/<w:del> del borrador original (los autorados por
   GrantRadar-bot).
2. Para cada propuesta del LLM (texto en <w:ins>), calcula el ratio
   difflib.SequenceMatcher contra la región del finalizado más parecida.
3. Persiste ratio + outcome categórico (derivado) en draft_section_proposals.
4. Si telemetría está activada, escribe `finalized_section_text` (sección
   entera) en draft_telemetry.

Operación 100% local — sin LLM en este path.
"""

from __future__ import annotations

import difflib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from docx import Document

from grant_radar.config.settings import Settings
from grant_radar.corpus.parsers import parse_docx
from grant_radar.drafter.pipeline import group_paragraphs_by_section
from grant_radar.drafter.track_changes import NSMAP, W
from grant_radar.storage.repos import (
    DraftRunRepo,
    DraftSectionProposalRepo,
    DraftTelemetryRepo,
)

log = structlog.get_logger(__name__)

OutcomeLabel = Literal["accepted", "modified", "rejected", "rejected_clean"]


@dataclass
class _RevisionPair:
    rev_id_ins: int
    rev_id_del: int
    inserted_text: str
    deleted_text: str


def _normalize(text: str) -> str:
    """NFC + lowercase + colapsa whitespace."""
    nfc = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", nfc).strip().lower()


def _docx_plain_text(docx_path: Path) -> str:
    """Extrae texto plano de un DOCX, ignorando tachados (<w:delText>) y
    conservando solo runs visibles."""
    doc = Document(str(docx_path))
    parts: list[str] = []
    for para in doc.paragraphs:
        # En la parte visible quedan los <w:t> normales y los <w:t> dentro de
        # <w:ins> aceptados. Los <w:delText> dentro de <w:del> los ignoramos
        # porque representan tachados que la usuaria pudo o no aceptar; lo que
        # interesa es lo que SOBREVIVE en el documento final.
        text = para.text
        if text:
            parts.append(text)
    return "\n".join(parts)


def _extract_revision_pairs(borrador_path: Path) -> list[_RevisionPair]:
    """Lee el borrador con Track Changes y empareja <w:ins>/<w:del> consecutivos
    (rev_id_ins=N, rev_id_del=N+1) según convención de track_changes.py."""
    doc = Document(str(borrador_path))
    body = doc.element.body
    inserts: dict[int, str] = {}
    deletes: dict[int, str] = {}

    for ins in body.findall(f".//{W}ins", NSMAP):
        rev_id = int(ins.get(f"{W}id", "-1"))
        text_parts = [t.text or "" for t in ins.iter(f"{W}t")]
        inserts[rev_id] = "".join(text_parts)

    for del_ in body.findall(f".//{W}del", NSMAP):
        rev_id = int(del_.get(f"{W}id", "-1"))
        text_parts = [t.text or "" for t in del_.iter(f"{W}delText")]
        deletes[rev_id] = "".join(text_parts)

    pairs: list[_RevisionPair] = []
    for ins_id, ins_text in sorted(inserts.items()):
        del_id = ins_id + 1
        if del_id in deletes:
            pairs.append(
                _RevisionPair(
                    rev_id_ins=ins_id,
                    rev_id_del=del_id,
                    inserted_text=ins_text,
                    deleted_text=deletes[del_id],
                )
            )
    return pairs


def _best_similarity(proposed: str, finalized_text: str) -> float:
    """Mejor ratio difflib SequenceMatcher entre `proposed` y cualquier región
    del `finalized_text` (split por frases). Devuelve [0.0, 1.0]."""
    proposed_norm = _normalize(proposed)
    if not proposed_norm:
        return 0.0
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+|\n\n+", finalized_text)
        if 30 < len(s.strip()) < 5000
    ]
    if not sentences:
        # Texto muy corto o sin separadores claros — comparamos full vs full.
        sentences = [finalized_text]

    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(proposed_norm)
    best = 0.0
    for sent in sentences:
        matcher.set_seq1(_normalize(sent))
        # real_quick_ratio es upper bound barato; solo computamos ratio() real
        # si el upper bound supera el mejor actual.
        if matcher.real_quick_ratio() > best and matcher.quick_ratio() > best:
            ratio = matcher.ratio()
            if ratio > best:
                best = ratio
    return best


def _ratio_to_outcome(ratio: float) -> OutcomeLabel:
    """Discretiza el ratio en 4 buckets para queries categóricas."""
    if ratio >= 0.85:
        return "accepted"
    if ratio >= 0.40:
        return "modified"
    if ratio > 0.0:
        return "rejected"
    return "rejected_clean"


async def analyze_outcomes(
    db_path: Path,
    *,
    opp_id: int,
    finalized_path: Path,
    settings: Settings,
) -> dict[str, float | int]:
    """Mapea ratios + outcomes al último draft_run de la opp.

    Persiste en draft_section_proposals.{outcome, text_similarity_ratio} y, si
    telemetry está activa, también `finalized_section_text` en draft_telemetry.

    NUNCA levanta excepción — log warning y salida limpia en cualquier error.
    """
    runs_repo = DraftRunRepo(db_path)
    proposals_repo = DraftSectionProposalRepo(db_path)
    telemetry_repo = DraftTelemetryRepo(db_path)

    last_run = await runs_repo.get_latest_for_opp(opp_id)
    if not last_run or last_run["status"] != "ok":
        log.info("finalization.no_draft_run", opp_id=opp_id)
        return {}

    output_path = last_run.get("output_path")
    if not output_path:
        log.info("finalization.no_output_path", opp_id=opp_id)
        return {}
    borrador_path = Path(output_path)
    if not borrador_path.exists():
        log.warning("finalization.borrador_missing", path=str(borrador_path))
        return {}

    try:
        pairs = _extract_revision_pairs(borrador_path)
        finalized_text = _docx_plain_text(finalized_path)
    except Exception as exc:
        log.error("finalization.parse_error", opp_id=opp_id, error=str(exc))
        return {}

    proposals = await proposals_repo.list_by_run(last_run["id"])
    proposals_replace = [p for p in proposals if p["action"] == "replace"]

    # Para telemetría: pre-calcular el dict de secciones del finalizado
    finalized_sections: dict[str, str] = {}
    if settings.drafter_telemetry:
        try:
            parsed_final = parse_docx(finalized_path)
            for group in group_paragraphs_by_section(parsed_final.paragraphs):
                # Acumular por section_label (puede haber repetidos si la memoria
                # tiene varias secciones con el mismo label)
                if group.label not in finalized_sections:
                    finalized_sections[group.label] = group.text
                else:
                    finalized_sections[group.label] += "\n\n" + group.text
        except Exception as exc:
            log.warning("finalization.telemetry_parse_error", error=str(exc))

    ratios: list[float] = []
    counts = {"accepted": 0, "modified": 0, "rejected": 0, "rejected_clean": 0}
    for prop, pair in zip(proposals_replace, pairs, strict=False):
        ratio = _best_similarity(pair.inserted_text, finalized_text)
        outcome = _ratio_to_outcome(ratio)
        await proposals_repo.update_outcome_with_ratio(
            prop["id"], outcome=outcome, ratio=ratio
        )
        ratios.append(ratio)
        counts[outcome] += 1

        # Telemetría — añadir el finalized_section_text al row pre-existente
        if settings.drafter_telemetry:
            label_text = finalized_sections.get(prop["section_label"], "")
            if label_text:
                try:
                    await telemetry_repo.update_finalized(prop["id"], label_text)
                except Exception as exc:
                    log.warning(
                        "finalization.telemetry_update_error",
                        proposal_id=prop["id"],
                        error=str(exc),
                    )

    avg_ratio = sum(ratios) / len(ratios) if ratios else 0.0
    log.info(
        "finalization.outcomes",
        opp_id=opp_id,
        avg_ratio=round(avg_ratio, 3),
        n=len(ratios),
        **counts,
    )
    return {**counts, "avg_ratio": avg_ratio, "n": len(ratios)}


def serialize_convo_diff(diff) -> str:
    """Helper para snapshot del ConvocatoriaDiff en JSON (para draft_telemetry)."""
    return json.dumps(
        {
            "amount_changed": diff.amount_changed,
            "deadline_changed": [
                d.isoformat() if d else None for d in (diff.deadline_changed or (None, None))
            ] if diff.deadline_changed else None,
            "new_requirements": diff.new_requirements,
            "removed_requirements": diff.removed_requirements,
            "added_eligible_lines": diff.added_eligible_lines,
            "removed_eligible_lines": diff.removed_eligible_lines,
            "n_added_blocks": diff.n_added_blocks,
            "n_removed_blocks": diff.n_removed_blocks,
            "n_replaced_blocks": diff.n_replaced_blocks,
            "summary_human": diff.summary_human,
        },
        ensure_ascii=False,
    )
