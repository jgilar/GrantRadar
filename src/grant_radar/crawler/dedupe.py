"""Deduplicación de opportunities por hash de URL + título normalizado."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlparse

_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "ref", "source",
}


def normalize_url(url: str) -> str:
    """Normaliza URL: lowercase host, sin query strings de tracking, sin fragmento, sin trailing slash."""
    parsed = urlparse(url.strip())
    host = parsed.hostname.lower() if parsed.hostname else ""
    path = parsed.path.rstrip("/")
    # Filtrar query params de tracking; mantener los significativos.
    query = ""
    if parsed.query:
        kept: list[str] = []
        for pair in parsed.query.split("&"):
            if not pair:
                continue
            key = pair.split("=", 1)[0].lower()
            if key not in _TRACKING_PARAMS:
                kept.append(pair)
        if kept:
            query = "?" + "&".join(sorted(kept))
    scheme = (parsed.scheme or "https").lower()
    return f"{scheme}://{host}{path}{query}"


def normalize_title(title: str) -> str:
    """Normaliza título: lowercase, NFKD, sin tildes, espacios colapsados."""
    nfkd = unicodedata.normalize("NFKD", title)
    no_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    cleaned = re.sub(r"\s+", " ", no_accents.lower()).strip()
    return cleaned


def fingerprint(url: str, title: str) -> str:
    """SHA-256 sobre URL normalizada + título normalizado."""
    n_url = normalize_url(url)
    n_title = normalize_title(title)
    payload = f"{n_url}::{n_title}".encode()
    return hashlib.sha256(payload).hexdigest()
