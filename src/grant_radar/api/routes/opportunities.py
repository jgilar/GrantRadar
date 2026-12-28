"""Rutas de la dashboard relacionadas con opportunities."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from grant_radar.api.deps import get_settings_dep, get_templates_dep
from grant_radar.api.listing import (
    DEFAULT_ORDER,
    column_headers,
    normalize_order,
    sort_opportunities,
)
from grant_radar.config.settings import Settings
from grant_radar.corpus.base import ALL_SECTION_LABELS
from grant_radar.corpus.fts import CorpusRepo
from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.extractor import get_convocatoria_text
from grant_radar.deadline.model import (
    DEDUCED_ORIGINS,
    ORIGIN_LABELS,
    ResolvedDeadline,
    Urgency,
    days_left,
    urgency_of,
)
from grant_radar.deadline.refresh import refresh_deadlines
from grant_radar.diff_engine.change_summary import summarize_changes
from grant_radar.discovery_status import discovery_tracker
from grant_radar.gate.schema import is_notifiable
from grant_radar.starter.docx_builder import SECTION_DISPLAY_NAMES
from grant_radar.starter.from_outline import build_from_outline
from grant_radar.starter.from_previous import build_from_previous
from grant_radar.starter.selector import StarterSelector
from grant_radar.storage.repos import (
    DeadlineFeedbackRepo,
    DraftRunRepo,
    GateVerdictRepo,
    OpportunityRepo,
    StarterDocRepo,
)
from grant_radar.triage.reasons import (
    DISCARD_REASONS,
    REASON_LABELS,
    reason_by_slug,
)
from grant_radar.triage.service import apply_triage

router = APIRouter()


def safe_redirect_target(redirect_to: str, *, fallback: str) -> str:
    """Destino de la redirección post-formulario, acotado a este panel.

    `redirect_to.startswith("/")` no bastaba: `//evil.example` empieza por barra
    y es una URL protocolo-relativa perfectamente válida, así que el panel
    —publicado en internet por Tailscale Funnel— servía de redirección abierta a
    cualquier sitio. `/\\evil.example` es la misma jugada, que algunos
    navegadores normalizan a `//`.
    """
    if not redirect_to.startswith("/"):
        return fallback
    if redirect_to.startswith(("//", "/\\")):
        return fallback
    return redirect_to


_SECTION_OPTIONS = [s for s in ALL_SECTION_LABELS if s != "otros"]
_DEFAULT_OUTLINE_SECTIONS = ["mision", "proyecto", "justificacion", "presupuesto", "equipo"]

# Filas que pinta el listado.
_LIST_LIMIT = 200


def _deadline_note(opp: Opportunity, today: date) -> tuple[Urgency, str]:
    """Lo que va debajo de la fecha en el listado, y su franja para el color.

    Un suelo dice «como pronto» y no cuántos días quedan: es la primera fecha en
    que puede cerrar, y contada como cierre invita a darla por perdida.
    """
    urgency = urgency_of(opp.deadline, today=today)
    if opp.deadline_base_estimada:
        return "desconocido" if urgency == "vencido" else urgency, "como pronto"
    if urgency == "vencido":
        return urgency, "vencida"
    if urgency == "hoy":
        return urgency, "cierra hoy"
    left = days_left(opp.deadline, today=today)
    return urgency, "queda 1 día" if left == 1 else f"quedan {left} días"


# Refs vivas a tareas drafter en background para que el GC no las recoja.
_draft_tasks: set[asyncio.Task] = set()


@router.get("/", response_class=HTMLResponse)
async def opportunities_list(
    request: Request,
    filter: str = "pending",
    order: str = DEFAULT_ORDER,
    settings: Settings = Depends(get_settings_dep),
):
    repo = OpportunityRepo(settings.db_path)
    today = datetime.now(UTC).date()
    order = normalize_order(order)

    triaging = None
    only_matching = True
    # "pending" enseña lo mismo que se manda por correo. Sin esto el panel
    # listaba todo lo que matcheaba el pre-filtro de palabras del perfil (43
    # frente a 10 en la primera medición), con convenios de encaje 0 mezclados.
    only_notifiable = False
    # Las vencidas viven en su propio filtro y no salen en los demás.
    # No se borran: son el histórico con el que se reconocen las que se repiten.
    expired: bool | None = False
    if filter == "pending":
        triaging = "pending"
        only_notifiable = True
    elif filter == "pending_all":
        # Escotilla: las pendientes del perfil que el gate no aprobó. Existe
        # porque el gate se equivoca y esconderlas del todo sería peor.
        triaging = "pending"
    elif filter == "preparing":
        triaging = "preparing"
    elif filter == "discarded":
        triaging = "ignored"
        only_matching = False  # ver también las descartadas que no matcheaban perfil
    elif filter == "expired":
        expired = True
        only_matching = False
    elif filter == "all":
        only_matching = False
    else:
        filter = "pending"
        triaging = "pending"

    opps = await repo.list_filtered(
        triaging_status=triaging,
        only_matching_profile=only_matching,
        expired=expired,
        today=today,
        # Sin tope: va al final, después de filtrar y ordenar. Puesto aquí, la
        # lista salía solo de las 200 últimas detectadas y dejaba fuera
        # convocatorias a cuatro días de cerrar (la 943981, el 27/12/2026).
        limit=None,
    )
    # Los veredictos se piden en todos los filtros, no solo cuando hay que
    # filtrar: la columna de encaje los necesita también en «Todas» y en
    # «Descartadas». Es una sola consulta para toda la lista.
    verdicts = await GateVerdictRepo(settings.db_path).get_many(
        [o.id for o in opps if o.id is not None]
    )
    if only_notifiable:
        # Sin veredicto NO se esconde: si el gate se cae, las convocatorias se
        # guardan sin evaluar y desaparecerlas del panel dejaría a la usuaria
        # sin nada que mirar justo el día que algo falla.
        opps = [
            o
            for o in opps
            if (v := verdicts.get(o.id)) is None
            or is_notifiable(v, min_encaje=settings.min_encaje)
        ]
    total = len(opps)
    opps = sort_opportunities(opps, order, verdicts=verdicts, today=today)[:_LIST_LIMIT]
    counts = await repo.count_by_status()
    summary = {
        "pending": counts.get("pending", 0)
        - await repo.count_expired(today=today, only_matching_profile=True),
        "preparing": counts.get("preparing", 0),
        "presented": counts.get("presented", 0),
        "ignored": counts.get("ignored", 0),
        "expired": await repo.count_expired(today=today),
    }

    templates = get_templates_dep(request.app)
    return templates.TemplateResponse(
        request,
        "opportunities_list.html",
        {
            "opportunities": opps,
            "summary": summary,
            "filter": filter,
            "order": order,
            "headers": column_headers(order),
            "total": total,
            "discovery": discovery_tracker().snapshot(),
            "verdicts": verdicts,
            "deadline_notes": {
                o.id: _deadline_note(o, today) for o in opps if o.deadline
            },
            "min_encaje": settings.min_encaje,
            "discard_reasons": DISCARD_REASONS,
            "reason_labels": REASON_LABELS,
        },
    )


@router.get("/opportunities/{opp_id}", response_class=HTMLResponse)
async def opportunity_detail(
    opp_id: int,
    request: Request,
    settings: Settings = Depends(get_settings_dep),
):
    opp_repo = OpportunityRepo(settings.db_path)
    opp = await opp_repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    selector = StarterSelector(settings.db_path)
    base_candidates_raw = await selector.top_k_full_documents(opp, k=5)
    section_hits = await selector.top_k_hits_per_section(opp, k_per_section=3)

    diff_summary = None
    if opp.is_recurrent and opp.previous_year_match_id:
        old_pair = await get_convocatoria_text(
            opp.previous_year_match_id, settings.db_path
        )
        new_pair = await get_convocatoria_text(opp_id, settings.db_path)
        if old_pair and new_pair:
            diff_summary = summarize_changes(old_pair[1], new_pair[1])

    starter_repo = StarterDocRepo(settings.db_path)
    existing_starters = await starter_repo.list_by_opportunity(opp_id)

    # M8: info de la memoria base efectiva (override manual o sugerencia auto)
    effective_base_doc = None
    effective_base_id = opp.effective_base_doc_id
    if effective_base_id is not None:
        corpus_repo = CorpusRepo(settings.db_path)
        all_docs = await corpus_repo.list_documents()
        effective_base_doc = next(
            (d for d in all_docs if d["id"] == effective_base_id), None
        )

    # M8: último draft_run de la opp (puede ser None si nunca se ha generado)
    runs_repo = DraftRunRepo(settings.db_path)
    last_draft_run = await runs_repo.get_latest_for_opp(opp_id)
    last_draft_filename: str | None = None
    if last_draft_run and last_draft_run.get("output_path"):
        last_draft_filename = f"{opp_id}/{opp_id}__borrador.docx"

    templates = get_templates_dep(request.app)
    return templates.TemplateResponse(
        request,
        "opportunity_detail.html",
        {
            "opp": opp,
            "base_candidates": base_candidates_raw,
            "section_hits": section_hits,
            "diff_summary": diff_summary,
            "existing_starters": existing_starters,
            "section_options": _SECTION_OPTIONS,
            "section_display": SECTION_DISPLAY_NAMES,
            "default_sections": _DEFAULT_OUTLINE_SECTIONS,
            "effective_base_doc": effective_base_doc,
            "effective_base_is_override": opp.selected_base_doc_id is not None,
            "last_draft_run": last_draft_run,
            "last_draft_filename": last_draft_filename,
            "user_syncthing_path": settings.user_syncthing_path,
            "drafter_enabled": settings.drafter_enabled,
            "starter_enabled": settings.starter_enabled,
            "discard_reasons": DISCARD_REASONS,
            "current_reason": reason_by_slug(opp.triaging_reason),
            "deadline_label": ORIGIN_LABELS[opp.deadline_origin],
            "deadline_is_deduced": (
                opp.deadline is not None and opp.deadline_origin in DEDUCED_ORIGINS
            ),
            "deadline_feedback": await DeadlineFeedbackRepo(
                settings.db_path
            ).list_for_opportunity(opp_id),
        },
    )


@router.get("/opportunities/{opp_id}/select-base", response_class=HTMLResponse)
async def opportunity_select_base(
    opp_id: int,
    request: Request,
    settings: Settings = Depends(get_settings_dep),
):
    """Modal HTMX con TODAS las memorias del corpus, ordenadas por BM25 contra
    la opp actual (la sugerida queda arriba). Permite cambiar la base."""
    opp_repo = OpportunityRepo(settings.db_path)
    opp = await opp_repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    selector = StarterSelector(settings.db_path)
    bm25_hits = await selector.top_k_full_documents(opp, k=200)
    bm25_ids = {h.document_id for h in bm25_hits}

    corpus_repo = CorpusRepo(settings.db_path)
    all_docs = await corpus_repo.list_documents()

    # Ranking: primero los hits BM25 en orden, luego el resto (sin score) por año desc
    by_id = {d["id"]: d for d in all_docs}
    ranked: list[dict] = []
    for hit in bm25_hits:
        doc = by_id.get(hit.document_id)
        if doc:
            ranked.append({**doc, "score": hit.score, "n_matching_chunks": hit.n_matching_chunks})
    for doc in all_docs:
        if doc["id"] not in bm25_ids:
            ranked.append({**doc, "score": None, "n_matching_chunks": 0})

    templates = get_templates_dep(request.app)
    return templates.TemplateResponse(
        request,
        "_modal_select_base.html",
        {"opp": opp, "docs": ranked},
    )


@router.post("/opportunities/{opp_id}/set-base")
async def opportunity_set_base(
    opp_id: int,
    base_doc_id: Annotated[str, Form()] = "",
    settings: Settings = Depends(get_settings_dep),
):
    """Guarda el override manual de memoria base. base_doc_id vacío → vuelve a
    la sugerencia automática (selected_base_doc_id = NULL)."""
    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    parsed_id: int | None = None
    if base_doc_id.strip():
        try:
            parsed_id = int(base_doc_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="base_doc_id inválido") from exc
        # Verifica que existe en corpus
        corpus_repo = CorpusRepo(settings.db_path)
        all_docs = await corpus_repo.list_documents()
        if not any(d["id"] == parsed_id for d in all_docs):
            raise HTTPException(status_code=400, detail="corpus_document no existe")

    await repo.update_selected_base(opp_id, base_doc_id=parsed_id)
    return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)


@router.post("/opportunities/{opp_id}/triage")
async def opportunity_triage(
    opp_id: int,
    status: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    redirect_to: Annotated[str, Form()] = "",
    settings: Settings = Depends(get_settings_dep),
):
    """Aplica una decisión de triaje. `reason` solo cuenta con status='ignored'.

    Un motivo ausente o desconocido NO tumba la decisión: se guarda el cambio de
    estado y el motivo queda a NULL (`normalize_reason` deja el aviso en el log).
    Devolver 400 le rompería la página a la usuaria en mitad de una tanda de
    revisión por un fallo de telemetría, y las decisiones sin motivo ya salen
    contadas aparte en `triage-stats`.
    """
    if status not in ("pending", "preparing", "ignored", "presented"):
        raise HTTPException(status_code=400, detail="estado inválido")

    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")
    await apply_triage(
        settings.db_path,
        opportunity_id=opp_id,
        status=status,
        reason=reason,
        note=note,
    )
    # Respeta `redirect_to` si viene del listado, evita rebote por detalle
    target = safe_redirect_target(redirect_to, fallback=f"/opportunities/{opp_id}")
    return RedirectResponse(url=target, status_code=303)


_DEADLINE_VERDICTS = ("correcto", "incorrecto", "corregido")


@router.post("/opportunities/{opp_id}/deadline-feedback")
async def opportunity_deadline_feedback(
    opp_id: int,
    veredicto: Annotated[str, Form()],
    fecha_real: Annotated[str, Form()] = "",
    redirect_to: Annotated[str, Form()] = "",
    settings: Settings = Depends(get_settings_dep),
):
    """«¿Estaba bien el plazo?», al procesar la solicitud.

    Es el único punto del sistema que mide si el catálogo de regex y el respaldo
    LLM aciertan: quien pulsa esto acaba de abrir las bases. Sin él, las guardas
    de `deadline.llm` y los patrones de `deadline.rules` se ajustarían a ojo,
    que es como se llegó a mandar 24 avisos sin fecha.

    Un «correcto» promueve el plazo a origen `humano`, que gana a todo lo demás
    en `ORIGIN_PRECEDENCE`: desde ahí ninguna resolución automática lo pisa.
    """
    if veredicto not in _DEADLINE_VERDICTS:
        raise HTTPException(status_code=400, detail="veredicto inválido")

    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    corregida: date | None = None
    if fecha_real:
        try:
            corregida = date.fromisoformat(fecha_real)
        except ValueError:
            raise HTTPException(status_code=400, detail="fecha inválida") from None
    if veredicto == "corregido" and corregida is None:
        raise HTTPException(status_code=400, detail="falta la fecha corregida")
    if veredicto == "correcto" and opp.deadline is None:
        raise HTTPException(status_code=400, detail="no hay plazo que confirmar")

    # El registro va ANTES de escribir: si no, un «correcto» quedaría anotado
    # como acierto del origen `humano` que él mismo acaba de crear, y la
    # precisión de cada fuente saldría siempre del 100%.
    await DeadlineFeedbackRepo(settings.db_path).record(
        opp_id,
        veredicto=veredicto,
        deadline_juzgado=opp.deadline,
        origen_juzgado=opp.deadline_origin,
        confianza_juzgada=opp.deadline_confidence,
        fecha_real=corregida,
    )

    # Un «incorrecto» sin fecha alternativa NO borra el plazo: perder el dato no
    # arregla nada, y el correo ya lo enseña con su cita para poder juzgarlo.
    confirmada = corregida or (opp.deadline if veredicto == "correcto" else None)
    if confirmada is not None:
        await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(
                fecha=confirmada,
                origen="humano",
                confianza=1.0,
                evidencia="confirmada en el panel",
            ),
        )

    target = safe_redirect_target(redirect_to, fallback=f"/opportunities/{opp_id}")
    return RedirectResponse(url=target, status_code=303)


@router.post("/opportunities/{opp_id}/deadline-release")
async def opportunity_deadline_release(
    opp_id: int,
    settings: Settings = Depends(get_settings_dep),
):
    """«Dejar como aproximada»: deshace una fecha confirmada por error.

    La recalcula en el momento y, desde ahí, la revisión de cada noche la vuelve a
    llevar sola. Si ahora no se puede averiguar, queda sin confirmar hasta entonces.
    """
    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")
    if opp.entry_origin == "humano":
        raise HTTPException(status_code=400, detail="se dio de alta a mano: no hay de dónde recalcularla")
    if await repo.release_human_deadline(opp_id):
        await DeadlineFeedbackRepo(settings.db_path).forget(opp_id)
        opp = await repo.get_by_id(opp_id)
        assert opp is not None
        await refresh_deadlines(
            settings, [opp], today=datetime.now(UTC).date(), documents=True, timeout=20.0
        )
    return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)


@router.post("/opportunities/{opp_id}/build-starter")
async def opportunity_build_starter(
    opp_id: int,
    request: Request,
    settings: Settings = Depends(get_settings_dep),
):
    """Genera un starter doc según el form data:

    - `base_document_id` vacío → modo `from_outline`.
    - `base_document_id` con valor + `recurrent=1` → `from_previous_exact`.
    - `base_document_id` con valor + `recurrent=0` → `from_previous_analogous`.

    `sections` (multivaluado): lista de secciones a modificar / outlinedear.
    """
    if not settings.starter_enabled:
        # El panel ya no ofrece el botón, pero la ruta se cierra igual: un enlace
        # guardado o un reenvío del formulario no debe generar documentos con la
        # funcionalidad anunciada como no disponible.
        raise HTTPException(
            status_code=503,
            detail="Generación de documentos todavía no disponible "
            "(GRANT_STARTER_ENABLED=false)",
        )

    form = await request.form()
    base_id_raw = form.get("base_document_id") or ""
    recurrent = (form.get("recurrent") or "0").strip() == "1"
    sections = [s for s in form.getlist("sections") if s]
    raw_chunk_ids = form.getlist("reference_chunks")
    selected_chunk_ids: list[int] = []
    for raw in raw_chunk_ids:
        try:
            selected_chunk_ids.append(int(raw))
        except (TypeError, ValueError):
            continue

    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    settings.starter_dir.mkdir(parents=True, exist_ok=True)
    starter_repo = StarterDocRepo(settings.db_path)

    if base_id_raw:
        try:
            base_doc_id = int(base_id_raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="base_document_id inválido") from exc
        # Verify document exists.
        corpus = await CorpusRepo(settings.db_path).list_documents()
        if not any(d["id"] == base_doc_id for d in corpus):
            raise HTTPException(status_code=400, detail="corpus_document no existe")

        diff_summary = None
        mode = "from_previous_exact" if recurrent else "from_previous_analogous"
        if mode == "from_previous_exact" and opp.previous_year_match_id:
            old_pair = await get_convocatoria_text(opp.previous_year_match_id, settings.db_path)
            new_pair = await get_convocatoria_text(opp_id, settings.db_path)
            if old_pair and new_pair:
                diff_summary = summarize_changes(old_pair[1], new_pair[1])

        starter = await build_from_previous(
            opp,
            base_document_id=base_doc_id,
            sections_to_modify=sections,  # type: ignore[arg-type]
            mode=mode,  # type: ignore[arg-type]
            diff_summary=diff_summary,
            output_dir=settings.starter_dir,
            db_path=settings.db_path,
        )
    else:
        starter = await build_from_outline(
            opp,
            output_dir=settings.starter_dir,
            db_path=settings.db_path,
            sections=sections or None,  # type: ignore[arg-type]
            selected_chunk_ids=selected_chunk_ids or None,
        )

    starter_id = await starter_repo.insert(starter)

    # Si la opp aún estaba pending, la marcamos como preparing al generar starter.
    # Pasa por apply_triage como cualquier otra decisión: generar el documento es
    # aceptarla de hecho, y si no quedara registrada el historial tendría huecos.
    if opp.triaging_status == "pending":
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="preparing")

    return RedirectResponse(
        url=f"/starters/{starter_id}/download",
        status_code=303,
    )


@router.post("/opportunities/{opp_id}/draft")
async def opportunity_draft(
    opp_id: int,
    settings: Settings = Depends(get_settings_dep),
):
    """Lanza la generación del borrador con LLM en background.

    Devuelve 303 inmediatamente; la usuaria refresca la vista para ver progreso.
    El estado se persiste en `draft_runs.status`.
    """
    import asyncio

    from grant_radar.drafter.pipeline import draft_for_opportunity

    repo = OpportunityRepo(settings.db_path)
    opp = await repo.get_by_id(opp_id)
    if opp is None:
        raise HTTPException(status_code=404, detail="opportunity no existe")

    if not settings.drafter_enabled:
        raise HTTPException(
            status_code=503,
            detail="Drafter LLM desactivado (GRANT_DRAFTER_ENABLED=false)",
        )

    task = asyncio.create_task(
        draft_for_opportunity(opp, settings, force_regenerate=True)
    )
    _draft_tasks.add(task)
    task.add_done_callback(_draft_tasks.discard)
    return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)
