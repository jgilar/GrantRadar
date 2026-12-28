"""Orquestador de cascada con fallback automático en 429.

Recorre los providers en orden. Si uno levanta `RateLimitError`, salta al
siguiente y registra el evento. Si TODOS fallan, devuelve `EnrichmentResult`
vacío (no rompe el flujo del crawler).

Aquí se apunta qué pata está en espera y hasta cuándo, pero **no se espera
nunca**: la fase de plazos llama a `complete()` con un tope de 120 segundos.
Quien puede permitirse esperar es el gate, y lo hace en `gate/batch.py`.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Collection, Sequence

import structlog

from grant_radar.enrichment.base import (
    CascadeExhaustedError,
    EnrichmentResult,
    Provider,
    ProviderError,
    RateLimitError,
    TransientProviderError,
)

log = structlog.get_logger(__name__)

# Quien pide más de diez minutos no está frenando una ráfaga: se ha agotado la
# cuota del día y esa pata no vuelve a tiempo para este run.
DAILY_QUOTA_SECONDS = 600.0
# `retry-after` llega en segundos enteros. Volver justo entonces es volver unas
# décimas antes de tiempo y gastar otra petición en un segundo 429.
RETRY_AFTER_MARGIN_SECONDS = 1.0


class CascadeEnricher:
    """Pipeline de providers con fallback ordenado."""

    def __init__(
        self,
        providers: Sequence[Provider],
        *,
        rate_limit_cooldown_seconds: float = 60.0,
        batch_sizes: dict[str, int] | None = None,
        last_resort: Collection[str] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not providers:
            raise ValueError("CascadeEnricher requiere al menos 1 provider")
        self.providers = list(providers)
        self.cooldown = rate_limit_cooldown_seconds
        # Estado: timestamp en el que cada provider sale del cooldown.
        self._cooldown_until: dict[str, float] = {}
        # Tamaño de lote por pata (cada API tiene su TPM): clave = label.
        self.batch_sizes = batch_sizes or {}
        # Labels de las patas que el gate solo usa si ninguna otra va a volver.
        self.last_resort = frozenset(last_resort)
        # El reloj es sustituible para que los tests no esperen de verdad.
        self.clock = clock

    @staticmethod
    def label(provider: Provider) -> str:
        """Identifica una pata concreta. Dos patas pueden compartir `name`
        (Gemini sirve Flash-Lite y Gemma), así que el modelo forma parte."""
        return f"{provider.name}:{getattr(provider, 'model', '?')}"

    def batch_size_for(self, provider: Provider, default: int = 10) -> int:
        return self.batch_sizes.get(self.label(provider), default)

    def seconds_until_available(self, provider: Provider) -> float:
        """0 si la pata está lista; infinito si está descartada."""
        until = self._cooldown_until.get(self.label(provider), 0.0)
        return max(0.0, until - self.clock())

    def hold(self, provider: Provider, seconds: float) -> None:
        """Aparca una pata durante `seconds`."""
        self._cooldown_until[self.label(provider)] = self.clock() + seconds

    def discard(self, provider: Provider) -> None:
        """Deja una pata fuera mientras viva esta cascada, que dura un run."""
        self.hold(provider, math.inf)

    def _hold_rate_limited(self, provider: Provider, exc: RateLimitError) -> None:
        daily = exc.retry_after is not None and exc.retry_after > DAILY_QUOTA_SECONDS
        if exc.retry_after is None:
            seconds = self.cooldown
        else:
            seconds = exc.retry_after + RETRY_AFTER_MARGIN_SECONDS
        if daily:
            self.discard(provider)
        else:
            self.hold(provider, seconds)
        log.warning(
            "enrichment.cascade.rate_limit",
            provider=self.label(provider),
            cooldown_seconds=seconds,
            cuota_diaria=daily,
            error=str(exc),
        )

    async def attempt(
        self,
        provider: Provider,
        *,
        system: str,
        user: str,
        max_tokens: int = 4000,
        json_object: bool = True,
    ) -> str:
        """Una petición a UNA pata: sin fallback y sin esperas.

        Es lo que comparten `complete()` y el gate, que necesita saber qué pata
        va a contestar ANTES de cortar el lote. Registra el fallo, aparca la
        pata que da 429 y vuelve a levantar la excepción; qué hacer con los
        demás fallos lo decide quien llama.
        """
        label = self.label(provider)
        try:
            raw = await provider.complete(
                system=system,
                user=user,
                max_tokens=max_tokens,
                json_object=json_object,
            )
            # Un `content` nulo es un 200 que no sirve. Pasa, por ejemplo, si el
            # modelo gasta toda la salida razonando.
            if not (raw or "").strip():
                raise TransientProviderError(f"{provider.name}: respuesta vacía")
        except RateLimitError as exc:
            self._hold_rate_limited(provider, exc)
            raise
        except ProviderError as exc:
            log.warning(
                "enrichment.cascade.provider_error", provider=label, error=str(exc)
            )
            raise
        log.info("enrichment.cascade.complete.ok", provider=label, chars=len(raw))
        return raw

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 4000,
        json_object: bool = True,
    ) -> tuple[str, Provider]:
        """Llamada genérica con fallback. Devuelve (respuesta cruda, pata usada).

        A diferencia de `enrich()`, **levanta `CascadeExhaustedError`** si fallan
        todas las patas. Un fallo total tiene que ser visible: el sembrado de
        la fase 1 se quedó sin enrichment durante todo un run y nadie lo supo.
        """
        errors: list[str] = []

        for provider in self.providers:
            if self._in_cooldown(provider):
                continue
            try:
                raw = await self.attempt(
                    provider,
                    system=system,
                    user=user,
                    max_tokens=max_tokens,
                    json_object=json_object,
                )
            except (RateLimitError, ProviderError) as exc:
                errors.append(f"{self.label(provider)}: {exc}")
                continue
            return raw, provider

        # Nunca en silencio: error, no warning.
        log.error("enrichment.cascade.exhausted", errors=errors)
        raise CascadeExhaustedError("; ".join(errors) or "sin providers disponibles")

    def _in_cooldown(self, provider: Provider) -> bool:
        left = self.seconds_until_available(provider)
        if left <= 0:
            return False
        log.debug(
            "enrichment.cascade.skip_cooldown",
            provider=self.label(provider),
            seconds_left=round(left, 1),
        )
        return True

    async def enrich(
        self,
        *,
        title: str,
        url: str,
        snippet: str,
        body_excerpt: str = "",
    ) -> EnrichmentResult:
        last_error: str | None = None

        for provider in self.providers:
            label = self.label(provider)
            if self._in_cooldown(provider):
                continue

            try:
                result = await provider.enrich(
                    title=title, url=url, snippet=snippet,
                    body_excerpt=body_excerpt,
                )
                log.info(
                    "enrichment.cascade.ok",
                    provider=label,
                    has_organism=bool(result.organism),
                    has_deadline=bool(result.deadline),
                )
                return result
            except RateLimitError as exc:
                self._hold_rate_limited(provider, exc)
                last_error = f"{label}: {exc}"
                continue
            except ProviderError as exc:
                last_error = f"{label}: {exc}"
                log.warning(
                    "enrichment.cascade.provider_error",
                    provider=label,
                    error=str(exc),
                )
                continue

        log.warning("enrichment.cascade.exhausted", last_error=last_error)
        return EnrichmentResult()  # vacío — el crawler conserva sus datos originales
