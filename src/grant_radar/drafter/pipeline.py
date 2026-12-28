"""Orquestador del drafter (M8).

Pipeline `draft_for_opportunity`:
  1. Determinar memoria base (sugerida o seleccionada manualmente).
  2. Cargar el DOCX y agrupar párrafos por sección semántica.
  3. Calcular diff de convocatorias (año actual vs anterior).
  4. Por cada sección con texto, llamar al LLM (Ollama) para proponer cambios.
  5. Generar DOCX con Track Changes nativos.
  6. Persistir métricas en `draft_runs` + `draft_section_proposals`.

Privacidad: cero llamadas externas. Todo va al contenedor Ollama de la red
docker interna.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import structlog

from grant_radar.config.settings import Settings
from grant_radar.corpus.base import SectionLabel
from grant_radar.corpus.fts import CorpusRepo
from grant_radar.corpus.parsers import StyledParagraph, parse_docx
from grant_radar.corpus.sectioner import classify_heading
from grant_radar.crawler.base import Opportunity
from grant_radar.drafter.base_finder import find_base_document
from grant_radar.drafter.convo_differ import diff_convocatorias_for_opp
from grant_radar.drafter.section_editor import (
    SectionEdit,
    SectionEditor,
    _build_user_prompt,
)
from grant_radar.drafter.track_changes import apply_track_changes
from grant_radar.llm.ollama_client import OllamaClient
from grant_radar.storage.repos import (
    DraftRunRepo,
    DraftSectionProposalRepo,
    DraftTelemetryRepo,
)

# Versión del system prompt — bumpear cuando edites el contenido del
# `_SYSTEM_PROMPT` en `section_editor.py`. Permite filtrar telemetría por
# versión y comparar mean_ratio entre A/B.
PROMPT_VERSION = "v1"

log = structlog.get_logger(__name__)


@dataclass
class _SectionGroup:
    label: SectionLabel
    title: str
    text: str


def group_paragraphs_by_section(
    paragraphs: Iterable[StyledParagraph],
) -> list[_SectionGroup]:
    """Recorre los párrafos parseados de un DOCX y los agrupa por sección.

    Cada heading inicia una nueva sección. El body se acumula hasta el
    siguiente heading. Las secciones vacías (sin body) se descartan.
    """
    groups: list[_SectionGroup] = []
    current_label: SectionLabel = "otros"
    current_title: str = ""
    current_body: list[str] = []

    def _flush() -> None:
        body = "\n".join(p for p in current_body if p.strip()).strip()
        if body:
            groups.append(_SectionGroup(current_label, current_title, body))

    for para in paragraphs:
        if para.is_heading and (para.level or 99) <= 2:
            _flush()
            current_label = classify_heading(para.text)
            current_title = para.text.strip()
            current_body = []
        else:
            if para.text.strip():
                current_body.append(para.text)

    _flush()
    return groups


@dataclass
class DraftResult:
    run_id: int
    output_path: Path | None
    status: str               # "ok" | "error" | "skipped"
    edits: list[SectionEdit]
    metrics: dict[str, int]   # {"applied": x, "skipped_no_match": y, "kept": z}
    error: str | None = None


async def draft_for_opportunity(
    opp: Opportunity,
    settings: Settings,
    *,
    force_regenerate: bool = False,
) -> DraftResult:
    """Genera (o regenera) un borrador con Track Changes para una opp.

    NUNCA levanta excepción. Cualquier error queda persistido en draft_runs
    con status='error' y se devuelve un DraftResult con error.
    """
    if not settings.drafter_enabled:
        log.info("drafter.disabled", opp_id=opp.id)
        return DraftResult(
            run_id=0,
            output_path=None,
            status="skipped",
            edits=[],
            metrics={"applied": 0, "skipped_no_match": 0, "kept": 0},
            error="drafter feature flag desactivado",
        )

    if opp.id is None:
        raise ValueError("Opportunity sin id; no se puede draftar")

    runs = DraftRunRepo(settings.db_path)
    proposals = DraftSectionProposalRepo(settings.db_path)

    # Lock por opp: no relanzar si ya hay uno corriendo (a menos que force_regenerate)
    if not force_regenerate and await runs.is_running_for_opp(opp.id):
        log.info("drafter.already_running", opp_id=opp.id)
        return DraftResult(
            run_id=0,
            output_path=None,
            status="skipped",
            edits=[],
            metrics={"applied": 0, "skipped_no_match": 0, "kept": 0},
            error="ya hay un draft_run en curso para esta opp",
        )

    # 1) Memoria base
    base_doc_id = opp.effective_base_doc_id
    if base_doc_id is None:
        result = await find_base_document(opp, settings.db_path)
        base_doc_id = result.base_doc_id
        confidence = result.confidence
    else:
        confidence = (
            "manual" if opp.selected_base_doc_id else (opp.suggested_base_confidence or "none")
        )

    if base_doc_id is None:
        run_id = await runs.create(
            opp_id=opp.id,
            base_doc_id=None,
            base_doc_confidence=confidence,
            model=settings.ollama_model,
            prompt_version=PROMPT_VERSION,
        )
        await runs.finish(
            run_id,
            status="error",
            error="No hay memoria base en el corpus para esta opp.",
        )
        return DraftResult(
            run_id=run_id,
            output_path=None,
            status="error",
            edits=[],
            metrics={"applied": 0, "skipped_no_match": 0, "kept": 0},
            error="No hay memoria base.",
        )

    run_id = await runs.create(
        opp_id=opp.id,
        base_doc_id=base_doc_id,
        base_doc_confidence=confidence,
        model=settings.ollama_model,
        prompt_version=PROMPT_VERSION,
    )
    started = time.monotonic()
    telemetry_repo = DraftTelemetryRepo(settings.db_path) if settings.drafter_telemetry else None

    try:
        # 2) Cargar DOCX base + parsear secciones
        corpus_repo = CorpusRepo(settings.db_path)
        all_docs = await corpus_repo.list_documents()
        base_meta = next((d for d in all_docs if d["id"] == base_doc_id), None)
        if base_meta is None:
            raise RuntimeError(f"corpus_document {base_doc_id} no existe")

        base_path = Path(base_meta["file_path"])
        if not base_path.exists():
            raise RuntimeError(f"DOCX base no encontrado en disco: {base_path}")

        parsed = parse_docx(base_path)
        sections = group_paragraphs_by_section(parsed.paragraphs)

        # 3) Diff de convocatorias
        convo_diff = await diff_convocatorias_for_opp(opp, settings.db_path)

        # 4) LLM por sección — secuencial (Ollama solo aguanta 1 inferencia a la vez en CPU)
        # Si hay telemetría on, forzamos log_prompts=True para tener raw_llm_output disponible.
        ollama = OllamaClient(
            base_url=settings.ollama_url,
            model=settings.ollama_model,
        )
        editor = SectionEditor(
            ollama,
            log_prompts=settings.llm_log_prompts or settings.drafter_telemetry,
        )

        edits: list[SectionEdit] = []
        for sec in sections:
            edit = await editor.propose(
                sec.label, sec.title, sec.text, convo_diff, opp
            )
            edits.append(edit)
            proposal_id = await proposals.create(
                run_id=run_id,
                section_label=edit.section_label,
                action=edit.action,
                reason=edit.reason,
                original_chars=len(edit.original_text),
                proposed_chars=len(edit.proposed_text or ""),
            )

            # Telemetría — solo si flag activo. Snapshot completo del input/output.
            if telemetry_repo is not None:
                try:
                    from grant_radar.drafter.finalization import serialize_convo_diff
                    user_prompt = _build_user_prompt(
                        sec.label, sec.title, sec.text, convo_diff, opp
                    )
                    await telemetry_repo.insert(
                        proposal_id=proposal_id,
                        original_section_text=sec.text,
                        convo_diff_snapshot=serialize_convo_diff(convo_diff),
                        user_prompt=user_prompt,
                        system_prompt_version=PROMPT_VERSION,
                        raw_llm_output=edit.raw_llm_output,
                        proposed_text=edit.proposed_text,
                        model=settings.ollama_model,
                        eval_count=None,    # Ollama lo expone pero no lo recogemos en SectionEdit; v2
                        prompt_eval_count=None,
                        latency_seconds=None,
                    )
                except Exception as exc:
                    log.warning(
                        "drafter.pipeline.telemetry_error",
                        proposal_id=proposal_id,
                        error=str(exc),
                    )

        # 5) Track Changes
        output_dir = settings.starter_dir / str(opp.id)
        output_path = output_dir / f"{opp.id}__borrador.docx"
        metrics = apply_track_changes(base_path, edits, output_path)

        # 6) Métricas de cierre
        n_total = len(edits)
        n_proposed = sum(1 for e in edits if e.action == "replace")
        n_kept = sum(1 for e in edits if e.action == "keep")
        latency = time.monotonic() - started

        await runs.finish(
            run_id,
            status="ok",
            output_path=str(output_path),
            n_sections_total=n_total,
            n_sections_proposed=n_proposed,
            n_sections_kept=n_kept,
            latency_seconds=latency,
        )

        log.info(
            "drafter.pipeline.ok",
            opp_id=opp.id,
            run_id=run_id,
            n_total=n_total,
            n_proposed=n_proposed,
            n_kept=n_kept,
            latency_seconds=round(latency, 2),
            **metrics,
        )

        return DraftResult(
            run_id=run_id,
            output_path=output_path,
            status="ok",
            edits=edits,
            metrics=metrics,
        )

    except Exception as exc:
        latency = time.monotonic() - started
        log.error(
            "drafter.pipeline.error",
            opp_id=opp.id,
            run_id=run_id,
            error=str(exc),
            latency_seconds=round(latency, 2),
        )
        await runs.finish(
            run_id,
            status="error",
            error=str(exc),
            latency_seconds=latency,
        )
        return DraftResult(
            run_id=run_id,
            output_path=None,
            status="error",
            edits=[],
            metrics={"applied": 0, "skipped_no_match": 0, "kept": 0},
            error=str(exc),
        )
