"""Extractor de PDFs de convocatorias.

Para una `Opportunity`, intenta:
1. Localizar la URL del PDF de la convocatoria (puede ser la propia url, o un PDF
   linkeado desde la página HTML).
2. Descargarlo a `data/convocatorias/<sha256>.pdf` (idempotente por hash).
3. Extraer texto plano (vía `corpus.parsers.parse_pdf`).
4. Persistir en `convocatorias_pdfs` linkeado a la opportunity.
5. Heurísticas extra sobre el texto: importe, plazo, líneas elegibles → llenan
   campos opcionales en `Opportunity` que el filtro / la dashboard pueden usar.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urljoin

import aiosqlite
import httpx
import structlog

from grant_radar.corpus.metadata import extract_amount
from grant_radar.corpus.parsers import parse_pdf
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import rules
from grant_radar.storage.db import connect

log = structlog.get_logger(__name__)


# === Heurísticas de plazo / requisitos ===


def extract_deadline(text: str, *, today: date | None = None) -> date | None:
    """Fecha límite de presentación leída del texto, si la hay.

    El catálogo de patrones vive ahora en `deadline.rules`: aquí solo quedaba
    «hasta el N de MES de AAAA», que se dejaba fuera la mitad de las formas de
    decirlo y todos los plazos relativos. Se conserva la firma porque
    `diff_engine.change_summary` compara plazos entre ediciones y solo necesita
    la fecha, sin procedencia.

    `allow_past=True` justamente por ese uso: el diff lee la convocatoria del
    año pasado, donde una fecha vencida es el dato correcto. El descubrimiento
    NO pasa por aquí — usa `deadline.resolver`, que sí descarta lo caducado.
    """
    reference = today or datetime.now(UTC).date()
    return rules.extract_deadline_from_text(
        text, today=reference, allow_past=True
    ).fecha


_LINEAS_RE = re.compile(
    r"(?:l[íi]neas?\s+(?:elegibles|de\s+actuaci[óo]n|subvencionables)|"
    r"actuaciones\s+subvencionables|programas\s+elegibles)\s*[:\.]\s*([^\n]{20,500})",
    re.IGNORECASE,
)


def extract_eligible_lines(text: str) -> list[str]:
    """Extrae líneas elegibles si están enumeradas explícitamente."""
    head = text[:8000]
    matches = _LINEAS_RE.findall(head)
    out: list[str] = []
    for m in matches:
        # Cortar por separadores comunes: ;, en-dash, em-dash o numeros enumerados.
        parts = re.split(r"[;–—]|\b\d+[\.\)]\s+", m)  # noqa: RUF001
        for p in parts:
            cleaned = p.strip(" .,:")
            if 5 < len(cleaned) < 200:
                out.append(cleaned)
    return out


# === Descarga + persistencia ===

@dataclass
class ExtractionResult:
    pdf_id: int | None
    pdf_path: Path | None
    extracted_text: str
    deadline: date | None
    amount_eur: int | None
    eligible_lines: list[str]
    error: str | None = None
    # URL pública de la que salió el documento. `pdf_path` es una ruta DENTRO
    # del contenedor (`/data/convocatorias/<sha256>.pdf`) y no sirve como
    # enlace: el correo la pintaba como «documento de origen» justo debajo de la
    # cita que justifica la fecha, es decir, exactamente donde la usuaria iría a
    # comprobarla, y no llevaba a ninguna parte.
    source_url: str | None = None


@dataclass(frozen=True)
class CachedDocument:
    """Fila de `convocatorias_pdfs` con lo que hace falta para decidir si vale."""

    pdf_id: int
    file_path: Path
    text: str
    source_url: str | None
    downloaded_at: datetime | None


def _looks_like_pdf_url(url: str) -> bool:
    """¿Vale la pena pedir esta URL directamente, sin buscar un enlace dentro?

    `iddocumento` es el endpoint de documentos de BDNS: no acaba en `.pdf`
    porque el nombre del fichero va en la cabecera, pero sirve el PDF directo.
    Reconocerlo ahorra la petición de sondeo y una descarga entera repetida.
    """
    lowered = url.lower()
    return (
        lowered.endswith(".pdf")
        or "url_pdf" in lowered
        or "iddocumento=" in lowered
    )


def _file_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# PDFs de maquetación que cuelgan de cualquier página institucional. Sin este
# filtro, el primer `href` de la ficha de BDNS suele ser el logo de la sede.
_CHROME_PDF_RE = re.compile(
    r"logo|cabecera|pie(?:_|-)|firma|banner|plantilla|accesibilidad",
    re.IGNORECASE,
)


def _looks_like_pdf(content: bytes) -> bool:
    """¿Los primeros bytes son los de un PDF?

    El `content-type` de un servidor público miente a menudo —BDNS sirve sus
    PDF como `application/octet-stream`, y más de una sede devuelve un HTML de
    error con `200 OK` y `content-type: application/pdf`—, así que lo que manda
    es la cabecera del fichero.
    """
    return content[:5] == b"%PDF-"


async def _resolve_pdf_url(client: httpx.AsyncClient, html_url: str) -> str | None:
    """Si la URL es HTML, intenta encontrar un link a PDF dentro."""
    try:
        response = await client.get(html_url, timeout=30.0, follow_redirects=True)
        response.raise_for_status()
        ctype = response.headers.get("content-type", "").lower()
        if "pdf" in ctype or _looks_like_pdf(response.content[:5]):
            # La URL ya servía PDF
            return html_url
        body = response.text
    except httpx.HTTPError as exc:
        log.warning("extractor.fetch_html.error", url=html_url, error=str(exc))
        return None

    # Buscar el primer link PDF real del HTML, saltando la maquetación.
    for match in re.finditer(r'href=["\']([^"\']+\.pdf)["\']', body, re.IGNORECASE):
        pdf_url: str = match.group(1)
        if _CHROME_PDF_RE.search(pdf_url):
            continue
        # `urljoin` incondicional: resuelve tanto `/ruta/x.pdf` como `./x.pdf` o
        # `x.pdf` a secas, y deja intacta la que ya venía absoluta. Antes solo se
        # trataba el caso de la barra inicial, así que los enlaces relativos —los
        # más comunes en las sedes municipales— se pedían tal cual y el cliente
        # los rechazaba por no llevar esquema.
        #
        # La base es la URL FINAL, no la pedida: si hubo redirección, los enlaces
        # relativos del HTML cuelgan de donde acabó, no de donde se empezó.
        base = str(response.url)
        return urljoin(base, pdf_url)
    return None


async def extract_convocatoria_pdf(
    opp: Opportunity,
    *,
    db_path: Path,
    convocatorias_dir: Path,
    client: httpx.AsyncClient | None = None,
    skip_if_already_downloaded: bool = True,
    source_urls: Sequence[str] = (),
    skip_urls: Sequence[str] = (),
    request_pacer: Callable[[str], Awaitable[None]] | None = None,
) -> ExtractionResult:
    """Descarga el PDF de la convocatoria asociada a la opportunity y extrae
    metadata estructurada. Idempotente por hash del PDF.

    `source_urls` se prueba en orden ANTES que `opp.url`. Para BDNS `opp.url` es
    la ficha del registro, que no contiene el articulado: el texto está en
    `documentos[]` del detalle, y es ahí donde se dice el plazo de las
    convocatorias que llegan sin `fechaFinSolicitud`. Quien llama decide el
    orden; `deadline.resolver` pone el documento de la convocatoria por delante
    de las bases reguladoras, que no fijan plazo.

    Lo que venga en `source_urls` se normaliza antes de pedirlo: el registro
    mete ahí hostnames sin esquema y nombres de diario oficial.

    `skip_urls` son candidatos ya probados que no sirvieron, para que un
    reintento pruebe el SIGUIENTE de la lista. `request_pacer` se espera antes
    de cada petición y es la cortesía hacia sedes públicas: aquí no hay
    equivalente al `DETAIL_DELAY_SECONDS` del crawler de BDNS.
    """
    if opp.id is None:
        raise ValueError("opportunity sin id (debe persistirse antes de extraer)")

    convocatorias_dir.mkdir(parents=True, exist_ok=True)

    # Si ya hay un PDF descargado para esta opportunity, lo reutilizamos.
    if skip_if_already_downloaded:
        cached = await get_convocatoria_document(opp.id, db_path)
        if cached is not None:
            return ExtractionResult(
                pdf_id=cached.pdf_id,
                pdf_path=cached.file_path,
                extracted_text=cached.text,
                deadline=extract_deadline(cached.text),
                amount_eur=extract_amount(cached.text),
                eligible_lines=extract_eligible_lines(cached.text),
                source_url=cached.source_url,
            )

    from grant_radar.crawler.bdns import normalize_registry_url

    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=60.0, follow_redirects=True)

    # URLs que ya se probaron y no sirvieron. Es lo que convierte un reintento en
    # algo distinto de repetir la misma descarga: sin esto, una convocatoria
    # cuyo primer candidato son las bases reguladoras —que por diseño remiten a
    # la convocatoria para el plazo— volvería a bajarse las mismas bases para
    # siempre.
    descartadas = {normalize_registry_url(u) for u in skip_urls if u}

    try:
        # 1. Determinar URL del PDF: las bases primero, la ficha como último
        #    recurso.
        pdf_url = None
        for raw_candidate in [*source_urls, opp.url]:
            candidate = normalize_registry_url(raw_candidate)
            if not candidate or candidate in descartadas:
                continue
            if request_pacer is not None:
                await request_pacer(candidate)
            if _looks_like_pdf_url(candidate):
                pdf_url = candidate
                break
            pdf_url = await _resolve_pdf_url(client, candidate)
            if pdf_url is not None and pdf_url not in descartadas:
                break
            pdf_url = None
        if pdf_url is None:
            return ExtractionResult(
                pdf_id=None, pdf_path=None,
                extracted_text="",
                deadline=None, amount_eur=None, eligible_lines=[],
                error="no se encontró link PDF en la página",
            )

        # 2. Descargar.
        try:
            if request_pacer is not None:
                await request_pacer(pdf_url)
            response = await client.get(pdf_url, timeout=60.0)
            response.raise_for_status()
            pdf_bytes = response.content
        except httpx.HTTPError as exc:
            return ExtractionResult(
                pdf_id=None, pdf_path=None,
                extracted_text="",
                deadline=None, amount_eur=None, eligible_lines=[],
                error=f"fallo descarga PDF: {exc}",
            )

        # 2b. Comprobar que ES un PDF antes de que toque la caché.
        #
        # Sin esto, una sede que responde `200 OK` con su página de error deja un
        # `<sha256>.pdf` que en realidad es HTML. Y como la caché se indexa por
        # hash y no caduca nunca, esa basura se queda: `parse_pdf` la reabre en
        # cada pasada, pypdf avisa con «invalid pdf header: b'<!DOC'» y el
        # extracto sale vacío para siempre. Se descarta aquí y se vuelve a
        # intentar en la siguiente pasada, que es lo que se quiere.
        if not _looks_like_pdf(pdf_bytes):
            log.info(
                "extractor.descarga_no_es_pdf",
                url=pdf_url,
                content_type=response.headers.get("content-type"),
                primeros_bytes=pdf_bytes[:12].hex(),
            )
            return ExtractionResult(
                pdf_id=None, pdf_path=None,
                extracted_text="",
                deadline=None, amount_eur=None, eligible_lines=[],
                error="lo descargado no es un PDF (no se cachea)",
            )

        file_hash = _file_sha256(pdf_bytes)

        # 3. Idempotencia por hash global (varias opps pueden compartir el mismo PDF).
        async with connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT id, file_path FROM convocatorias_pdfs WHERE file_hash = ? LIMIT 1",
                (file_hash,),
            )
            existing = await cursor.fetchone()
            if existing:
                pdf_path = Path(existing["file_path"])
                pdf_id = existing["id"]
                # Aún así enlazar a esta opp si no estaba (podríamos crear vínculo
                # explícito en M+; por ahora con que conste un registro basta).
            else:
                pdf_path = convocatorias_dir / f"{file_hash}.pdf"
                if not pdf_path.exists():
                    await asyncio.to_thread(pdf_path.write_bytes, pdf_bytes)
                # Parsear texto EN UN HILO. `parse_pdf` es pypdf con caída a
                # pdfminer: CPU síncrona pura, y esto corre en el job del
                # scheduler, dentro del mismo proceso que sirve el panel. Un PDF
                # de 140.000 caracteres congelaba todas las peticiones de la
                # usuaria mientras parseaba. WAL no ayudaba aquí: el problema no
                # eran los locks de SQLite, era el event loop bloqueado.
                parsed = await asyncio.to_thread(parse_pdf, pdf_path)
                cursor = await conn.execute(
                    """
                    INSERT INTO convocatorias_pdfs (
                        opportunity_id, file_hash, file_path, source_url,
                        extracted_text, n_chars, downloaded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        opp.id,
                        file_hash,
                        str(pdf_path),
                        pdf_url,
                        parsed.raw_text,
                        len(parsed.raw_text),
                        datetime.now(UTC).isoformat(),
                    ),
                )
                await conn.commit()
                pdf_id = int(cursor.lastrowid)  # type: ignore[arg-type]

            # Recuperar texto siempre (sea nuevo o existente).
            cursor = await conn.execute(
                "SELECT extracted_text FROM convocatorias_pdfs WHERE id = ?",
                (pdf_id,),
            )
            row = await cursor.fetchone()
            text = row["extracted_text"] if row else ""

        return ExtractionResult(
            pdf_id=pdf_id,
            pdf_path=pdf_path,
            extracted_text=text,
            deadline=extract_deadline(text),
            amount_eur=extract_amount(text),
            eligible_lines=extract_eligible_lines(text),
            source_url=pdf_url,
        )
    finally:
        if owns_client:
            await client.aclose()


