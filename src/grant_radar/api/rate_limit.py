"""Freno de fuerza bruta para el formulario de acceso.

El panel se publica con Tailscale Funnel, así que `/login` es un endpoint que
cualquiera en internet puede aporrear. Sin freno, una contraseña adivinable
cae sola: el POST se compara y se contesta al instante, sin coste para quien
prueba.

Se usan **dos cubos a la vez**, y es deliberado:

- **Por IP**, para que quien falla se bloquee a sí mismo sin molestar a nadie.
- **Global**, como red de seguridad. La IP se deduce de `X-Forwarded-For`, que
  el cliente puede falsear, así que quien la rote se escaparía del cubo por IP.
  Del global no se escapa. Es más tosco —un ataque sostenido puede dejar el
  formulario bloqueado también para la usuaria— pero el precio es asumible:
  ella entra pinchando el enlace del correo, que lleva pase firmado y no pasa
  por este formulario. El bloqueo le cierra la puerta de atrás, no la de casa.

Todo vive en memoria: un reinicio limpia los contadores. Es suficiente para un
servicio de un proceso, y evita meter estado de seguridad en la BD.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from fastapi import Request

# Intentos fallidos tolerados por IP dentro de la ventana.
PER_IP_MAX_FAILURES = 5
# Tope global, contra rotación de IP falsificada.
GLOBAL_MAX_FAILURES = 30
# Ventana de observación y castigo, en segundos.
WINDOW_SECONDS = 15 * 60
# Cota del diccionario de IPs: sin esto, rotar la cabecera haría crecer la
# memoria sin límite. Al alcanzarla se purga lo más viejo.
MAX_TRACKED_IPS = 10_000


@dataclass(frozen=True)
class RateLimitDecision:
    """`retry_after` en segundos; 0 cuando se permite el intento."""

    allowed: bool
    retry_after: int = 0


@dataclass
class LoginRateLimiter:
    per_ip_max: int = PER_IP_MAX_FAILURES
    global_max: int = GLOBAL_MAX_FAILURES
    window_seconds: int = WINDOW_SECONDS
    max_tracked_ips: int = MAX_TRACKED_IPS

    _by_ip: dict[str, deque[float]] = field(default_factory=dict)
    _global: deque[float] = field(default_factory=deque)

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _evict_if_needed(self, now: float) -> None:
        if len(self._by_ip) <= self.max_tracked_ips:
            return
        for key in [k for k, b in self._by_ip.items() if not b or b[-1] <= now - self.window_seconds]:
            del self._by_ip[key]
        # Si aun así no baja (todas vivas), se tira la mitad más antigua: es
        # preferible olvidar contadores a quedarse sin memoria. El cubo global
        # sigue cubriendo el caso.
        if len(self._by_ip) > self.max_tracked_ips:
            oldest = sorted(self._by_ip, key=lambda k: self._by_ip[k][-1])
            for key in oldest[: len(oldest) // 2]:
                del self._by_ip[key]

    def check(self, key: str, *, now: float | None = None) -> RateLimitDecision:
        """¿Se admite un intento más de esta clave? No registra nada."""
        now = time.monotonic() if now is None else now
        bucket = self._by_ip.get(key)
        if bucket is not None:
            self._prune(bucket, now)
            if len(bucket) >= self.per_ip_max:
                return RateLimitDecision(False, self._retry_after(bucket, now))
        self._prune(self._global, now)
        if len(self._global) >= self.global_max:
            return RateLimitDecision(False, self._retry_after(self._global, now))
        return RateLimitDecision(True)

    def _retry_after(self, bucket: deque[float], now: float) -> int:
        """Cuánto falta para que el intento más viejo salga de la ventana."""
        return max(1, int(bucket[0] + self.window_seconds - now))

    def record_failure(self, key: str, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        bucket = self._by_ip.setdefault(key, deque())
        self._prune(bucket, now)
        bucket.append(now)
        self._prune(self._global, now)
        self._global.append(now)
        self._evict_if_needed(now)

    def reset(self, key: str) -> None:
        """Un acierto limpia el historial de esa IP.

        El cubo global NO se limpia: si se limpiara, bastaría una credencial
        válida propia para reabrir la puerta a un ataque en curso.
        """
        self._by_ip.pop(key, None)


_limiter = LoginRateLimiter()


def get_login_limiter() -> LoginRateLimiter:
    return _limiter


def client_key(request: Request) -> str:
    """Identifica al cliente para el cubo por IP.

    Detrás de Funnel todo llega desde localhost, así que sin mirar
    `X-Forwarded-For` habría una sola clave para el mundo entero y el primer
    atacante bloquearía a todos. La cabecera es falsificable —de ahí el cubo
    global—, pero para el uso normal reparte bien.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else "desconocido"
