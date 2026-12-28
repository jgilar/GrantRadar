"""Estado compartido del discovery en curso (disparo manual y job diario).

Existe porque el descubrimiento se puede lanzar desde dos sitios —el botón del
panel y el `discovery_daily` del scheduler— y ambos consumen la misma cuota de
Tavily y mandan el mismo correo. Sin un guardián común, un clic a las 00:00
duplicaría peticiones y avisos.

Además es la única fuente de la que el panel puede sacar feedback: `run_once`
tarda minutos y corre en background, así que la vista necesita saber si hay una
búsqueda viva y cómo acabó la última.

Vive en memoria a propósito: es estado de proceso, no histórico. Un reinicio lo
pierde y eso es correcto —no hay búsqueda en curso tras un reinicio.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

Trigger = Literal["manual", "scheduled"]


@dataclass(frozen=True)
class DiscoverySnapshot:
    """Foto inmutable del estado, para pasarla a las plantillas sin sorpresas."""

    running: bool
    trigger: Trigger | None
    started_at: datetime | None
    finished_at: datetime | None
    discovered: int
    new_in_db: int
    notifiable: int
    error: str | None

    @property
    def has_finished_run(self) -> bool:
        return not self.running and self.finished_at is not None

    @property
    def elapsed_seconds(self) -> int | None:
        """Segundos desde que arrancó la búsqueda en curso."""
        if not self.running or self.started_at is None:
            return None
        return int((datetime.now(UTC) - self.started_at).total_seconds())


class DiscoveryTracker:
    """Guardián de exclusión mutua + resultado del último run.

    `try_claim` es deliberadamente síncrono: quien lo llama debe reservar el
    turno ANTES de ceder el control al event loop. Comprobar y reservar en dos
    pasos con un `await` en medio dejaría pasar dos clics seguidos.
    """

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._before_claim: DiscoverySnapshot | None = None
        self.reset()

    def reset(self) -> None:
        with self._mutex:
            self._running = False
            self._trigger: Trigger | None = None
            self._started_at: datetime | None = None
            self._finished_at: datetime | None = None
            self._discovered = 0
            self._new_in_db = 0
            self._notifiable = 0
            self._error: str | None = None

    def try_claim(self, trigger: Trigger) -> bool:
        """Reserva el turno. False si ya hay una búsqueda en marcha."""
        with self._mutex:
            if self._running:
                return False
            self._before_claim = self._snapshot()
            self._running = True
            self._trigger = trigger
            self._started_at = datetime.now(UTC)
            self._finished_at = None
            self._error = None
            self._discovered = 0
            self._new_in_db = 0
            self._notifiable = 0
            return True

    def finish_ok(self, *, discovered: int, new_in_db: int, notifiable: int) -> None:
        with self._mutex:
            self._running = False
            self._finished_at = datetime.now(UTC)
            self._discovered = discovered
            self._new_in_db = new_in_db
            self._notifiable = notifiable
            self._error = None

    def finish_error(self, error: str) -> None:
        with self._mutex:
            self._running = False
            self._finished_at = datetime.now(UTC)
            self._error = error

    def release(self) -> None:
        """Suelta el turno como si no se hubiera cogido.

        Es para quien lo reserva sin ser una búsqueda —el reintento de la
        mañana—: el panel vuelve a enseñar el resultado de la última de verdad.
        """
        with self._mutex:
            before = self._before_claim
            if not self._running or before is None:
                return
            self._running = False
            self._trigger = before.trigger
            self._started_at = before.started_at
            self._finished_at = before.finished_at
            self._discovered = before.discovered
            self._new_in_db = before.new_in_db
            self._notifiable = before.notifiable
            self._error = before.error

    def snapshot(self) -> DiscoverySnapshot:
        with self._mutex:
            return self._snapshot()

    def _snapshot(self) -> DiscoverySnapshot:
        """La foto, para quien ya tiene el cerrojo."""
        return DiscoverySnapshot(
            running=self._running,
            trigger=self._trigger,
            started_at=self._started_at,
            finished_at=self._finished_at,
            discovered=self._discovered,
            new_in_db=self._new_in_db,
            notifiable=self._notifiable,
            error=self._error,
        )


_tracker: DiscoveryTracker | None = None
_tracker_lock = threading.Lock()


def discovery_tracker() -> DiscoveryTracker:
    """Instancia única del proceso."""
    global _tracker
    with _tracker_lock:
        if _tracker is None:
            _tracker = DiscoveryTracker()
        return _tracker
