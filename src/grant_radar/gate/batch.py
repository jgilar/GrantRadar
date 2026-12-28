"""El gate LLM: evaluación en lotes con la cascada agnóstica.

Contrato de robustez, aprendido del sembrado de la fase 1:

- Si un lote vuelve incompleto, los items afectados se reintentan (troceando
  por la mitad si no volvió ninguno) hasta `MAX_ATTEMPTS`; lo que no se evalúa
  se DEVUELVE como `unevaluated`, nunca se da por descartado.
- Que falle una pata no gasta intentos de los items: el lote sigue en la cola
  hasta que alguna conteste. Si fallan todas, se espera a la primera que vuelva.
- Lo que siga pendiente al cumplirse `GATE_BUDGET_SECONDS`, o cuando ya no va a
  volver ninguna pata, se marca con `exhausted=True` y se registra con
  `log.error`. El orquestador decide qué hacer con eso; lo que no puede pasar es
  que nadie se entere.

Todas las esperas del gate viven en `_Turno`, y no en la cascada, porque la fase
de plazos usa la misma cascada con un tope de 120 segundos.
"""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import ORIGIN_PRECEDENCE
from grant_radar.deadline.resolver import MIN_CONFIDENCE_FOR_GATE
from grant_radar.enrichment.base import (
    Provider,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    RequestTooLargeError,
    TransientProviderError,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate.prompt import (
    ITEM_MAX_TOKENS,
    GateItem,
    build_item_system_prompt,
    build_item_user_prompt,
    build_system_prompt,
    build_user_prompt,
    extract_verdict_dicts,
    max_tokens_for,
)
from grant_radar.gate.schema import GateVerdict, verdict_from_dict

log = structlog.get_logger(__name__)

# Intentos por item antes de darlo por no evaluado.
MAX_ATTEMPTS = 2
# Separación entre requests: la pata primaria admite 15 RPM.
DEFAULT_MIN_INTERVAL_SECONDS = 4.0
DEFAULT_BATCH_SIZE = 10

# Esperas antes de repetir en la MISMA pata tras un fallo pasajero, y lo que
# pasa aparcada si después de eso sigue fallando. Los 503 de Gemini son picos de
# demanda y, según su propio mensaje, «usually temporary».
RETRY_DELAYS_SECONDS = (5.0, 15.0, 45.0)
LEG_HOLD_SECONDS = 300.0
# Una pata `last_resort` (Gemma, la local) solo entra si ninguna anterior va a
# volver antes de esto: preguntarle cuesta más tiempo que esperar a las otras.
LAST_RESORT_AFTER_SECONDS = 120.0
# Tope de TODO el gate, escalación incluida. El run empieza a las 02:30, el
# correo sale cuando termina y a las 03:30 `tracker_check` escribe en la misma
# SQLite.
GATE_BUDGET_SECONDS = 35 * 60.0

Sleep = Callable[[float], Awaitable[None]]


@dataclass
class GateOutcome:
    """Resultado de evaluar un conjunto de items."""

    verdicts: dict[str, GateVerdict] = field(default_factory=dict)
    unevaluated: list[str] = field(default_factory=list)
    requests: int = 0
    exhausted: bool = False
    errors: list[str] = field(default_factory=list)
    # Instante (reloj de la cascada) en que se acaba el tiempo. Lo fija la
    # primera fase y lo hereda la escalación: el tope es de las dos juntas.
    stop_at: float | None = None

    def as_log(self) -> dict[str, Any]:
        return {
            "verdicts": len(self.verdicts),
            "unevaluated": len(self.unevaluated),
            "requests": self.requests,
            "exhausted": self.exhausted,
        }


def _snippet_from(opp: Opportunity) -> str:
    """`raw_text` sigue la convención "título\\n\\nsnippet" en Tavily; en el
    resto de fuentes es cuerpo suelto. En ambos casos queremos lo que no es
    el título."""
    raw = opp.raw_text or ""
    if raw.startswith(opp.title):
        raw = raw[len(opp.title) :]
    return raw.strip()


def _plazo_for_gate(opp: Opportunity) -> str | None:
    """El plazo solo viaja al gate si es fiable.

    Los orígenes `derivado` y `llm` se quedan fuera a propósito. La regla del
    prompt es «sin información de plazo, `plazo_vigente: true`», así que darle
    una fecha solo puede hacer que CIERRE convocatorias — y cerrarlas con una
    fecha que hemos calculado nosotros, no leído del registro, es la forma más
    silenciosa de perder una convocatoria viva.

    `registro_texto` pasa el filtro de rango —va por encima de `texto`— pero
    solo llega al gate cuando la fecha venía ESCRITA en `textFin`: esa sale con
    0.95, y la calculada desde un ancla no pasa de 0.75, que es el techo de
    `rules._RELATIVE_BASE_CONFIDENCE` y queda por debajo del mínimo de aquí. O
    sea que es el corte de confianza, y no el de rango, lo que separa las dos
    formas del mismo origen.
    """
    if opp.deadline is None:
        return None
    if ORIGIN_PRECEDENCE[opp.deadline_origin] < ORIGIN_PRECEDENCE["texto"]:
        return None
    if (opp.deadline_confidence or 0.0) < MIN_CONFIDENCE_FOR_GATE:
        return None
    return opp.deadline.isoformat()


def item_from_opportunity(opp: Opportunity) -> GateItem:
    registry = opp.registry or {}
    return GateItem(
        id=opp.fingerprint,
        titulo=opp.title,
        url=opp.url,
        snippet=_snippet_from(opp),
        fuente=opp.source,
        organismo=opp.organism,
        plazo=_plazo_for_gate(opp),
        tipo_convocatoria=registry.get("tipo_convocatoria"),
        tipos_beneficiarios=registry.get("tipos_beneficiarios"),
        finalidad=registry.get("finalidad"),
    )


class _Turno:
    """Qué pata atiende la siguiente petición, y cuánto se espera por ella.

    La pata se elige ANTES de cortar el lote. Al revés —un lote cortado para la
    primaria que acaba contestando otra— Groq recibía 18 convocatorias teniendo
    sitio para 8, y Gemma se pasaba de su `timeout`.
    """

    def __init__(
        self,
        cascade: CascadeEnricher,
        outcome: GateOutcome,
        *,
        min_interval_seconds: float,
        sleep: Sleep,
    ) -> None:
        self.cascade = cascade
        self.outcome = outcome
        self.min_interval = min_interval_seconds
        self.sleep = sleep
        if outcome.stop_at is None:
            outcome.stop_at = cascade.clock() + GATE_BUDGET_SECONDS
        self.stop_at = outcome.stop_at
        # Lote máximo por pata tras un 413. Dura lo que dura la fase.
        self._reduced: dict[str, int] = {}
        self._last_request: float | None = None

    def remaining(self) -> float:
        return self.stop_at - self.cascade.clock()

    def batch_size(self, leg: Provider) -> int:
        size = self.cascade.batch_size_for(leg, DEFAULT_BATCH_SIZE)
        return max(1, min(size, self._reduced.get(self.cascade.label(leg), size)))

    async def next_leg(self) -> Provider | None:
        """La pata que toca, esperando si hace falta.

        `None` si se ha acabado el tiempo o ninguna va a volver antes de que se
        acabe: no se apura el tope esperando a nadie, el correo va detrás.
        """
        while self.remaining() > 0:
            leg, wait = self._pick()
            if leg is not None:
                return leg
            if wait >= self.remaining():
                return None
            log.info("gate.wait", segundos=round(wait, 1))
            await self.sleep(wait)
        return None

    def _pick(self) -> tuple[Provider | None, float]:
        """Una pata lista, o los segundos que faltan para la primera que vuelva."""

        def is_last_resort(leg: Provider) -> bool:
            return self.cascade.label(leg) in self.cascade.last_resort

        wait = math.inf
        for leg in sorted(self.cascade.providers, key=is_last_resort):
            if is_last_resort(leg) and wait < LAST_RESORT_AFTER_SECONDS:
                break
            left = self.cascade.seconds_until_available(leg)
            if left <= 0:
                return leg, 0.0
            wait = min(wait, left)
        return None, wait

    async def ask(
        self, leg: Provider, *, system: str, user: str, max_tokens: int, size: int
    ) -> str | None:
        """Una petición a `leg` con sus reintentos.

        `None` si la pata no ha podido: queda ya aparcada, descartada o con el
        lote reducido, y a quien llama solo le toca pedir turno otra vez.
        """
        label = self.cascade.label(leg)
        delays = iter(RETRY_DELAYS_SECONDS)
        while True:
            try:
                raw = await self._request(leg, system, user, max_tokens)
            except TimeoutError:
                self._note(label, "cortada por el tope del gate")
                return None
            except TransientProviderError as exc:
                delay = next(delays, None)
                if delay is not None and delay < self.remaining():
                    log.info("gate.leg.retry", provider=label, segundos=delay)
                    await self.sleep(delay)
                    continue
                self._park(leg, exc)
                return None
            except ProviderTimeoutError as exc:
                self._park(leg, exc)
                return None
            except RequestTooLargeError as exc:
                if size > 1:
                    self._reduced[label] = size // 2
                    log.warning("gate.leg.split", provider=label, de=size, a=size // 2)
                else:
                    self._park(leg, exc)
                return None
            except RateLimitError as exc:
                self._note(label, exc)  # ya la ha aparcado la cascada
                return None
            except ProviderError as exc:
                # Credencial, modelo retirado, petición inválida: repetir no lo
                # arregla, y esperar a esta pata sería esperar a nadie.
                self.cascade.discard(leg)
                self._note(label, exc)
                log.error("gate.leg.discarded", provider=label, error=str(exc))
                return None

            self.outcome.requests += 1
            return raw

    async def _request(
        self, leg: Provider, system: str, user: str, max_tokens: int
    ) -> str:
        # Separación entre peticiones. Lo ya esperado por otro motivo cuenta.
        if self._last_request is not None:
            elapsed = self.cascade.clock() - self._last_request
            wait = min(self.min_interval - elapsed, self.remaining())
            if wait > 0:
                await self.sleep(wait)
        try:
            # El tope manda también sobre una petición en curso: la pata local
            # puede tardar minutos en contestar.
            async with asyncio.timeout(self.remaining()):
                return await self.cascade.attempt(
                    leg, system=system, user=user, max_tokens=max_tokens
                )
        finally:
            self._last_request = self.cascade.clock()

    def _park(self, leg: Provider, exc: ProviderError) -> None:
        self.cascade.hold(leg, LEG_HOLD_SECONDS)
        label = self.cascade.label(leg)
        self._note(label, exc)
        log.warning(
            "gate.leg.parked", provider=label, segundos=LEG_HOLD_SECONDS, error=str(exc)
        )

    def _note(self, label: str, reason: object) -> None:
        self.outcome.errors.append(f"{label}: {reason}")


async def evaluate(
    items: list[GateItem],
    cascade: CascadeEnricher,
    profile: dict[str, Any],
    *,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
    sleep: Sleep = asyncio.sleep,
) -> GateOutcome:
    """Evalúa todos los items en lotes. Nunca levanta: los fallos viajan en el
    `GateOutcome` para que el llamante decida."""
    outcome = GateOutcome()
    if not items:
        return outcome

    system = build_system_prompt(profile)
    turno = _Turno(
        cascade, outcome, min_interval_seconds=min_interval_seconds, sleep=sleep
    )
    # Cola de grupos. De cada uno sale como mucho lo que admita la pata, y nada
    # sale hasta que una pata contesta.
    queue: deque[list[GateItem]] = deque([list(items)])
    attempts: dict[str, int] = {item.id: 0 for item in items}

    while queue:
        leg = await turno.next_leg()
        if leg is None:
            break
        chunk = queue[0][: turno.batch_size(leg)]
        raw = await turno.ask(
            leg,
            system=system,
            user=build_user_prompt(chunk),
            max_tokens=max_tokens_for(chunk),
            size=len(chunk),
        )
        if raw is None:
            continue

        rest = queue.popleft()[len(chunk) :]
        if rest:
            queue.appendleft(rest)
        for item in chunk:
            attempts[item.id] += 1

        received = _collect(raw, leg, outcome, attempts, size=len(chunk))
        missing = [i for i in chunk if i.id not in received]
        if not missing:
            continue

        retryable = [i for i in missing if attempts[i.id] < MAX_ATTEMPTS]
        given_up = [i.id for i in missing if attempts[i.id] >= MAX_ATTEMPTS]
        outcome.unevaluated.extend(given_up)
        if received or len(retryable) == 1:
            # Faltó alguno suelto: viaja con el siguiente lote.
            if retryable:
                queue.appendleft(retryable + (queue.popleft() if queue else []))
        elif retryable:
            # No volvió ninguno: el lote era demasiado para la pata que contestó.
            half = len(retryable) // 2
            queue.extendleft([retryable[half:], retryable[:half]])
        log.warning(
            "gate.batch.incomplete",
            enviados=len(chunk),
            recibidos=len(received),
            reintentos=len(retryable),
            descartados=len(given_up),
        )

    pending = [item.id for group in queue for item in group]
    if pending:
        outcome.exhausted = True
        outcome.unevaluated.extend(pending)
        log.error(
            "gate.exhausted",
            pendientes=len(pending),
            segundos_restantes=round(turno.remaining()),
            errores=outcome.errors[-len(cascade.providers) :],
        )
        return outcome

    log.info("gate.evaluate.done", **outcome.as_log())
    return outcome


def _collect(
    raw: str,
    leg: Provider,
    outcome: GateOutcome,
    known: dict[str, int],
    *,
    size: int,
) -> set[str]:
    """Guarda los veredictos de una respuesta y devuelve los ids que traía."""
    try:
        payloads = extract_verdict_dicts(raw)
    except ValueError as exc:
        outcome.errors.append(f"parse: {exc}")
        log.warning("gate.batch.unparseable", size=size, error=str(exc))
        return set()

    received: set[str] = set()
    for payload in payloads:
        try:
            verdict = verdict_from_dict(payload, modelo=leg.model)
        except ValueError as exc:
            log.warning("gate.verdict.invalid", error=str(exc))
            continue
        if verdict.item_id not in known:
            log.warning("gate.verdict.unknown_id", item_id=verdict.item_id)
            continue
        outcome.verdicts[verdict.item_id] = verdict
        received.add(verdict.item_id)
    return received


async def evaluate_opportunities(
    opportunities: list[Opportunity],
    cascade: CascadeEnricher,
    profile: dict[str, Any],
    **kwargs: Any,
) -> GateOutcome:
    """Azúcar: construye los `GateItem` desde las opportunities (clave =
    fingerprint) y evalúa."""
    return await evaluate(
        [item_from_opportunity(o) for o in opportunities], cascade, profile, **kwargs
    )


# --- Escalación per-item de los casos frontera ----------------------------
#
# El lote basta para el juicio grueso (¿convocatoria o noticia?, ¿qué
# territorio?). Donde flojea es en la elegibilidad fina, así que los items que
# quedan en la frontera se vuelven a preguntar de uno en uno.
#
# La escalación va por la MISMA cascada, es decir por Flash-Lite mientras esté
# sana: NO se enruta a Gemma. Es deliberado — Gemma ignora el modo JSON y
# devuelve razonamiento en prosa, así que un item difícil ahí sale peor, no
# mejor. Con ~6 requests de barrido + ~15 de escalación al día, el gasto sobre
# los 500 RPD de Flash-Lite es irrelevante.

AMBIGUOUS_FIT_RANGE = (0.30, 0.60)


def is_ambiguous(verdict: GateVerdict) -> bool:
    """Frontera: parece convocatoria pero el encaje no es concluyente, o lo
    único que la tumba es la elegibilidad (el juicio más sutil de todos)."""
    if verdict.tipo_pagina != "convocatoria_abierta":
        return False
    low, high = AMBIGUOUS_FIT_RANGE
    if low <= verdict.encaje_perfil <= high:
        return True
    return (
        not verdict.elegible_entidades_sin_animo_lucro
        and verdict.territorio_aplica
        and verdict.plazo_vigente
    )


async def escalate_ambiguous(
    outcome: GateOutcome,
    items: list[GateItem],
    cascade: CascadeEnricher,
    profile: dict[str, Any],
    *,
    max_items: int = 20,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
    sleep: Sleep = asyncio.sleep,
) -> GateOutcome:
    """Re-evalúa individualmente los veredictos ambiguos y los sustituye.

    Muta y devuelve el mismo `outcome` (sumando `requests`). Gasta el tiempo que
    le haya sobrado a `evaluate`; si se acaba, se conserva el veredicto del
    lote: degradar a la respuesta gruesa es aceptable; perder el item no lo
    sería.
    """
    by_id = {item.id: item for item in items}
    todos_ambiguos = [
        by_id[item_id]
        for item_id, verdict in outcome.verdicts.items()
        if is_ambiguous(verdict) and item_id in by_id
    ]
    ambiguous = todos_ambiguos[:max_items]

    if not ambiguous:
        return outcome

    # El recorte por `max_items` no puede ser mudo. Los que quedan fuera NO se
    # pierden —conservan el veredicto grueso del lote— pero se quedan sin el
    # juicio fino, y eso es justo lo que separa un descarte informado de uno
    # por falta de presupuesto. En el barrido auditado del 12-13/08/2026 el
    # tope ya saturaba (138 candidatos = 8 lotes + 20 escalaciones = las 28
    # requests medidas), así que esto no es una hipótesis.
    descartados = len(todos_ambiguos) - len(ambiguous)
    if descartados:
        log.warning(
            "gate.escalate.truncado",
            ambiguos=len(todos_ambiguos),
            escalados=len(ambiguous),
            sin_escalar=descartados,
            tope=max_items,
        )

    log.info("gate.escalate.start", items=len(ambiguous))
    system = build_item_system_prompt(profile)
    turno = _Turno(
        cascade, outcome, min_interval_seconds=min_interval_seconds, sleep=sleep
    )

    for item in ambiguous:
        verdict = await _evaluate_single(item, turno, system, outcome)
        if verdict is None and outcome.exhausted:
            log.warning("gate.escalate.aborted", item_id=item.id)
            break
        if verdict is not None:
            outcome.verdicts[item.id] = verdict

    log.info("gate.escalate.done", escalados=len(ambiguous), requests=outcome.requests)
    return outcome


async def _evaluate_single(
    item: GateItem,
    turno: _Turno,
    system: str,
    outcome: GateOutcome,
) -> GateVerdict | None:
    """Una respuesta con el prompt de escalación. Devuelve None si no se pudo
    revisar (se conserva entonces el veredicto del lote)."""
    while True:
        leg = await turno.next_leg()
        if leg is None:
            outcome.exhausted = True
            return None
        raw = await turno.ask(
            leg,
            system=system,
            user=build_item_user_prompt(item),
            max_tokens=ITEM_MAX_TOKENS,
            size=1,
        )
        if raw is not None:
            break

    try:
        payloads = extract_verdict_dicts(raw)
    except ValueError as exc:
        outcome.errors.append(f"escalate parse: {exc}")
        log.warning("gate.escalate.unparseable", item_id=item.id, error=str(exc))
        return None

    for payload in payloads:
        # El prompt de escalación no siempre repite el id: es un único item.
        payload.setdefault("id", item.id)
        try:
            verdict = verdict_from_dict(payload, modelo=leg.model)
        except ValueError:
            continue
        if verdict.item_id == item.id:
            return verdict

    log.warning("gate.escalate.no_verdict", item_id=item.id)
    return None
