"""Descarga de URLs y extracción del primer trozo de texto significativo.

Usado por el gate (snippet de apoyo cuando el título es genérico, típico de
DOCM con `<title>disposicion</title>`) y por los watchers, que hashean el
texto principal de la página para detectar cambios.

Estrategia:
- HTML: selectolax → primer h1/h2 + primeros párrafos hasta `MAX_CHARS`.
- PDF: pypdf → primera página, primeros `MAX_CHARS` caracteres.
- DOCX: python-docx → primeros 5 párrafos.
- Otros: respuesta cruda si es texto UTF-8.

Timeouts cortos. Si falla, devuelve string vacío y el caller usa el title
de Tavily tal cual.
"""

from __future__ import annotations

import io
import re
from urllib.parse import urlparse

import httpx
import structlog

log = structlog.get_logger(__name__)

MAX_CHARS = 3500              # ~30 líneas. Cubre títulos largos del DOCM.
PDF_MAX_LINES = 30            # primeras 30 líneas significativas del PDF
HTML_MAX_BLOCKS = 30          # primeros 30 bloques (h1/h2/p/li)
TIMEOUT_S = 8.0
MAX_BYTES = 5 * 1024 * 1024   # 5MB cap


_WEAK_TITLE_TOKENS = {
    "disposicion", "disposiciones", "descargararchivo",
    "verarchivohtml", "docm", "jccm", "convocatorias",
    "boe", "bdns", "i.- disposiciones generales",
    "ii.- autoridades y personal", "iii.- otras disposiciones",
    "v.- anuncios", "boletín oficial", "diario oficial",
    "santander.com", "ibercaja.es", "lacaixa",
}


def is_weak_title(title: str) -> bool:
    """Heurística: ¿este título es lo suficientemente malo para que valga la
    pena descargar la URL completa?"""
    t = title.strip().lower()
    if not t:
        return True
    if len(t) < 40:
        return True
    for token in _WEAK_TITLE_TOKENS:
        # match exacto o si el título es muy corto y contiene el token
        if t == token or (len(t) < 60 and token in t):
            return True
    # Si parece nombre de fichero (.do .html .pdf)
    if re.search(r"\.(do|html|htm|pdf|aspx)\b", t, re.IGNORECASE):
        return True
    return False


def _extract_html(html_bytes: bytes) -> str:
    """Extrae primer h1/h2 + primeros párrafos significativos.

    Estrategia: primero todos los headings (h1/h2/h3), luego los primeros N
    párrafos/items. Hasta `HTML_MAX_BLOCKS` bloques o `MAX_CHARS` chars.
    Suficiente para captar títulos largos del DOCM que ocupan 4-5 líneas.
    """
    from selectolax.parser import HTMLParser

    try:
        tree = HTMLParser(html_bytes)
    except Exception:
        return ""

    parts: list[str] = []
    seen = set()

    def _add(text: str) -> None:
        text = text.strip()
        if 10 <= len(text) <= 1500 and text not in seen:
            parts.append(text)
            seen.add(text)

    body = tree.body
    if body is None:
        return ""

    # Headings primero (señal más fuerte de tema)
    for h in body.css("h1, h2, h3"):
        _add(h.text(deep=True, separator=" "))
        if len(parts) >= HTML_MAX_BLOCKS or sum(len(p) for p in parts) > MAX_CHARS:
            break

    # Luego primeros párrafos / list items
    for p in body.css("p, li"):
        _add(p.text(deep=True, separator=" "))
        if len(parts) >= HTML_MAX_BLOCKS or sum(len(p) for p in parts) > MAX_CHARS:
            break

    text = "\n".join(parts)
    return text[:MAX_CHARS]


def extract_main_text(html_bytes: bytes) -> str:
    """API pública de `_extract_html`. La usan los watchers para hashear el
    contenido relevante de una página de convocatorias, ignorando maquetación."""
    return _extract_html(html_bytes)


def _extract_pdf(pdf_bytes: bytes) -> str:
    """Extrae texto de la(s) primera(s) página(s) del PDF.

    Recorre páginas hasta tener `PDF_MAX_LINES` líneas significativas o
    alcanzar `MAX_CHARS`. Algunos PDFs DOCM tienen el título partido en
    varias líneas y otros lo siguen en la página 2 (cuando la 1 es mucho
    blanco/cabecera) — por eso no nos limitamos a la primera página.
    """
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return ""
        lines: list[str] = []
        for page in reader.pages[:3]:        # máx. 3 páginas
            text = page.extract_text() or ""
            for line in text.split("\n"):
                line = line.strip()
                if 5 < len(line) < 1500:
                    lines.append(line)
                    if (
                        len(lines) >= PDF_MAX_LINES
                        or sum(len(line_) for line_ in lines) > MAX_CHARS
                    ):
                        break
            if len(lines) >= PDF_MAX_LINES:
                break
        return "\n".join(lines[:PDF_MAX_LINES])[:MAX_CHARS]
    except Exception as exc:
        log.debug("content_fetcher.pdf_error", error=str(exc))
        return ""


def _extract_docx(docx_bytes: bytes) -> str:
    """Extrae texto de los primeros N párrafos del DOCX."""
    try:
        from docx import Document
        doc = Document(io.BytesIO(docx_bytes))
        paragraphs = [
            p.text.strip() for p in doc.paragraphs
            if 5 < len(p.text.strip()) < 1500
        ]
        return "\n".join(paragraphs[:HTML_MAX_BLOCKS])[:MAX_CHARS]
    except Exception as exc:
        log.debug("content_fetcher.docx_error", error=str(exc))
        return ""


def _detect_kind(content_type: str, url: str) -> str:
    """html | pdf | docx | other"""
    ct = (content_type or "").lower()
    if "pdf" in ct or url.lower().endswith(".pdf"):
        return "pdf"
    if "wordprocessingml" in ct or url.lower().endswith(".docx"):
        return "docx"
    if "html" in ct or "xhtml" in ct or url.lower().endswith((".html", ".htm")):
        return "html"
    # Por defecto, asumir HTML si la URL es web
    if urlparse(url).scheme in ("http", "https"):
        return "html"
    return "other"


async def fetch_excerpt(
    url: str, *, client: httpx.AsyncClient | None = None
) -> str:
    """Descarga la URL y devuelve un excerpt textual del comienzo del
    documento. Devuelve string vacío en cualquier error (best-effort)."""
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=TIMEOUT_S,
            follow_redirects=True,
            headers={"User-Agent": "GrantRadar/1.0"},
        )
    try:
        resp = await client.get(url)
        if resp.status_code >= 400:
            return ""
        if int(resp.headers.get("content-length", "0") or "0") > MAX_BYTES:
            return ""
        content_type = resp.headers.get("content-type", "")
        kind = _detect_kind(content_type, url)
        body = resp.content
        if len(body) > MAX_BYTES:
            return ""

        if kind == "pdf":
            return _extract_pdf(body)
        if kind == "docx":
            return _extract_docx(body)
        if kind == "html":
            return _extract_html(body)
        # Otros formatos: intentar como UTF-8 plano
        try:
            return body.decode("utf-8", errors="replace")[:MAX_CHARS]
        except Exception:
            return ""
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        log.debug("content_fetcher.error", url=url, error=str(exc))
        return ""
    except Exception as exc:
        log.warning("content_fetcher.unexpected", url=url, error=str(exc))
        return ""
    finally:
        if owns_client:
            await client.aclose()
