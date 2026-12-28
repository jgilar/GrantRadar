"""Autenticación del panel: contraseña única + sesión por cookie.

El panel se publica con Tailscale Funnel, es decir **de cara a todo internet**,
y expone endpoints POST que cambian estado y disparan generación de borradores.
Eso impone tres reglas:

1. **Fail closed.** Sin `GRANT_API_TOKEN` configurado no se sirve nada fuera de
   las rutas públicas. Antes, un token vacío desactivaba el middievare entero:
   detrás de un túnel eso habría dejado el panel abierto.
2. **El secreto no viaja en las URLs del correo.** Los enlaces que se envían
   apuntan a `/opportunities/{id}` a secas; quien no tenga sesión aterriza en
   `/login`. Una URL con `?token=` acaba en historiales, reenvíos y logs.
3. **La sesión es una cookie derivada**, no el token en claro: si la cookie se
   filtra, no revela la contraseña.

Se mantiene `X-Grant-Token` para clientes no interactivos (curl, scripts).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

# Rutas que se sirven sin sesión: healthcheck de Docker, métricas y el propio
# formulario de acceso.
PUBLIC_PATHS: tuple[str, ...] = (
    "/health",
    "/metrics",
    "/static/",
    "/login",
)

SESSION_COOKIE = "grant_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 días


def session_value(token: str) -> str:
    """Valor de la cookie: derivado del token, nunca el token."""
    return hmac.new(token.encode("utf-8"), b"grant-session-v1", hashlib.sha256).hexdigest()


def check_password(provided: str, expected: str) -> bool:
    """Comparación en tiempo constante."""
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def sign_access(token: str, *, expires_at: int) -> str:
    """Firma un pase de acceso con caducidad, para los enlaces del correo.

    Sin esto la usuaria tendría que teclear la contraseña la primera vez en
    cada navegador. Con esto pincha el enlace del aviso y entra.

    El compromiso es explícito: **quien tenga el correo, entra** hasta que el
    pase caduque. Se acepta porque el correo va a su bandeja privada, el
    contenido del panel son convocatorias públicas y la acción con coste
    (generar un borrador) es reversible. El pase no contiene la contraseña ni
    permite deducirla.
    """
    sig = hmac.new(
        token.encode("utf-8"), f"access:{expires_at}".encode(), hashlib.sha256
    ).hexdigest()[:32]
    return f"{expires_at}.{sig}"


def verify_access(pass_value: str, token: str, *, now: int) -> bool:
    if not pass_value or not token or "." not in pass_value:
        return False
    raw_expiry, _, _ = pass_value.partition(".")
    try:
        expires_at = int(raw_expiry)
    except ValueError:
        return False
    if expires_at < now:
        return False
    return hmac.compare_digest(pass_value, sign_access(token, expires_at=expires_at))


def set_session_cookie(response, token: str, *, secure: bool = True) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session_value(token),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=secure,
        samesite="lax",
    )


class TokenAuthMiddleware(BaseHTTPMiddleware):
    """Exige sesión válida, cabecera o pase firmado.

    `published` indica que el panel está expuesto fuera del servidor (hay
    `GRANT_DASHBOARD_BASE_URL`). Marca la diferencia entre las dos situaciones:

    - **No publicado y sin contraseña** → modo local, no se bloquea. Es el caso
      de los tests y de un `serve` en el portátil.
    - **Publicado y sin contraseña** → 503. Un panel de cara a internet sin
      contraseña es un descuido de configuración, no una elección; se rechaza
      en vez de servirlo.
    """

    def __init__(self, app, *, expected_token: str, published: bool = False) -> None:
        super().__init__(app)
        self.expected_token = expected_token or ""
        self.published = published

    def _is_authenticated(self, request: Request) -> bool:
        cookie = request.cookies.get(SESSION_COOKIE, "")
        if cookie and hmac.compare_digest(cookie, session_value(self.expected_token)):
            return True
        header = request.headers.get("X-Grant-Token", "")
        return bool(header) and check_password(header, self.expected_token)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable],
    ):
        path = request.url.path
        if any(path.startswith(p) for p in PUBLIC_PATHS):
            return await call_next(request)

        if not self.expected_token:
            if self.published:
                # Publicado sin contraseña: se rechaza en vez de servirlo.
                return JSONResponse(
                    {
                        "detail": "panel publicado sin GRANT_API_TOKEN: "
                        "configúralo o retira GRANT_DASHBOARD_BASE_URL"
                    },
                    status_code=503,
                )
            return await call_next(request)  # modo local

        if self._is_authenticated(request):
            return await call_next(request)

        # Pase firmado del correo (`?acceso=`) o contraseña en la query. Ambos
        # se canjean por cookie y se limpian de la barra de direcciones para no
        # quedar en el historial.
        pase = request.query_params.get("acceso", "")
        query_token = request.query_params.get("token", "")
        valid_pass = pase and verify_access(
            pase, self.expected_token, now=int(time.time())
        )
        valid_token = query_token and check_password(query_token, self.expected_token)
        if valid_pass or valid_token:
            clean = request.url.remove_query_params("acceso").remove_query_params("token")
            response = RedirectResponse(str(clean), status_code=303)
            set_session_cookie(response, self.expected_token, secure=_is_https(request))
            return response

        accept = request.headers.get("Accept", "")
        if "text/html" in accept.lower():
            target = f"/login?next={request.url.path}"
            return RedirectResponse(target, status_code=303)
        return JSONResponse({"detail": "unauthorized"}, status_code=401)


def _is_https(request: Request) -> bool:
    """Tailscale Funnel termina TLS y reenvía por HTTP, así que el esquema de
    la petición no basta: manda `X-Forwarded-Proto` si viene."""
    forwarded = request.headers.get("X-Forwarded-Proto", "")
    if forwarded:
        return forwarded.split(",")[0].strip() == "https"
    return request.url.scheme == "https"
