"""Notificador push vía ntfy.sh (o instancia self-hosted).

Diseño minimalista: HTTP POST con body de texto plano + headers para título,
prioridad y tags. ntfy permite topics públicos sin auth (ojo con privacidad —
preferir self-hosted o topic largo aleatorio) o auth Basic / Bearer si se
configura un servidor propio.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from grant_radar.crawler.base import Opportunity

log = structlog.get_logger(__name__)


@dataclass
class NtfyConfig:
    base_url: str           # "https://ntfy.sh" o instancia self-hosted
    topic: str              # nombre del topic (URL final = base_url/topic)
    auth_token: str = ""    # Bearer token opcional
    # URL pública del panel: hace que el push sea accionable (abre la ficha).
    # Vacío = notificación sin destino al que pinchar.
    dashboard_base_url: str = ""


@dataclass
class SendResult:
    success: bool
    error: str | None = None


class NtfyNotifier:
    def __init__(self, config: NtfyConfig) -> None:
        self.config = config
        self._url = f"{config.base_url.rstrip('/')}/{config.topic}"

    def _headers(
        self,
        *,
        title: str,
        priority: str = "default",
        tags: list[str] | None = None,
        click_url: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "Title": title,
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = ",".join(tags)
        if click_url:
            headers["Click"] = click_url
        if self.config.auth_token:
            headers["Authorization"] = f"Bearer {self.config.auth_token}"
        return headers

    async def send(
        self,
        body: str,
        *,
        title: str,
        priority: str = "default",
        tags: list[str] | None = None,
        click_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> SendResult:
        owns = client is None
        client = client or httpx.AsyncClient(timeout=15.0)
        try:
            response = await client.post(
                self._url,
                content=body.encode("utf-8"),
                headers=self._headers(
                    title=title, priority=priority, tags=tags, click_url=click_url
                ),
            )
            response.raise_for_status()
            log.info("ntfy.send.ok", topic=self.config.topic, status=response.status_code)
            return SendResult(success=True)
        except httpx.HTTPError as exc:
            log.warning("ntfy.send.error", topic=self.config.topic, error=str(exc))
            return SendResult(success=False, error=str(exc))
        finally:
            if owns:
                await client.aclose()

    async def notify_new_opportunities(
        self,
        opportunities: list[Opportunity],
        *,
        dashboard_base_url: str | None = None,
    ) -> SendResult:
        if not opportunities:
            return SendResult(success=True)
        n = len(opportunities)
        first = opportunities[0]
        # Antes este parámetro no lo pasaba nadie y el push nunca enlazaba al
        # panel; ahora cae al valor configurado si el llamante no lo fija.
        dashboard_base_url = dashboard_base_url or self.config.dashboard_base_url
        title = f"{n} nueva(s) convocatoria(s)" if n > 1 else "Nueva convocatoria"
        lines = []
        for opp in opportunities[:5]:
            lines.append(f"• {opp.title[:140]}")
            if opp.organism:
                lines.append(f"  ({opp.organism[:80]})")
        if n > 5:
            lines.append(f"...y {n - 5} más")
        click_url = (
            f"{dashboard_base_url.rstrip('/')}/opportunities/{first.id}"
            if dashboard_base_url and first.id is not None
            else None
        )
        return await self.send(
            "\n".join(lines),
            title=title,
            priority="default",
            tags=["bell", "subvenciones"],
            click_url=click_url,
        )


def build_ntfy_notifier_from_settings(settings: Any) -> NtfyNotifier | None:
    """Devuelve None si ntfy_topic está vacío (deshabilitado)."""
    topic = getattr(settings, "ntfy_topic", "")
    if not topic:
        return None
    return NtfyNotifier(
        NtfyConfig(
            base_url=getattr(settings, "ntfy_url", "https://ntfy.sh"),
            topic=topic,
            dashboard_base_url=getattr(settings, "dashboard_base_url", "").strip(),
        )
    )
