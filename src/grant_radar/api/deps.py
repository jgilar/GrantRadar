"""Dependencies inyectables a las routes."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates

from grant_radar.config.settings import Settings


def get_settings_dep(request: Request) -> Settings:
    """Devuelve la instancia de Settings que `build_app` colgó en app.state.

    De este modo los tests pueden inyectar un Settings ad-hoc via
    `build_app(custom_settings)` sin tocar el singleton global.
    """
    return request.app.state.settings


def get_templates_dep(app: FastAPI) -> Jinja2Templates:
    """Recupera el `Jinja2Templates` instanciado en `app.state.templates`."""
    return app.state.templates