def _row_to_cached(row: aiosqlite.Row) -> CachedDocument:
    try:
        descargado = datetime.fromisoformat(str(row["downloaded_at"]))
    except (TypeError, ValueError):
        descargado = None
    if descargado is not None and descargado.tzinfo is None:
        descargado = descargado.replace(tzinfo=UTC)
    return CachedDocument(
        pdf_id=int(row["id"]),
        file_path=Path(row["file_path"]),
        text=row["extracted_text"] or "",
        source_url=row["source_url"] or None,
        downloaded_at=descargado,
    )


async def get_convocatoria_documents(
    opportunity_id: int, db_path: Path
) -> list[CachedDocument]:
    """TODOS los documentos cacheados de una opportunity, del más nuevo al más viejo.

    En plural a propósito, y es el arreglo de un fallo que costó cuatro
    convocatorias en una sola pasada. Un reintento que baja un documento distinto
    INSERTA una fila nueva; quedarse solo con la última significa que un
    documento peor **tapa a uno bueno para siempre**: el bueno sigue en disco y
    en la tabla, pero ya no lo lee nadie, y la convocatoria se queda sin plazo
    teniendo cacheado el documento que lo dice.

    La respuesta no es adivinar cuál de los dos es el bueno, sino no tener que
    adivinarlo: quien resuelve el plazo los prueba todos y se queda con la mejor
    respuesta. Sale barato — el catálogo entero sobre medio millón de caracteres
    tarda seis décimas de segundo— y de paso convierte un reintento en algo que
    solo puede sumar, nunca restar.
    """
    async with connect(db_path) as conn:
        cursor = await conn.execute(
            "SELECT id, file_path, extracted_text, source_url, downloaded_at "
            "FROM convocatorias_pdfs "
            "WHERE opportunity_id = ? ORDER BY id DESC",
            (opportunity_id,),
        )
        rows = await cursor.fetchall()
    return [_row_to_cached(r) for r in rows]


async def get_convocatoria_document(
    opportunity_id: int, db_path: Path
) -> CachedDocument | None:
    """El documento cacheado más reciente. Ver `get_convocatoria_documents`."""
    documentos = await get_convocatoria_documents(opportunity_id, db_path)
    return documentos[0] if documentos else None


async def get_convocatoria_text(
    opportunity_id: int, db_path: Path
) -> tuple[Path, str] | None:
    """Recupera el texto + path del PDF asociado a una opportunity ya extraída."""
    document = await get_convocatoria_document(opportunity_id, db_path)
    if document is None:
        return None
    return document.file_path, document.text


__all__ = [
    "CachedDocument",
    "ExtractionResult",
    "extract_convocatoria_pdf",
    "extract_deadline",
    "extract_eligible_lines",
    "get_convocatoria_document",
    "get_convocatoria_text",
]
