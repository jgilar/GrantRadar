"""Parsers de PDF/DOCX/ODT a texto plano + metadata.

Estrategia:
- DOCX: python-docx (rápido, fiable). Devuelve párrafos + headings con estilo.
- ODT: odfpy. Misma idea: párrafos + headings.
- PDF: pypdf primero (rápido). Fallback a pdfminer.six si pypdf devuelve <500 chars.
  PDFs OCR-escaneados sin texto se detectan y devuelven raw_text vacío (skip+log).

Output común: un `ParsedDocument` con (a) texto plano completo y (b) lista de
"párrafos estilados" (texto + flag `is_heading` + `level`). El `sectioner` consume
esto último para detectar secciones.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from grant_radar.corpus.base import SupportedMime

log = structlog.get_logger(__name__)


@dataclass
class StyledParagraph:
    """Párrafo con info de estilo mínima para detectar secciones."""

    text: str
    is_heading: bool = False
    level: int = 0  # 1-6 cuando is_heading=True; 0 si es body


@dataclass
class ParsedDocument:
    file_path: Path
    file_hash: str
    mime_type: SupportedMime
    raw_text: str
    paragraphs: list[StyledParagraph] = field(default_factory=list)
    title: str | None = None


# === Hashing ===

def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# === DOCX ===

def parse_docx(path: Path) -> ParsedDocument:
    from docx import Document  # type: ignore[import-untyped]

    doc = Document(str(path))
    paragraphs: list[StyledParagraph] = []
    raw_parts: list[str] = []

    for p in doc.paragraphs:
        text = (p.text or "").strip()
        if not text:
            continue
        style_name = (p.style.name or "").lower() if p.style else ""
        is_heading = style_name.startswith("heading") or style_name.startswith("título")
        level = 0
        if is_heading:
            m = re.search(r"(\d+)", style_name)
            level = int(m.group(1)) if m else 1
        paragraphs.append(StyledParagraph(text=text, is_heading=is_heading, level=level))
        raw_parts.append(text)

    # Tablas: extraer texto plano (no estructura).
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                t = (cell.text or "").strip()
                if t:
                    paragraphs.append(StyledParagraph(text=t, is_heading=False))
                    raw_parts.append(t)

    title = paragraphs[0].text if paragraphs and paragraphs[0].is_heading else None

    return ParsedDocument(
        file_path=path,
        file_hash=file_sha256(path),
        mime_type="docx",
        raw_text="\n".join(raw_parts),
        paragraphs=paragraphs,
        title=title,
    )


# === ODT ===

def parse_odt(path: Path) -> ParsedDocument:
    from odf import teletype  # type: ignore[import-untyped]
    from odf.opendocument import load  # type: ignore[import-untyped]

    odt = load(str(path))
    paragraphs: list[StyledParagraph] = []
    raw_parts: list[str] = []

    # Headings primero — se preserva orden vía recorrido del árbol completo.
    for elem in odt.text.childNodes:
        node_name = getattr(elem, "qname", (None, ""))[1] if hasattr(elem, "qname") else ""
        text = teletype.extractText(elem).strip()
        if not text:
            continue
        if node_name == "h":
            level_attr = elem.getAttribute("outlinelevel") or "1"
            try:
                level = int(level_attr)
            except (TypeError, ValueError):
                level = 1
            paragraphs.append(StyledParagraph(text=text, is_heading=True, level=level))
        elif node_name == "p":
            paragraphs.append(StyledParagraph(text=text, is_heading=False))
        else:
            paragraphs.append(StyledParagraph(text=text, is_heading=False))
        raw_parts.append(text)

    title = paragraphs[0].text if paragraphs and paragraphs[0].is_heading else None

    return ParsedDocument(
        file_path=path,
        file_hash=file_sha256(path),
        mime_type="odt",
        raw_text="\n".join(raw_parts),
        paragraphs=paragraphs,
        title=title,
    )


# === PDF ===

_HEADING_HINT_RE = re.compile(
    r"^(?:[IVX]+\.|[0-9]+\.|[0-9]+\.[0-9]+\.?)\s+\S",  # "I.", "1.", "1.1."
)


def _pypdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception as exc:  # pypdf puede fallar en páginas concretas
            log.warning("pdf.pypdf.page_error", path=str(path), error=str(exc))
    return "\n".join(parts)


def _pdfminer_text(path: Path) -> str:
    from pdfminer.high_level import extract_text  # type: ignore[import-untyped]

    try:
        return extract_text(str(path)) or ""
    except Exception as exc:
        log.warning("pdf.pdfminer.error", path=str(path), error=str(exc))
        return ""


def parse_pdf(path: Path) -> ParsedDocument:
    raw_text = _pypdf_text(path)
    if len(raw_text.strip()) < 500:
        # Fallback a pdfminer si pypdf devuelve poco (PDFs con layout complejo).
        log.info("pdf.fallback_to_pdfminer", path=str(path), pypdf_chars=len(raw_text))
        raw_text = _pdfminer_text(path) or raw_text

    if not raw_text.strip():
        log.warning("pdf.empty_text_likely_ocr_scan", path=str(path))

    # Heurística para construir paragraphs desde texto plano de PDF:
    # cada línea no vacía es un paragraph; si matchea patrón de heading, es heading.
    paragraphs: list[StyledParagraph] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        is_heading = bool(_HEADING_HINT_RE.match(line)) or (
            len(line) < 80 and line == line.upper() and any(c.isalpha() for c in line)
        )
        paragraphs.append(StyledParagraph(text=line, is_heading=is_heading, level=1 if is_heading else 0))

    title = paragraphs[0].text if paragraphs and paragraphs[0].is_heading else None

    return ParsedDocument(
        file_path=path,
        file_hash=file_sha256(path),
        mime_type="pdf",
        raw_text=raw_text,
        paragraphs=paragraphs,
        title=title,
    )


# === Dispatcher ===

def parse_document(path: Path) -> ParsedDocument:
    """Parsea un fichero a `ParsedDocument` según su extensión.

    Lanza ValueError si la extensión no está soportada.
    """
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "docx":
        return parse_docx(path)
    if suffix == "odt":
        return parse_odt(path)
    if suffix == "pdf":
        return parse_pdf(path)
    raise ValueError(f"Extensión no soportada: {suffix} ({path.name})")


SUPPORTED_EXTENSIONS: set[str] = {"pdf", "docx", "odt"}
