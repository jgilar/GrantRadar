"""Formulario de acceso al panel.

Es la vía de respaldo: lo normal es entrar pinchando el enlace del correo, que
ya lleva un pase firmado. Esta pantalla cubre el caso de abrir el panel a pelo
o de un pase caducado.
"""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from grant_radar.api.auth import (
    _is_https,
    check_password,
    set_session_cookie,
)
from grant_radar.api.rate_limit import client_key, get_login_limiter
from grant_radar.api.urls import safe_internal_path

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = "/") -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "login.html",
        {"next_url": safe_internal_path(next), "error": None},
    )


@router.post("/login")
async def login_submit(
    request: Request,
    password: str = Form(...),
    next: str = Form("/"),
):
    settings = request.app.state.settings
    destination = safe_internal_path(next)
    templates = request.app.state.templates

    limiter = get_login_limiter()
    key = client_key(request)
    decision = limiter.check(key)
    if not decision.allowed:
        minutos = max(1, round(decision.retry_after / 60))
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next_url": destination,
                "error": (
                    "Demasiados intentos fallidos. "
                    f"Vuelve a probar dentro de {minutos} minuto(s)."
                ),
            },
            status_code=429,
            headers={"Retry-After": str(decision.retry_after)},
        )

    if not check_password(password, settings.api_token):
        limiter.record_failure(key)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"next_url": destination, "error": "Contraseña incorrecta."},
            status_code=401,
        )

    limiter.reset(key)
    response = RedirectResponse(destination, status_code=303)
    set_session_cookie(response, settings.api_token, secure=_is_https(request))
    return response
