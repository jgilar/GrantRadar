"""Utilidades de URLs internas del panel.

El panel se publica de cara a internet (Tailscale Funnel), así que cualquier
destino de redirección que venga del cliente —`next` del login, `redirect_to`
de los formularios— hay que tratarlo como no fiable: sin filtrar convertiría el
panel en un redirector abierto para phishing.
"""

from __future__ import annotations


def safe_internal_path(path: str | None, *, fallback: str = "/") -> str:
    """Devuelve `path` solo si es una ruta interna; si no, `fallback`.

    Rechaza absolutos (`https://malo.example`) y protocolo-relativos (`//malo`),
    que el navegador resolvería como sitio externo aunque empiecen por `/`.
    """
    if not path or not path.startswith("/") or path.startswith("//"):
        return fallback
    return path


def with_query(path: str, key: str, value: str) -> str:
    """Añade `key=value` a `path` respetando la query que ya traiga."""
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{key}={value}"
