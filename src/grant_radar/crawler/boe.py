"""Crawler del sumario diario del BOE.

Usa la API de Datos Abiertos del BOE: https://boe.es/datosabiertos/api/boe/sumario/YYYYMMDD
con `Accept: application/xml`. La estructura es:

    <response>
      <data>
        <sumario>
          <diario numero="...">
            <seccion codigo="1" nombre="I. Disposiciones generales">
              <departamento codigo="..." nombre="...">
                <epigrafe nombre="...">
                  <item>
                    <identificador>BOE-A-...</identificador>
                    <titulo>...</titulo>
                    <url_html>...</url_html>
                    <url_pdf>...</url_pdf>

Las secciones del BOE usan `codigo` (1-5) como atributo. La sección 3 ("III. Otras
disposiciones") es donde aparecen casi todas las convocatorias y bases reguladoras
de subvenciones; la sección 5 ("V. Anuncios") tiene anuncios y avisos. Filtramos
por defecto a esas dos.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint

log = structlog.get_logger(__name__)

BOE_API_BASE = "https://boe.es/datosabiertos/api/boe/sumario"


def boe_url_for_date(target: date) -> str:
    return f"{BOE_API_BASE}/{target.strftime('%Y%m%d')}"


def _get_text(node: ET.Element | None) -> str:
    if node is None:
        return ""
    return (node.text or "").strip()


def _matches_keywords(text: str, keywords: list[str]) -> bool:
    text_lower = text.lower()
    return any(kw.lower() in text_lower for kw in keywords)


def parse_sumario(
    xml_bytes: bytes,
    *,
    keywords: list[str],
    sections: list[str] | None = None,
) -> list[Opportunity]:
    """Parsea el XML del sumario y devuelve opportunities filtradas por keyword + sección.

    Acepta tanto el formato envuelto en `<response><data><sumario>` (API datos abiertos)
    como un `<sumario>` raíz directo (compatibilidad con tests).
    """
    root = ET.fromstring(xml_bytes)

    # Normalizar a la raíz <sumario>: si viene de la API, está envuelto.
    sumario_root: ET.Element = root
    if root.tag == "response":
        data = root.find("data")
        if data is not None:
            sum_node = data.find("sumario")
            if sum_node is not None:
                sumario_root = sum_node

    opportunities: list[Opportunity] = []
    detected_at = datetime.now(UTC)
    section_set = {s.strip().upper() for s in sections} if sections else None

    for seccion in sumario_root.iter("seccion"):
        # En el XML real de la API el atributo es `codigo`; en el formato simple es `num`.
        sec_code = (seccion.get("codigo") or seccion.get("num") or "").strip().upper()
        if section_set is not None and sec_code and sec_code not in section_set:
            continue

        for departamento in seccion.iter("departamento"):
            organism = (departamento.get("nombre") or "").strip() or None

            for item in departamento.iter("item"):
                # ID puede venir como atributo `id` (formato simple) o subelemento <identificador>.
                item_id = (item.get("id") or _get_text(item.find("identificador"))).strip()
                titulo = _get_text(item.find("titulo"))
                if not titulo:
                    continue
                if not _matches_keywords(titulo, keywords):
                    continue

                url_html = _get_text(item.find("url_html"))
                url_pdf = _get_text(item.find("url_pdf"))
                url = url_html or url_pdf or (
                    f"https://www.boe.es/diario_boe/txt.php?id={item_id}" if item_id else ""
                )
                if not url:
                    continue

                opp = Opportunity(
                    fingerprint=fingerprint(url, titulo),
                    source="boe",
                    url=url,
                    title=titulo,
                    organism=organism,
                    raw_text=titulo,
                    detected_at=detected_at,
                )
                opportunities.append(opp)

    return opportunities


class BOECrawler:
    """Crawler del sumario diario del BOE vía API de Datos Abiertos."""

    name = "boe"

    def __init__(
        self,
        *,
        keywords: list[str],
        sections: list[str] | None = None,
        target_date: date | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.keywords = keywords
        self.sections = sections
        self.target_date = target_date or datetime.now(UTC).date()
        self._client = client

    async def discover(self) -> list[Opportunity]:
        url = boe_url_for_date(self.target_date)
        log.info("boe.discover.start", url=url, target_date=self.target_date.isoformat())

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=30.0,
            follow_redirects=True,
            headers={"Accept": "application/xml"},
        )
        try:
            response = await client.get(url)
            # 404 en domingos/festivos: el BOE no publica esos días.
            # Devolvemos lista vacía silenciosamente — no es un error operativo.
            if response.status_code == 404:
                log.info(
                    "boe.discover.no_publication",
                    target_date=self.target_date.isoformat(),
                )
                return []
            response.raise_for_status()
            xml_bytes = response.content
        finally:
            if owns_client:
                await client.aclose()

        opportunities = parse_sumario(xml_bytes, keywords=self.keywords, sections=self.sections)
        log.info(
            "boe.discover.done",
            target_date=self.target_date.isoformat(),
            count=len(opportunities),
        )
        return opportunities


def build_boe_crawler(
    sources_yaml: dict[str, Any], target_date: date | None = None
) -> BOECrawler | None:
    """Factory desde config/sources.yaml. Devuelve None si está deshabilitado."""
    cfg = sources_yaml.get("boe") or {}
    if not cfg.get("enabled", True):
        return None
    return BOECrawler(
        keywords=cfg.get("keywords", []),
        sections=cfg.get("sections"),
        target_date=target_date,
    )
