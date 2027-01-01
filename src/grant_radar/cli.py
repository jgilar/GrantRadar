"""CLI principal vía Typer.

Comandos M1:
- init-db: aplica migraciones SQLite.
- notify-test: envía email de prueba al destinatario configurado.
- crawl: ejecuta un crawler sin guardar (read-only inspección).
- run-once: pipeline completo discovery → filter → store → notify.
- serve: arranca FastAPI con /health y /metrics (M5 lo extiende).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from datetime import date as date_type
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from grant_radar.config.settings import get_settings, load_ong_profile, load_sources
from grant_radar.crawler.boe import build_boe_crawler
from grant_radar.crawler.ong_filter import filter_opportunity
from grant_radar.crawler.tavily import build_tavily_crawler
from grant_radar.notifier.smtp import build_smtp_notifier_from_settings
from grant_radar.observability.logging import setup_logging
from grant_radar.orchestrator import run_once
from grant_radar.storage.db import init_db

app = typer.Typer(
    name="grant-radar",
    help="Detecta subvenciones para una ONG, las evalúa, calcula sus plazos y avisa por correo.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

console = Console()


def _bootstrap() -> None:
    settings = get_settings()
    setup_logging(settings.log_level, settings.log_file)


@app.command("init-db")
def cmd_init_db() -> None:
    """Crea/migra la base de datos SQLite."""
    _bootstrap()
    settings = get_settings()
    asyncio.run(init_db(settings.db_path))
    console.print(f"[green]✓[/green] DB inicializada en [bold]{settings.db_path}[/bold]")


@app.command("notify-test")
def cmd_notify_test() -> None:
    """Envía un email de prueba a GRANT_NOTIFY_TO."""
    _bootstrap()
    settings = get_settings()
    if not settings.notify_to:
        console.print("[red]✗[/red] GRANT_NOTIFY_TO vacío en .env")
        raise typer.Exit(code=1)
    notifier = build_smtp_notifier_from_settings(settings)
    result = notifier.send_test()
    if result.success:
        console.print(f"[green]✓[/green] Email de prueba enviado a [bold]{settings.notify_to}[/bold]")
    else:
        console.print(f"[red]✗[/red] Error enviando email: {result.error}")
        raise typer.Exit(code=1)


@app.command("add-opportunity")
def cmd_add_opportunity(
    url: Annotated[str, typer.Option("--url", help="URL de la convocatoria.")],
    title: Annotated[str, typer.Option("--title", help="Título tal cual se quiera leer en el correo.")],
    deadline: Annotated[
        str | None,
        typer.Option("--deadline", help="Cierre YYYY-MM-DD. Omitir si no consta."),
    ] = None,
    organism: Annotated[str | None, typer.Option("--organism")] = None,
    amount_eur: Annotated[int | None, typer.Option("--amount-eur")] = None,
    note: Annotated[
        str, typer.Option("--note", help="Qué se sabe de ella y de dónde salió el plazo.")
    ] = "",
) -> None:
    """Da de alta a mano una convocatoria que el crawler no encuentra.

    Es el ÚNICO camino que escribe `entry_origin='humano'`, y por eso existe.
    Antes una alta a mano era un INSERT escrito a pelo contra SQLite (así entró
    ACCEDEMOS, la opp 170, el 13/08/2026), y con eso la marca de «esto lo metió
    una persona» dependía de acordarse de ponerla. La sección de abiertas y sin
    decidir se apoya en esa marca para dejarla entrar sin veredicto del gate, de
    modo que un alta a mano sin marcar volvería a perderse — que es justo el
    fallo que la sección viene a cerrar.

    El plazo, si se da, entra con origen `humano` y confianza 1.0: es el rango
    máximo de `ORIGIN_PRECEDENCE`, así que ningún automatismo posterior lo pisa.
    """
    _bootstrap()
    settings = get_settings()

    parsed_deadline = date_type.fromisoformat(deadline) if deadline else None

    async def _go() -> None:
        from grant_radar.crawler.base import Opportunity
        from grant_radar.crawler.dedupe import fingerprint as make_fingerprint
        from grant_radar.storage.repos import OpportunityRepo

        opp = Opportunity(
            fingerprint=make_fingerprint(url, title),
            source="manual",
            url=url,
            title=title,
            organism=organism,
            deadline=parsed_deadline,
            amount_eur=amount_eur,
            raw_text=note,
            detected_at=datetime.now(UTC),
            # El pre-filtro no la ha visto ni la va a ver: no viene de ninguna
            # pasada. Se marca como del perfil porque la decisión de que
            # interesa ya la ha tomado quien la está dando de alta.
            matches_ong_profile=True,
            profile_match_reason="Alta manual: la metió una persona",
            deadline_origin="humano" if parsed_deadline else "desconocido",
            deadline_confidence=1.0 if parsed_deadline else None,
            deadline_evidence=note or None,
            deadline_source_url=url if parsed_deadline else None,
            entry_origin="humano",
        )
        opp_id, is_new = await OpportunityRepo(settings.db_path).upsert(opp)
        estado = "dada de alta" if is_new else "ya existía (no se toca)"
        console.print(
            f"[green]✓[/green] opp [bold]{opp_id}[/bold] {estado} — {title}"
        )
        if not is_new:
            console.print(
                "  [yellow]![/yellow] `upsert` no reescribe una fila existente: "
                "si hay que corregirle el plazo, hazlo desde el panel."
            )

    asyncio.run(_go())


@app.command("crawl")
def cmd_crawl(
    source: Annotated[str, typer.Option("--source", help="boe | bdns | docm | tavily")] = "boe",
    target_date: Annotated[
        str | None,
        typer.Option("--date", help="Fecha YYYY-MM-DD (BOE | DOCM). Default: hoy."),
    ] = None,
    no_store: Annotated[bool, typer.Option("--no-store", help="No persiste en DB.")] = True,
    json_output: Annotated[bool, typer.Option("--json", help="Salida JSON.")] = False,
) -> None:
    """Ejecuta un crawler aislado y muestra resultados (read-only por defecto)."""
    _bootstrap()
    settings = get_settings()
    sources = load_sources()
    profile = load_ong_profile()

    parsed_date: date_type | None = None
    if target_date:
        parsed_date = date_type.fromisoformat(target_date)

    if source == "boe":
        crawler = build_boe_crawler(sources, target_date=parsed_date)
    elif source == "bdns":
        from grant_radar.crawler.bdns import build_bdns_crawler
        crawler = build_bdns_crawler(sources)
    elif source == "docm":
        from grant_radar.crawler.docm import build_docm_crawler
        crawler = build_docm_crawler(sources, target_date=parsed_date)
    elif source == "tavily":
        crawler = build_tavily_crawler(
            sources, settings.tavily_api_key, settings=settings
        )
    else:
        console.print(f"[red]✗[/red] Source desconocido: {source}")
        raise typer.Exit(code=1)

    if crawler is None:
        console.print(f"[yellow]⚠[/yellow] Source [bold]{source}[/bold] deshabilitado o sin API key.")
        raise typer.Exit(code=1)

    opportunities = asyncio.run(crawler.discover())

    # Aplicar filtro ONG (informativo)
    enriched: list[dict] = []
    for opp in opportunities:
        decision = filter_opportunity(opp, profile)
        enriched.append(
            {
                "title": opp.title,
                "source": opp.source,
                "url": opp.url,
                "organism": opp.organism,
                "matches": decision.matches,
                "reason": decision.reason,
                "warnings": decision.warnings,
            }
        )

    if json_output:
        print(json.dumps(enriched, ensure_ascii=False, indent=2))
        return

    table = Table(title=f"Crawl source={source} ({len(enriched)} resultados)")
    table.add_column("Match", style="bold")
    table.add_column("Título", overflow="fold", max_width=60)
    table.add_column("Organismo", overflow="fold", max_width=30)
    table.add_column("Razón", overflow="fold", max_width=40)
    for item in enriched:
        flag = "[green]✓[/green]" if item["matches"] else "[red]✗[/red]"
        table.add_row(
            flag,
            item["title"],
            item["organism"] or "—",
            item["reason"],
        )
    console.print(table)
    matched = sum(1 for i in enriched if i["matches"])
    console.print(f"[bold]{matched}/{len(enriched)}[/bold] matchean perfil ONG")

    if not no_store:
        console.print("[yellow]⚠[/yellow] --no-store es default. Usa `run-once` para persistir.")


@app.command("docm-backfill")
def cmd_docm_backfill(
    days: Annotated[
        int,
        typer.Option("--days", help="Días hacia atrás desde hoy. Ignorado si hay --desde."),
    ] = 180,
    desde: Annotated[
        str | None, typer.Option("--desde", help="Primer día YYYY-MM-DD (incluido).")
    ] = None,
    hasta: Annotated[
        str | None, typer.Option("--hasta", help="Último día YYYY-MM-DD. Default: hoy.")
    ] = None,
    delay: Annotated[
        float | None,
        typer.Option("--delay", help="Segundos entre peticiones al DOCM."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Vuelve a pedir los días que ya constan."),
    ] = False,
) -> None:
    """Rellena hacia atrás el archivo de sumarios del DOCM.

    Es lo que hace utilizable la vía determinista de la fecha de publicación:
    `deadline.archive` solo puede responder por los días que estén archivados, y
    antes de esto solo se archivaba el día que corría el run. El tramo por
    defecto (180 días) es el mismo `publication.MAX_AGE_DAYS`: más atrás, ningún
    plazo relativo contado desde esa publicación sigue abierto.

    Un GET por día, secuencial y espaciado: son peticiones a una sede pública y
    no hay ninguna prisa que justifique paralelizarlas. Lo ya archivado se
    salta, así que repetir el comando no cuesta ni una petición.
    """
    from datetime import timedelta

    from grant_radar.crawler.docm import BACKFILL_MIN_INTERVAL_SECONDS

    _bootstrap()
    settings = get_settings()

    fin = date_type.fromisoformat(hasta) if hasta else date_type.today()
    inicio = (
        date_type.fromisoformat(desde) if desde else fin - timedelta(days=days - 1)
    )
    if inicio > fin:
        console.print("[red]✗[/red] --desde es posterior a --hasta.")
        raise typer.Exit(code=2)

    asyncio.run(
        _docm_backfill(
            inicio,
            fin,
            delay if delay is not None else BACKFILL_MIN_INTERVAL_SECONDS,
            force,
            settings.db_path,
        )
    )


async def _docm_backfill(
    desde: date_type,
    hasta: date_type,
    delay: float,
    force: bool,
    db_path: Path,
) -> None:
    from grant_radar.crawler.docm import Sumario, backfill_sumarios
    from grant_radar.storage.repos import DOCMSumarioRepo

    repo = DOCMSumarioRepo(db_path)
    ya = [] if force else await repo.fechas_archivadas()
    total = (hasta - desde).days + 1
    console.print(
        f"[bold]{desde} → {hasta}[/bold] ({total} días, "
        f"{len([f for f in ya if desde <= f <= hasta])} ya archivados)"
    )

    def progreso(fecha: date_type, sumario: Sumario | None, error: str | None) -> None:
        if error is not None:
            console.print(f"  [red]✗[/red] {fecha} {error[:80]}")

    report = await backfill_sumarios(
        repo,
        desde=desde,
        hasta=hasta,
        ya_archivadas=ya,
        delay=delay,
        on_day=progreso,
    )

    table = Table(title="backfill DOCM")
    table.add_column("qué")
    table.add_column("n", style="bold")
    table.add_row("días pedidos", str(report.pedidos))
    table.add_row("boletines archivados", str(report.con_edicion))
    table.add_row("días sin edición", str(report.sin_edicion))
    table.add_row("saltados (ya estaban)", str(report.saltados))
    table.add_row("errores", str(len(report.errores)))
    table.add_row("segundos", f"{report.segundos:.1f}")
    console.print(table)
    if report.abortado:
        console.print(
            "[red]✗[/red] abortado por fallos seguidos: lo traído queda archivado, "
            "vuelve a lanzarlo cuando el DOCM responda."
        )


@app.command("run-once")
def cmd_run_once(
    only_source: Annotated[
        str | None,
        typer.Option(
            "--source",
            help="Solo este source (boe|bdns|docm|watchers|tavily). Default: todos.",
        ),
    ] = None,
    notify: Annotated[bool, typer.Option("--notify/--no-notify", help="Envía email con nuevas.")] = True,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="No persiste ni notifica.")] = False,
    search: Annotated[
        bool | None,
        typer.Option(
            "--search/--no-search",
            help="Fuerza incluir o excluir el search web (por defecto, GRANT_SEARCH_DAYS).",
        ),
    ] = None,
) -> None:
    """Pipeline completo: discovery → pre-filtro → gate → store → notify."""
    _bootstrap()
    settings = get_settings()
    result = asyncio.run(
        run_once(
            settings,
            only_source=only_source,
            notify=notify,
            dry_run=dry_run,
            include_search=search,
        )
    )
    table = Table(title="run-once result")
    table.add_column("métrica")
    table.add_column("valor", style="bold")
    table.add_row("Descubiertas", str(result.discovered))
    table.add_row("Matchean perfil ONG", str(result.matching_profile))
    table.add_row("Evaluadas por el gate", str(result.gated))
    table.add_row("Notificables", str(result.notifiable))
    table.add_row("Pistas", str(result.hints))
    table.add_row("Requests LLM", str(result.gate_requests))
    table.add_row("Nuevas en DB", str(result.new_in_db))
    if result.gate_unavailable:
        table.add_row("[yellow]Gate LLM[/yellow]", "[yellow]NO DISPONIBLE[/yellow]")
    if result.unevaluated:
        table.add_row("Sin evaluar", str(len(result.unevaluated)))
    table.add_row("Notificación enviada", "✓" if result.notification_sent else "✗")
    if result.notification_error:
        table.add_row("Error notif.", result.notification_error)
    console.print(table)


@app.command("reevaluate")
def cmd_reevaluate(
    limit: Annotated[int, typer.Option("--limit", help="Máximo de opportunities a reprocesar.")] = 500,
    render_email: Annotated[
        str | None,
        typer.Option("--render-email", help="Escribe el email resultante a este fichero (NO lo envía)."),
    ] = None,
    render_before: Annotated[
        str | None,
        typer.Option("--render-before", help="Escribe el email ANTIGUO (criterio de keywords) a este fichero."),
    ] = None,
    store: Annotated[bool, typer.Option("--store/--no-store", help="Persiste los veredictos.")] = True,
    escalate: Annotated[
        bool,
        typer.Option("--escalate/--no-escalate", help="Re-pregunta individualmente los ambiguos."),
    ] = True,
    solo_pendientes: Annotated[
        bool,
        typer.Option(
            "--solo-pendientes",
            help="Solo lo abierto y sin decidir que ningún modelo ha evaluado: sin "
            "veredicto, o con el determinista del gate caído. No toca las altas a mano.",
        ),
    ] = False,
) -> None:
    """Re-evalúa por el pipeline nuevo lo que ya está en la DB.

    NUNCA envía correo: solo renderiza. Sirve para medir el antes/después
    sobre lo sembrado antes de dejar que nada llegue a la destinataria.

    Ojo: guarda por defecto, y sin `--solo-pendientes` sobrescribe también los
    veredictos que ya eran buenos.
    """
    _bootstrap()
    asyncio.run(
        _reevaluate(
            limit=limit,
            render_email=render_email,
            render_before=render_before,
            store=store,
            escalate=escalate,
            solo_pendientes=solo_pendientes,
        )
    )


async def _reevaluate(
    *,
    limit: int,
    render_email: str | None,
    render_before: str | None,
    store: bool,
    escalate: bool,
    solo_pendientes: bool = False,
) -> None:
    from pathlib import Path

    from grant_radar.crawler.bdns import refresh_registries
    from grant_radar.gate.batch import (
        escalate_ambiguous,
        evaluate,
        item_from_opportunity,
    )
    from grant_radar.gate.cascade_builder import build_gate_cascade
    from grant_radar.gate.pending import load_pending
    from grant_radar.gate.prefilter import prefilter
    from grant_radar.gate.schema import (
        failed_criteria,
        is_notifiable,
        is_relevant,
        select_hints,
    )
    from grant_radar.notifier.smtp import opportunity_to_dict
    from grant_radar.notifier.templates import render_new_opportunities_text
    from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo

    settings = get_settings()
    profile = load_ong_profile()
    repo = OpportunityRepo(settings.db_path)
    verdict_repo = GateVerdictRepo(settings.db_path)

    if solo_pendientes:
        opportunities, previos = await load_pending(
            settings.db_path, today=datetime.now(UTC).date(), limit=limit
        )
        console.print(
            f"[bold]{len(opportunities)}[/bold] pendientes de un modelo: "
            f"{len(opportunities) - len(previos)} sin veredicto y "
            f"{len(previos)} con el determinista"
        )
        # El registro no se guarda en la base, y sin él el modelo no sabe quién
        # puede pedir la ayuda.
        await refresh_registries(opportunities)
    else:
        opportunities = await repo.list_all(limit=limit)
        console.print(f"[bold]{len(opportunities)}[/bold] opportunities en la DB")

    # ── ANTES: el criterio de la fase 1 (keywords) ──
    old_notifiable = [
        o for o in opportunities if filter_opportunity(o, profile).matches
    ]
    console.print(f"Criterio antiguo (keywords): [yellow]{len(old_notifiable)}[/yellow] notificables")
    if render_before:
        Path(render_before).write_text(
            render_new_opportunities_text([opportunity_to_dict(o) for o in old_notifiable]),
            encoding="utf-8",
        )
        console.print(f"  → email antiguo escrito en {render_before}")

    # ── DESPUÉS: pre-filtro + gate ──
    candidates, stats = prefilter(list(opportunities), profile)
    console.print(
        f"Pre-filtro: {stats.total} → [bold]{stats.kept}[/bold] "
        f"(dominio {stats.dropped_domain}, antiguos {stats.dropped_stale}, "
        f"otras CCAA {stats.dropped_other_region}, keywords {stats.dropped_keywords})"
    )

    cascade = build_gate_cascade(settings)
    if cascade is None:
        console.print("[red]✗[/red] No hay ninguna pata de la cascada configurable")
        raise typer.Exit(code=1)

    items = [item_from_opportunity(o) for o in candidates]
    outcome = await evaluate(items, cascade, profile)
    if escalate and not outcome.exhausted:
        outcome = await escalate_ambiguous(outcome, items, cascade, profile)

    if outcome.exhausted:
        console.print("[red]✗[/red] La cascada se agotó — resultado parcial")

    by_fp = {o.fingerprint: o for o in candidates}
    notifiable = [
        by_fp[fp] for fp, v in outcome.verdicts.items()
        if is_notifiable(v) and fp in by_fp
    ]
    hints = [
        by_fp[h.item_id] for h in select_hints(list(outcome.verdicts.values()))
        if h.item_id in by_fp
    ]

    table = Table(title="reevaluate")
    table.add_column("métrica")
    table.add_column("valor", style="bold")
    table.add_row("En DB", str(len(opportunities)))
    table.add_row("Notificables ANTES (keywords)", str(len(old_notifiable)))
    table.add_row("Pasan pre-filtro", str(stats.kept))
    table.add_row("Veredictos del gate", str(len(outcome.verdicts)))
    table.add_row("Notificables AHORA", str(len(notifiable)))
    table.add_row("Pistas", str(len(hints)))
    table.add_row("Requests LLM", str(outcome.requests))
    table.add_row("Sin evaluar", str(len(outcome.unevaluated)))
    console.print(table)

    if solo_pendientes:
        # Con `is_relevant` y no `is_notifiable`: es la regla de la sección de
        # abiertas, que mira el plazo de hoy y no el que vio el modelo.
        for opp in candidates:
            antes = previos.get(opp.id) if opp.id else None
            ahora = outcome.verdicts.get(opp.fingerprint)
            if ahora is None:
                estado = "SIGUE SIN EVALUAR"
            elif is_relevant(ahora, min_encaje=settings.min_encaje):
                estado = "QUEDA"
            else:
                fallos = failed_criteria(ahora, min_encaje=settings.min_encaje)
                estado = f"fuera ({', '.join(fallos)})"
            origen = antes.origen if antes else "sin veredicto"
            print(f"  {estado} · antes: {origen} · [{opp.source}] {opp.title}")

    if store:
        stored = 0
        for opp in candidates:
            verdict = outcome.verdicts.get(opp.fingerprint)
            if verdict is not None and opp.id is not None:
                await verdict_repo.upsert(opp.id, verdict)
                stored += 1
        console.print(f"  → {stored} veredictos persistidos")

    if render_email:
        text = render_new_opportunities_text(
            [opportunity_to_dict(o, outcome.verdicts.get(o.fingerprint)) for o in notifiable],
            hints=[
                opportunity_to_dict(o, outcome.verdicts.get(o.fingerprint)) for o in hints
            ],
        )
        Path(render_email).write_text(text, encoding="utf-8")
        console.print(f"  → email nuevo escrito en {render_email}")


@app.command("resolve-deadlines")
def cmd_resolve_deadlines(
    limit: Annotated[int, typer.Option("--limit", help="Máximo de convocatorias a revisar.")] = 100,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Ignora el documento cacheado y vuelve a bajarlo, probando otra URL.",
        ),
    ] = False,
    rederive: Annotated[
        bool,
        typer.Option(
            "--rederive",
            help="Re-deriva con el catálogo de hoy sobre la evidencia YA "
            "descargada, y corrige o retira el plazo deducido que ya no se "
            "sostenga. No toca lo confirmado a mano ni lo del registro.",
        ),
    ] = False,
    only_unknown: Annotated[
        bool,
        typer.Option("--only-unknown/--all", help="Solo las que siguen sin plazo fiable."),
    ] = True,
    store: Annotated[bool, typer.Option("--store/--no-store", help="Persiste el resultado.")] = True,
) -> None:
    """Vuelve a resolver el plazo de lo que ya está en la DB.

    Dos palancas distintas, y no se pueden combinar:

    - `--force` desconfía del DOCUMENTO: se salta la caché, vuelve a bajarlo y
      prueba la siguiente URL de la lista. Es para el atasco que dejó la caché
      sin caducidad, cuando lo cacheado son las bases reguladoras —que remiten a
      la convocatoria para el plazo—.
    - `--rederive` desconfía del CATÁLOGO: re-deriva desde cero sobre la
      evidencia que ya hay, sin arrancar de la fecha guardada, y escribe lo que
      salga hoy encima de lo deducido — lo sustituye si sale otra fecha, lo
      retira si no sale ninguna. Es para después de arreglar una guarda.
      Desconfiar de lo guardado no llega a lo que no dedujo el sistema: un plazo
      `humano` o `registro` no lo cambia ni lo borra esta pasada.

    Juntas se destruyen: bajar un documento DISTINTO y a la vez descartar lo que
    sabíamos retira fechas buenas deducidas del documento anterior. Pasó: veinte
    plazos correctos borrados de una pasada. Por eso el comando las rechaza
    juntas en vez de confiar en que uno se acuerde.

    Descarga documentos de sedes públicas reales, así que va con el espaciado
    por host de la fase 4.5 y NO se lanza sin querer.
    """
    if force and rederive:
        console.print(
            "[red]--force y --rederive no se combinan.[/red] `--force` baja otro "
            "documento y `--rederive` descarta lo que ya sabíamos: juntas retiran "
            "plazos buenos deducidos del documento anterior.\n"
            "Primero `--force` para conseguir el documento bueno; después "
            "`--rederive` para re-derivar sobre él."
        )
        raise typer.Exit(code=2)
    _bootstrap()
    asyncio.run(
        _resolve_deadlines(
            limit=limit, force=force, rederive=rederive,
            only_unknown=only_unknown, store=store,
        )
    )


async def _resolve_deadlines(
    *, limit: int, force: bool, rederive: bool, only_unknown: bool, store: bool
) -> None:
    from grant_radar.crawler.bdns import refresh_registries
    from grant_radar.deadline.resolver import apply as apply_deadline
    from grant_radar.deadline.resolver import resolve_deadlines
    from grant_radar.gate.cascade_builder import build_gate_cascade
    from grant_radar.storage.repos import OpportunityRepo

    settings = get_settings()
    repo = OpportunityRepo(settings.db_path)

    todas = await repo.list_all(limit=limit)
    objetivo = [
        o for o in todas
        if not only_unknown or o.deadline_origin in ("desconocido", "llm")
    ]
    console.print(
        f"[bold]{len(objetivo)}[/bold] de {len(todas)} convocatorias a revisar"
        + (" [yellow](--force: se ignora la caché)[/yellow]" if force else "")
    )
    if not objetivo:
        return

    # Lo leído de la base de datos llega SIN `registry`: no se persiste porque el
    # registro es la fuente de verdad. Sin él no hay `documentos[]` ni
    # `bases_url` que probar y la única URL que queda es la ficha de BDNS, que no
    # lleva PDF — así se quedó la primera pasada, con 0 documentos de 70. Se pide
    # otra vez el detalle antes de resolver, que además trae `fechaFinSolicitud`
    # y `textFin` si los han rellenado desde que se descubrió.
    repobladas = await refresh_registries(objetivo)
    if repobladas:
        console.print(f"  → registro repoblado en [bold]{repobladas}[/bold]")

    # `--rederive` rehace la resolución desde cero: no arranca de la fecha ya
    # guardada. Si no, es circular —lo almacenado compite consigo mismo y `better`
    # lo conserva—, y entonces arreglar el catálogo no limpia lo que escribió la
    # versión con el fallo. Es lo que pasó con cuatro periodos de ejecución
    # colados como plazos: las guardas nuevas los rechazaban y seguían en la base.
    #
    # Va SEPARADO de `--force` a propósito: ver el docstring del comando.
    resolved, stats = await resolve_deadlines(
        objetivo,
        settings=settings,
        cascade=build_gate_cascade(settings) if settings.gate_enabled else None,
        force_refresh=force,
        ignore_current=rederive,
    )

    table = Table(title="plazos")
    table.add_column("origen")
    table.add_column("n", style="bold")
    for clave, valor in stats.as_dict().items():
        table.add_row(clave, str(valor))
    console.print(table)

    if not store:
        console.print("  → --no-store: nada persistido")
        return

    cambiadas = 0
    retiradas = 0
    for opp in objetivo:
        outcome = resolved.get(opp.fingerprint)
        if outcome is None or opp.id is None:
            continue
        # Re-derivar desde cero y no encontrar nada es una CONCLUSIÓN, no un
        # hueco: significa que con el catálogo de hoy esa fecha no se sostiene.
        # Solo se retira lo que dedujo el sistema; `humano` y `registro` los
        # protege el propio SQL de `clear_deadline`.
        if rederive and not outcome.is_known and opp.deadline is not None:
            if await repo.clear_deadline(opp.id):
                console.print(
                    f"  → #{opp.id} retirada {opp.deadline} "
                    f"({opp.deadline_origin}): ya no se sostiene"
                )
                retiradas += 1
            continue
        # La otra mitad del mismo razonamiento, para cuando la re-derivación no
        # se queda sin fecha sino que devuelve OTRA. `ignore_current` quitó la
        # circularidad dentro de la resolución, pero al persistir volvía a
        # entrar: `better` reintroduce lo guardado como competidor, y una fecha
        # falsa de rango alto se defiende sola de la buena. Las opps 56 y 57
        # tenían un periodo de justificación como `texto` tapando la cláusula
        # buena, `derivado`: el catálogo las rechazaba y la base seguía con el
        # 15/12. Re-derivar es desconfiar de lo guardado, así que lo sustituye —
        # con el mismo límite que la retirada: solo lo que dedujo el sistema.
        anterior = (opp.deadline, opp.deadline_origin)
        if apply_deadline(
            opp, outcome, today=date_type.today(), replace_deduced=rederive
        ):
            await repo.update_deadline(
                opp.id, resolved=outcome, replace_deduced=rederive
            )
            if rederive and anterior[0] is not None and anterior[0] != opp.deadline:
                console.print(
                    f"  → #{opp.id} {anterior[0]} ({anterior[1]}) → "
                    f"{opp.deadline} ({opp.deadline_origin}): re-derivada"
                )
            cambiadas += 1
    console.print(f"  → {cambiadas} plazos actualizados")
    if retiradas:
        console.print(f"  → {retiradas} plazos retirados por no sostenerse")


@app.command("ingest-corpus")
def cmd_ingest_corpus(
    corpus_dir: Annotated[
        str | None,
        typer.Argument(help="Directorio con PDFs/DOCX/ODT. Default: GRANT_CORPUS_DIR."),
    ] = None,
) -> None:
    """Indexa el corpus en SQLite + FTS5 (idempotente por sha256)."""
    _bootstrap()
    settings = get_settings()
    from pathlib import Path as _Path

    from grant_radar.corpus.ingest import ingest_corpus

    target = _Path(corpus_dir) if corpus_dir else settings.corpus_dir
    asyncio.run(init_db(settings.db_path))
    result = asyncio.run(ingest_corpus(target, settings.db_path))

    table = Table(title=f"ingest-corpus result ({target})")
    table.add_column("métrica")
    table.add_column("valor", style="bold")
    table.add_row("Ficheros vistos", str(result.files_seen))
    table.add_row("Indexados (nuevo o re-procesado)", str(result.ingested))
    table.add_row("Saltados (sin cambios)", str(result.skipped_unchanged))
    table.add_row("Fallidos", str(result.failed))
    console.print(table)
    if result.errors:
        console.print("[yellow]Errores:[/yellow]")
        for path, err in result.errors[:10]:
            console.print(f"  - {path}: {err}")


@app.command("search")
def cmd_search(
    query: Annotated[str, typer.Argument(help="Query natural")],
    section: Annotated[
        str | None,
        typer.Option("--section", help="Filtra por sección (entidad|mision|proyecto|...)"),
    ] = None,
    k: Annotated[int, typer.Option("--k", help="Top-K")] = 10,
    docs: Annotated[
        bool,
        typer.Option("--docs", help="Devolver documentos completos en lugar de chunks."),
    ] = False,
) -> None:
    """Búsqueda BM25 sobre el corpus indexado."""
    _bootstrap()
    settings = get_settings()
    from grant_radar.corpus.fts import CorpusRepo

    repo = CorpusRepo(settings.db_path)

    if docs:
        hits = asyncio.run(repo.search_documents(query, k=k))
        if not hits:
            console.print("[yellow]Sin resultados.[/yellow]")
            return
        table = Table(title=f"Documentos relevantes (top-{k})")
        table.add_column("Score", style="bold")
        table.add_column("Año")
        table.add_column("Título / Fichero", overflow="fold", max_width=70)
        table.add_column("Organismo", overflow="fold", max_width=30)
        table.add_column("# chunks", justify="right")
        for hit in hits:
            table.add_row(
                f"{hit.score:.2f}",
                str(hit.year or "—"),
                hit.title or hit.file_path,
                hit.organism or "—",
                str(hit.n_matching_chunks),
            )
        console.print(table)
    else:
        sections = [section] if section else None  # type: ignore[list-item]
        hits = asyncio.run(repo.search_chunks(query, sections=sections, k=k))  # type: ignore[arg-type]
        if not hits:
            console.print("[yellow]Sin resultados.[/yellow]")
            return
        table = Table(title=f"Chunks relevantes (top-{k})")
        table.add_column("Score", style="bold")
        table.add_column("Sección")
        table.add_column("Doc")
        table.add_column("Fragmento", overflow="fold", max_width=80)
        for hit in hits:
            preview = hit.text[:200] + ("…" if len(hit.text) > 200 else "")
            doc_label = f"{hit.document_year or '—'}/{hit.document_title or hit.document_id}"
            table.add_row(
                f"{hit.bm25_score:.2f}",
                hit.section_label,
                doc_label,
                preview,
            )
        console.print(table)


@app.command("track-status")
def cmd_track_status() -> None:
    """Lista los trackers configurados y su última detección."""
    _bootstrap()
    settings = get_settings()
    from grant_radar.config.settings import tracker_yaml_path
    from grant_radar.tracker.recurring import (
        TrackerStateRepo,
        load_tracker_entries,
    )

    entries = load_tracker_entries(tracker_yaml_path())
    state_repo = TrackerStateRepo(settings.db_path)
    states = asyncio.run(state_repo.list_all())
    state_by_key = {s.tracker_key: s for s in states}

    table = Table(title=f"Trackers configurados ({len(entries)})")
    table.add_column("Key", overflow="fold", max_width=35)
    table.add_column("Activo")
    table.add_column("Nombre", overflow="fold", max_width=40)
    table.add_column("Último año")
    table.add_column("Última detección")
    for entry in entries:
        s = state_by_key.get(entry.tracker_key)
        last_year = str(s.last_known_year) if s and s.last_known_year else "—"
        last_seen = s.last_seen_at.date().isoformat() if s and s.last_seen_at else "—"
        flag = "[green]✓[/green]" if entry.enabled else "[red]✗[/red]"
        table.add_row(entry.tracker_key, flag, entry.name, last_year, last_seen)
    console.print(table)


@app.command("diff-convocatoria")
def cmd_diff_convocatoria(
    new_id: Annotated[int, typer.Argument(help="Opportunity ID de la convocatoria nueva")],
    old_id: Annotated[int, typer.Argument(help="Opportunity ID de la convocatoria del año pasado")],
) -> None:
    """Compara dos convocatorias (descarga PDFs si hace falta) y muestra el resumen de cambios."""
    _bootstrap()
    settings = get_settings()
    from grant_radar.crawler.extractor import (
        extract_convocatoria_pdf,
        get_convocatoria_text,
    )
    from grant_radar.diff_engine.change_summary import summarize_changes
    from grant_radar.storage.repos import OpportunityRepo

    repo = OpportunityRepo(settings.db_path)

    async def _go() -> None:
        new_opp = await repo.get_by_id(new_id)
        old_opp = await repo.get_by_id(old_id)
        if not new_opp or not old_opp:
            console.print("[red]✗[/red] Alguna opportunity no existe.")
            raise typer.Exit(code=1)

        # Asegurar que ambos PDFs estén extraídos.
        for opp in (new_opp, old_opp):
            existing = await get_convocatoria_text(opp.id, settings.db_path)  # type: ignore[arg-type]
            if existing is None:
                console.print(f"[cyan]Descargando PDF de convocatoria #{opp.id}...[/cyan]")
                await extract_convocatoria_pdf(
                    opp,
                    db_path=settings.db_path,
                    convocatorias_dir=settings.convocatorias_dir,
                )

        new_text_pair = await get_convocatoria_text(new_id, settings.db_path)
        old_text_pair = await get_convocatoria_text(old_id, settings.db_path)
        if not new_text_pair or not old_text_pair:
            console.print("[red]✗[/red] No se pudo extraer texto de uno o ambos PDFs.")
            raise typer.Exit(code=1)

        diff = summarize_changes(old_text_pair[1], new_text_pair[1])
        console.print(f"[bold cyan]Resumen de cambios (#{old_id} → #{new_id}):[/bold cyan]")
        console.print(diff.summary_human)

    asyncio.run(_go())


@app.command("build-starter")
def cmd_build_starter(
    opportunity_id: Annotated[int, typer.Argument(help="ID de la opportunity")],
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            help="from_previous_exact | from_previous_analogous | from_outline",
        ),
    ] = "from_outline",
    base_document_id: Annotated[
        int | None,
        typer.Option("--base-doc", help="ID corpus_documents para clonar (modos previous_*)"),
    ] = None,
    sections: Annotated[
        str | None,
        typer.Option(
            "--sections",
            help="Secciones a modificar separadas por coma (e.g. 'mision,presupuesto')",
        ),
    ] = None,
) -> None:
    """Genera un starter DOCX para una opportunity en uno de los tres modos."""
    _bootstrap()
    settings = get_settings()
    from grant_radar.starter.from_outline import build_from_outline
    from grant_radar.starter.from_previous import build_from_previous
    from grant_radar.storage.repos import OpportunityRepo, StarterDocRepo

    sections_list: list[str] = (
        [s.strip() for s in sections.split(",") if s.strip()] if sections else []
    )

    async def _go() -> None:
        repo = OpportunityRepo(settings.db_path)
        opp = await repo.get_by_id(opportunity_id)
        if opp is None:
            console.print(f"[red]✗[/red] Opportunity #{opportunity_id} no existe.")
            raise typer.Exit(code=1)

        settings.starter_dir.mkdir(parents=True, exist_ok=True)

        if mode in ("from_previous_exact", "from_previous_analogous"):
            if base_document_id is None:
                console.print(
                    "[red]✗[/red] Se requiere --base-doc para from_previous_*."
                )
                raise typer.Exit(code=1)
            diff_summary = None
            # Si hay un previous_year_match_id en la opp y mode=exact, intentar
            # reconstruir el diff entre PDFs si están descargados.
            if mode == "from_previous_exact" and opp.previous_year_match_id:
                from grant_radar.crawler.extractor import get_convocatoria_text
                from grant_radar.diff_engine.change_summary import summarize_changes

                old_pair = await get_convocatoria_text(
                    opp.previous_year_match_id, settings.db_path
                )
                new_pair = await get_convocatoria_text(opportunity_id, settings.db_path)
                if old_pair and new_pair:
                    diff_summary = summarize_changes(old_pair[1], new_pair[1])
            starter = await build_from_previous(
                opp,
                base_document_id=base_document_id,
                sections_to_modify=sections_list,  # type: ignore[arg-type]
                mode=mode,  # type: ignore[arg-type]
                diff_summary=diff_summary,
                output_dir=settings.starter_dir,
                db_path=settings.db_path,
            )
        elif mode == "from_outline":
            starter = await build_from_outline(
                opp,
                output_dir=settings.starter_dir,
                db_path=settings.db_path,
                sections=sections_list or None,  # type: ignore[arg-type]
            )
        else:
            console.print(f"[red]✗[/red] Modo desconocido: {mode}")
            raise typer.Exit(code=1)

        starter_repo = StarterDocRepo(settings.db_path)
        starter_id = await starter_repo.insert(starter)
        console.print(
            f"[green]✓[/green] Starter doc #{starter_id} en "
            f"[bold]{starter.docx_path}[/bold]"
        )

    asyncio.run(_go())


@app.command("watch-corpus")
def cmd_watch_corpus(
    inbox: Annotated[
        str | None,
        typer.Option("--inbox", help="Carpeta inbox (default /var/corpus_inbox)."),
    ] = None,
) -> None:
    """Vigila el inbox del corpus (WebDAV + Syncthing) y reindexa al detectar cambios."""
    _bootstrap()
    settings = get_settings()
    from pathlib import Path as _Path

    from grant_radar.corpus_inbox.watcher import run_watcher_until_signal

    inbox_path = _Path(inbox) if inbox else _Path("/var/corpus_inbox")
    if not inbox_path.exists():
        console.print(
            f"[yellow]⚠[/yellow] Inbox [bold]{inbox_path}[/bold] no existe; lo creo."
        )
        inbox_path.mkdir(parents=True, exist_ok=True)
    asyncio.run(init_db(settings.db_path))
    console.print(
        f"[green]✓[/green] Vigilando [bold]{inbox_path}[/bold] → "
        f"reindexa a [bold]{settings.corpus_dir}[/bold]. Ctrl-C para parar."
    )
    asyncio.run(
        run_watcher_until_signal(inbox_path, settings.corpus_dir, settings.db_path)
    )


@app.command("draft")
def cmd_draft(
    opp_id: Annotated[int, typer.Option("--opp-id", help="ID de la opportunity")],
    force: Annotated[
        bool,
        typer.Option("--force", help="Regenerar aunque ya exista un borrador"),
    ] = False,
) -> None:
    """Genera (o regenera) un borrador con LLM (Ollama) para una opp.

    Requiere que `GRANT_DRAFTER_ENABLED=true` y que el contenedor Ollama tenga
    el modelo configurado en `GRANT_OLLAMA_MODEL` ya descargado.
    """
    _bootstrap()
    settings = get_settings()

    from grant_radar.drafter.pipeline import draft_for_opportunity
    from grant_radar.storage.repos import OpportunityRepo

    async def _run() -> None:
        await init_db(settings.db_path)
        repo = OpportunityRepo(settings.db_path)
        opp = await repo.get_by_id(opp_id)
        if opp is None:
            console.print(f"[red]✗[/red] Opportunity {opp_id} no existe.")
            raise typer.Exit(1)
        console.print(f"Drafting [bold]{opp.title[:60]}…[/bold]")
        result = await draft_for_opportunity(opp, settings, force_regenerate=force)
        if result.status == "ok":
            console.print(f"[green]✓[/green] Borrador en {result.output_path}")
            console.print(
                f"  Métricas: {result.metrics['applied']} cambios aplicados, "
                f"{result.metrics['skipped_no_match']} no localizados, "
                f"{result.metrics['kept']} secciones intactas."
            )
        else:
            console.print(f"[red]✗[/red] {result.status}: {result.error}")
            raise typer.Exit(1)

    asyncio.run(_run())


@app.command("serve")
def cmd_serve(
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    no_scheduler: Annotated[
        bool,
        typer.Option("--no-scheduler", help="No arrancar el scheduler diario"),
    ] = False,
) -> None:
    """Arranca FastAPI con la dashboard + scheduler diario."""
    _bootstrap()
    settings = get_settings()
    import uvicorn

    from grant_radar.api.app import build_app

    asyncio.run(init_db(settings.db_path))
    fastapi_app = build_app(settings, enable_scheduler=not no_scheduler)
    uvicorn.run(
        fastapi_app,
        host=host or settings.api_host,
        port=port or settings.api_port,
        log_level=settings.log_level.lower(),
    )


#: Se imprime al pie de `triage-stats` y viaja en el `--json`. Está duplicado a
#: propósito respecto al docstring del comando: quien mira la tabla no lee el
#: docstring, y leer una tasa de aprobación alta como «el sistema va bien» es
#: exactamente el error que esta advertencia existe para evitar.
TRIAGE_STATS_CAVEAT = (
    "Esto mide precisión, no cobertura. Solo aparece aquí lo que el pipeline llegó "
    "a enseñar: de las convocatorias que nunca detectó no queda rastro, ni en esta "
    "tabla ni en ninguna otra. Ya ha pasado — la convocatoria que mejor encajaba "
    "del catálogo no salía porque un filtro anterior la tiraba, y ninguna métrica "
    "de triaje lo habría delatado. Para la cobertura hay que mirar el PrefilterStats "
    "de gate/prefilter.py, que es donde mueren las que no llegan al panel."
)


@app.command("triage-stats")
def cmd_triage_stats(
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Solo decisiones desde esta fecha (YYYY-MM-DD). Las pendientes "
            "quedan fuera: no tienen fecha de decisión.",
        ),
    ] = None,
    min_encaje: Annotated[
        float | None,
        typer.Option("--min-encaje", help="Umbral de «encaje alto». Por defecto, el del gate."),
    ] = None,
    limit: Annotated[
        int, typer.Option("--limit", help="Cuántas descartadas de encaje alto listar")
    ] = 10,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Cruza las decisiones de triaje con lo que predijo el evaluador.

    Responde a dos cosas: si el `encaje_perfil` del gate anticipa lo que la usuaria
    acepta, y qué motivo de descarte se repite en convocatorias a las que el gate dio
    encaje alto. Lo segundo es lo accionable, porque señala si hay que tocar
    config/ong_profile.yaml o el prompt de gate/prompt.py.

    Mide precisión, no cobertura. Solo aparece aquí lo que el pipeline llegó a
    enseñar: de las convocatorias que nunca detectó no queda rastro, ni en esta tabla
    ni en ninguna otra. Ya ha pasado — la convocatoria que mejor encajaba del catálogo
    no salía porque un filtro anterior la tiraba, y ninguna métrica de triaje lo
    habría delatado. Una tasa de aprobación del 90% dice que casi todo lo que se
    enseña vale, no que se esté enseñando todo lo que hay.
    """
    _bootstrap()
    settings = get_settings()
    from grant_radar.storage.repos import TriageDecisionRepo
    from grant_radar.triage.stats import (
        compute_stats,
        reason_label,
        records_from_rows,
    )

    since_dt: datetime | None = None
    if since:
        try:
            since_dt = datetime.fromisoformat(since).replace(tzinfo=UTC)
        except ValueError:
            console.print(f"[red]✗[/red] Fecha inválida: {since!r} (formato YYYY-MM-DD)")
            raise typer.Exit(code=1) from None

    umbral = min_encaje if min_encaje is not None else settings.min_encaje
    rows = asyncio.run(TriageDecisionRepo(settings.db_path).list_for_stats(since=since_dt))
    stats = compute_stats(records_from_rows(rows), min_encaje=umbral, limit=limit)

    if json_output:
        console.print_json(
            data={
                "total": stats.total,
                "aceptadas": stats.aceptadas,
                "descartadas": stats.descartadas,
                "sin_decidir": stats.sin_decidir,
                "sin_veredicto": stats.sin_veredicto,
                "sin_motivo": stats.sin_motivo,
                "sin_snapshot": stats.sin_snapshot,
                "min_encaje": stats.min_encaje,
                "auc": stats.auc,
                "mediana_aceptadas": stats.mediana_aceptadas,
                "mediana_descartadas": stats.mediana_descartadas,
                "tramos": [
                    {
                        "tramo": b.etiqueta,
                        "aceptadas": b.aceptadas,
                        "descartadas": b.descartadas,
                        "sin_decidir": b.sin_decidir,
                        "tasa_aceptacion": b.tasa_aceptacion,
                    }
                    for b in stats.buckets
                ],
                "motivos": [
                    {
                        "slug": r.slug,
                        "etiqueta": r.etiqueta,
                        "total": r.total,
                        "en_encaje_alto": r.en_encaje_alto,
                        "encaje_mediana": r.encaje_mediana,
                        "pista": r.pista,
                    }
                    for r in stats.reasons
                ],
                "descartes_encaje_alto": [
                    {
                        "id": r.opportunity_id,
                        "encaje": r.encaje,
                        "motivo": r.reason,
                        "titulo": r.title,
                    }
                    for r in stats.descartes_encaje_alto
                ],
                "limitacion": TRIAGE_STATS_CAVEAT,
            }
        )
        return

    if stats.total == 0:
        console.print("[yellow]No hay convocatorias que cruzar todavía.[/yellow]")
        console.print(f"[dim]{TRIAGE_STATS_CAVEAT}[/dim]")
        return

    console.print(
        f"[bold]{stats.total}[/bold] convocatorias · "
        f"[green]{stats.aceptadas}[/green] aceptadas · "
        f"[red]{stats.descartadas}[/red] descartadas · "
        f"{stats.sin_decidir} sin decidir"
    )

    # (a) ¿El encaje del gate anticipa sus decisiones?
    tramos = Table(title="Decisión por tramo de encaje")
    tramos.add_column("Encaje")
    tramos.add_column("Aceptadas", justify="right")
    tramos.add_column("Descartadas", justify="right")
    tramos.add_column("Sin decidir", justify="right")
    tramos.add_column("% aceptación", justify="right")
    for bucket in stats.buckets:
        tasa = "—" if bucket.tasa_aceptacion is None else f"{bucket.tasa_aceptacion:.0%}"
        tramos.add_row(
            bucket.etiqueta,
            str(bucket.aceptadas),
            str(bucket.descartadas),
            str(bucket.sin_decidir),
            tasa,
        )
    console.print(tramos)

    med_a = "—" if stats.mediana_aceptadas is None else f"{stats.mediana_aceptadas:.2f}"
    med_d = "—" if stats.mediana_descartadas is None else f"{stats.mediana_descartadas:.2f}"
    console.print(f"Encaje mediano — aceptadas: [green]{med_a}[/green] · descartadas: [red]{med_d}[/red]")
    if stats.auc is None:
        console.print(
            "[dim]Poder predictivo: muestras insuficientes para calcularlo "
            "(hacen falta al menos 5 aceptadas y 5 descartadas con veredicto).[/dim]"
        )
    else:
        lectura = "no separa nada" if stats.auc < 0.6 else ("separa algo" if stats.auc < 0.75 else "separa bien")
        console.print(f"Poder predictivo del encaje (AUC): [bold]{stats.auc:.2f}[/bold] — {lectura}")

    # (b) Lo accionable: motivos que se repiten con encaje alto.
    if stats.reasons:
        motivos = Table(title=f"Motivos de descarte (encaje alto = ≥ {stats.min_encaje:.2f})")
        motivos.add_column("Motivo", overflow="fold", max_width=26)
        motivos.add_column("Total", justify="right")
        motivos.add_column("Con encaje alto", justify="right")
        motivos.add_column("Encaje mediano", justify="right")
        for row in stats.reasons:
            mediana = "—" if row.encaje_mediana is None else f"{row.encaje_mediana:.2f}"
            resalte = "[bold red]" if row.en_encaje_alto else ""
            cierre = "[/bold red]" if row.en_encaje_alto else ""
            motivos.add_row(
                row.etiqueta, str(row.total), f"{resalte}{row.en_encaje_alto}{cierre}", mediana
            )
        console.print(motivos)

        accionables = [r for r in stats.reasons if r.en_encaje_alto]
        if accionables:
            console.print("\n[bold]Qué tocar:[/bold]")
            for row in accionables:
                console.print(f"  • [bold]{row.etiqueta}[/bold] ({row.en_encaje_alto}): {row.pista}")

    if stats.descartes_encaje_alto:
        top = Table(title=f"Descartadas con más encaje (top {limit})")
        top.add_column("ID", justify="right")
        top.add_column("Encaje", justify="right")
        top.add_column("Motivo", overflow="fold", max_width=24)
        top.add_column("Título", overflow="fold", max_width=52)
        for record in stats.descartes_encaje_alto:
            top.add_row(
                str(record.opportunity_id),
                f"{record.encaje:.2f}" if record.encaje is not None else "—",
                reason_label(record.reason),
                record.title,
            )
        console.print(top)

    avisos = []
    if stats.sin_veredicto:
        avisos.append(f"{stats.sin_veredicto} sin veredicto del gate (no entran en tramos ni AUC)")
    if stats.sin_motivo:
        descarte = "descarte" if stats.sin_motivo == 1 else "descartes"
        avisos.append(f"{stats.sin_motivo} {descarte} sin motivo registrado")
    if stats.sin_snapshot:
        avisos.append(
            f"{stats.sin_snapshot} con el encaje actual y no el del momento de decidir "
            "(decisiones anteriores al registro)"
        )
    if avisos:
        console.print("\n[yellow]Ojo:[/yellow] " + " · ".join(avisos))

    console.print(f"\n[dim]{TRIAGE_STATS_CAVEAT}[/dim]")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
