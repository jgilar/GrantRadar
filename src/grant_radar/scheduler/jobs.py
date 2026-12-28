"""Scheduler con APScheduler async.

Jobs (hora local, Europe/Madrid):
- `discovery_daily` (02:30): corre `run_once`; es el que manda el correo.
- `tracker_check` (03:30): sondea URLs conocidas; detecta aperturas anticipadas.
- `backup_daily` (04:30): snapshot del store.db a `data/backup/YYYYMMDD/`.
- `pending_retry` (07:00): vuelve a intentar lo que el discovery dejó sin
  evaluar; si algo encaja, manda un segundo correo. Sin pendientes no hace nada.

Los tres primeros van de madrugada y en ese orden a propósito: el aviso sale
recién hecho para primera hora, el tracker entra detrás del discovery para no
solaparse con él, y el backup se lleva ya el resultado de ambos. El cuarto deja
pasar unas horas para que los modelos se recuperen.

La separación de UNA HORA entre cada uno es lo único que impide el solape:
`max_instances=1` es por job, no global, así que no evita que dos jobs distintos
escriban a la vez en el mismo SQLite. Con los quince minutos que había antes
entre discovery y tracker el solape era la norma, porque el discovery pasa de
quince minutos con facilidad — prefiltro, gate, los 120 s de plazos y el correo.

El scheduler vive en `app.state.scheduler` y se arranca/para en el lifespan
de FastAPI (api/app.py). Si la app se levanta sin scheduler (tests), las
funciones de jobs siguen siendo invocables manualmente.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from grant_radar.config.settings import Settings, get_settings, tracker_yaml_path
from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint
from grant_radar.discovery_status import discovery_tracker
from grant_radar.notifier.ntfy import build_ntfy_notifier_from_settings
from grant_radar.orchestrator import PENDING_RETRY_AT, retry_pending, run_once
from grant_radar.storage.repos import OpportunityRepo
from grant_radar.tracker.heuristics import url_for_year
from grant_radar.tracker.recurring import TrackerStateRepo, load_tracker_entries

log = structlog.get_logger(__name__)


async def _notify_job_failure(s: Settings, job_name: str, error: str) -> None:
    ntfy = build_ntfy_notifier_from_settings(s)
    if ntfy is None:
        return
    try:
        await ntfy.send(
            f"Job {job_name} falló: {error[:300]}",
            title=f"GrantRadar: {job_name} ERROR",
            priority="high",
            tags=["warning", "rotating_light"],
        )
    except Exception:
        log.warning("scheduler.failure_notify.error", job=job_name)


def prune_old_backups(backup_root: Path, keep_days: int = 30) -> int:
    """Elimina directorios YYYYMMDD más antiguos que keep_days. Devuelve cuántos eliminó."""
    if not backup_root.exists():
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=keep_days)
    pruned = 0
    for sub in backup_root.iterdir():
        if not sub.is_dir() or len(sub.name) != 8:
            continue
        try:
            day = datetime.strptime(sub.name, "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(sub)
            pruned += 1
    return pruned


def _month_circular_distance(a: int, b: int) -> int:
    """Distancia circular entre dos meses (1-12). Máximo 6."""
    diff = abs(a - b)
    return min(diff, 12 - diff)


async def discovery_daily(settings: Settings | None = None) -> None:
    """Job diario: discovery → pre-filtro → gate → store → notify.

    El search web (Tavily) NO entra a diario: `run_once` lo incluye solo el día
    de la semana configurado en `GRANT_SEARCH_WEEKDAY`, porque su único cometido
    es descubrir financiadores desconocidos.
    """
    s = settings or get_settings()

    # Mismo guardián que el botón del panel: si la usuaria acaba de lanzar una
    # búsqueda a mano, este job cede el turno en vez de duplicar peticiones a
    # Tavily/BOE y mandar dos avisos del mismo hallazgo.
    tracker = discovery_tracker()
    if not tracker.try_claim("scheduled"):
        log.info("scheduler.discovery_daily.skipped_already_running")
        return

    log.info("scheduler.discovery_daily.start")
    try:
        result = await run_once(s, only_source=None, notify=True, dry_run=False)
        tracker.finish_ok(
            discovered=result.discovered,
            new_in_db=result.new_in_db,
            notifiable=result.notifiable,
        )
        log.info(
            "scheduler.discovery_daily.done",
            discovered=result.discovered,
            notifiable=result.notifiable,
            new_in_db=result.new_in_db,
            gate_requests=result.gate_requests,
            notification_sent=result.notification_sent,
        )
        if result.gate_unavailable:
            # Un gate caído no puede pasar desapercibido: el correo sale con
            # menos información de la debida.
            await _notify_job_failure(
                s,
                "discovery_daily",
                f"gate LLM no disponible: {len(result.unevaluated)} sin evaluar, se "
                f"reintentan a las {PENDING_RETRY_AT:%H:%M}",
            )
    except Exception as exc:
        tracker.finish_error(str(exc))
        log.error("scheduler.discovery_daily.error", error=str(exc))
        await _notify_job_failure(s, "discovery_daily", str(exc))


async def pending_retry(settings: Settings | None = None) -> None:
    """Segundo intento con lo que el discovery dejó sin evaluar."""
    s = settings or get_settings()

    # El mismo turno que el discovery: una búsqueda lanzada a mano también
    # recoge lo pendiente, y a la vez saldrían dos correos con lo mismo.
    tracker = discovery_tracker()
    if not tracker.try_claim("scheduled"):
        log.info("scheduler.pending_retry.skipped_already_running")
        return

    log.info("scheduler.pending_retry.start")
    try:
        result = await retry_pending(s)
        log.info("scheduler.pending_retry.done", **asdict(result))
        if result.gate_unavailable:
            await _notify_job_failure(
                s,
                "pending_retry",
                f"gate LLM no disponible: siguen {result.unevaluated} sin evaluar, "
                "vuelven a la cola esta noche",
            )
    except Exception as exc:
        log.error("scheduler.pending_retry.error", error=str(exc))
        await _notify_job_failure(s, "pending_retry", str(exc))
    finally:
        # No ha sido una búsqueda: el panel tiene que seguir enseñando la última.
        tracker.release()


def backup_db_now(db_path: Path, backup_root: Path) -> Path | None:
    """Copia el store.db a `backup_root/YYYYMMDD/store.db`. Devuelve la ruta o None.

    Usa la API de backup de SQLite, no una copia de fichero. La BD va en modo
    WAL: parte de los datos vive en el `-wal` hasta el siguiente checkpoint, así
    que un `copy2` del `.db` a secas puede dejar fuera lo último escrito si algo
    está trabajando a la vez. `Connection.backup()` cierra el punto de
    consistencia por nosotros y produce un fichero único restaurable tal cual.
    """
    if not db_path.exists():
        return None
    today = datetime.now(UTC).strftime("%Y%m%d")
    target_dir = backup_root / today
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / db_path.name
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    return target


async def backup_daily(settings: Settings | None = None) -> None:
    s = settings or get_settings()
    log.info("scheduler.backup_daily.start")
    try:
        backup_root = s.db_path.parent / "backup"
        out = backup_db_now(s.db_path, backup_root)
        pruned = prune_old_backups(backup_root)
        log.info(
            "scheduler.backup_daily.done",
            backup_path=str(out) if out else None,
            pruned_old=pruned,
        )
    except Exception as exc:
        log.error("scheduler.backup_daily.error", error=str(exc))
        await _notify_job_failure(s, "backup_daily", str(exc))


async def tracker_check(settings: Settings | None = None) -> None:
    """Sondea las URLs conocidas (url_template en tracker.yaml) para el año en curso.

    Para cada TrackerEntry con url_template que no se haya visto aún este año
    y esté dentro de la ventana histórica de apertura (±2 meses), hace un HEAD
    al URL del año actual. Si responde <400 crea una Opportunity mínima marcada
    como recurrente y notifica por ntfy (best-effort).
    """
    s = settings or get_settings()
    log.info("scheduler.tracker_check.start")
    try:
        entries = load_tracker_entries(tracker_yaml_path())
        if not entries:
            log.info("scheduler.tracker_check.no_entries")
            return

        today = datetime.now(UTC)
        current_year = today.year
        state_repo = TrackerStateRepo(s.db_path)
        opp_repo = OpportunityRepo(s.db_path)

        to_check: list[tuple] = []
        for entry in entries:
            if not entry.enabled or not entry.url_template:
                continue
            state = await state_repo.get(entry.tracker_key)
            if state and state.last_known_year == current_year:
                continue
            if entry.apertura_meses_historico:
                in_window = any(
                    _month_circular_distance(today.month, m) <= 2
                    for m in entry.apertura_meses_historico
                )
                if not in_window:
                    continue
            url = url_for_year(entry.url_template, current_year)
            if url:
                to_check.append((entry, url))

        if not to_check:
            log.info("scheduler.tracker_check.nothing_to_poll")
            return

        found: list[Opportunity] = []
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for entry, url in to_check:
                try:
                    resp = await client.head(url)
                    if resp.status_code < 400:
                        log.info(
                            "scheduler.tracker_check.url_accessible",
                            key=entry.tracker_key,
                            url=url,
                            status=resp.status_code,
                        )
                        fp = fingerprint(url, f"{entry.name} {current_year}")
                        opp = Opportunity(
                            fingerprint=fp,
                            source="tracker",
                            url=url,
                            title=f"{entry.name} {current_year}",
                            organism=entry.organism or None,
                            raw_text=entry.notes or "",
                            detected_at=today,
                            matches_ong_profile=True,
                            is_recurrent=True,
                            profile_match_reason=f"tracker: {entry.tracker_key}",
                        )
                        opp_id, is_new = await opp_repo.upsert(opp)
                        opp.id = opp_id
                        if is_new:
                            await state_repo.upsert(
                                entry.tracker_key,
                                opportunity_id=opp_id,
                                year=current_year,
                                notes=f"URL accesible detectada: {url}",
                            )
                            found.append(opp)
                    else:
                        log.debug(
                            "scheduler.tracker_check.url_not_found",
                            key=entry.tracker_key,
                            status=resp.status_code,
                        )
                except httpx.HTTPError as exc:
                    log.debug(
                        "scheduler.tracker_check.url_error",
                        key=entry.tracker_key,
                        error=str(exc),
                    )

        if found:
            ntfy = build_ntfy_notifier_from_settings(s)
            if ntfy is not None:
                await ntfy.notify_new_opportunities(found)
        log.info("scheduler.tracker_check.done", polled=len(to_check), new=len(found))
    except Exception as exc:
        log.error("scheduler.tracker_check.error", error=str(exc))
        await _notify_job_failure(s, "tracker_check", str(exc))


# Zona horaria de los jobs. Va explícita en CADA `CronTrigger` a propósito:
# el `timezone` del scheduler solo lo heredan los triggers que construye él a
# partir de kwargs, y estos se le pasan YA construidos, así que cogían el huso
# del proceso —UTC dentro del contenedor—. El fallo era silencioso: el log decía
# «next run at 02:30 UTC», que en España son las 04:30, y el aviso salía dos
# horas más tarde de lo previsto.
MADRID = ZoneInfo("Europe/Madrid")


def build_scheduler(settings: Settings | None = None) -> AsyncIOScheduler:
    s = settings or get_settings()
    scheduler = AsyncIOScheduler(timezone=MADRID)
    scheduler.add_job(
        discovery_daily,
        # 02:30: el aviso llega recién hecho a primera hora, con margen de sobra
        # para el drafter LLM y una hora entera antes del tracker.
        trigger=CronTrigger(hour=2, minute=30, timezone=MADRID),
        kwargs={"settings": s},
        id="discovery_daily",
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        tracker_check,
        # Una hora detrás del discovery, no quince minutos: `max_instances=1` es
        # por job y no impide que dos jobs distintos coincidan, y el discovery
        # pasa de quince minutos con facilidad. Los dos escriben en el SQLite.
        trigger=CronTrigger(hour=3, minute=30, timezone=MADRID),
        kwargs={"settings": s},
        id="tracker_check",
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        backup_daily,
        # El último, para llevarse ya el resultado de los dos anteriores.
        trigger=CronTrigger(hour=4, minute=30, timezone=MADRID),
        kwargs={"settings": s},
        id="backup_daily",
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(
        pending_retry,
        # Cinco minutos bastan cuando hay algo pendiente, pero el gate puede
        # Aunque el gate apure sus 35 minutos, el correo está antes de las ocho.
        trigger=CronTrigger(
            hour=PENDING_RETRY_AT.hour, minute=PENDING_RETRY_AT.minute, timezone=MADRID
        ),
        kwargs={"settings": s},
        id="pending_retry",
        max_instances=1,
        replace_existing=True,
    )
    log.info("scheduler.built", jobs=[j.id for j in scheduler.get_jobs()])
    return scheduler
