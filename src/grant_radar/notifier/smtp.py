"""Notificador por email vía SMTP (Gmail app password u otro servidor)."""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

import structlog

from grant_radar.api.auth import sign_access
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import (
    DEDUCED_ORIGINS,
    ORIGIN_LABELS,
    days_left,
    urgency_of,
)
from grant_radar.gate.schema import GateVerdict
from grant_radar.notifier.ordering import (
    SUBJECT_RETRY_SUFFIX,
    group_open,
    group_opportunities,
    subject_for,
    subject_for_open_only,
    urgency_label,
)
from grant_radar.notifier.templates import (
    SUBJECT_TEST,
    render_new_opportunities_html,
    render_new_opportunities_text,
    render_test_html,
    render_test_text,
)

log = structlog.get_logger(__name__)


@dataclass
class SMTPConfig:
    host: str
    port: int
    user: str
    password: str
    from_addr: str
    to_addr: str
    # Vacío = las notificaciones no llevan enlace al panel.
    dashboard_base_url: str = ""
    # Contraseña del panel: firma el pase de acceso de los enlaces del correo.
    api_token: str = ""


@dataclass
class SendResult:
    success: bool
    error: str | None = None


_KIND_LABELS = {
    "recurrent": "RECURRENTE",
    "reactivated": "CONVOCATORIA ANTIGUA REACTIVADA",
}


def _classification_label(opp: Opportunity) -> str:
    """Etiqueta de texto plano, p.ej. "[RECURRENTE — IRPF nacional]"."""
    label = _KIND_LABELS.get(opp.classification_kind)
    if not label:
        return ""
    if opp.tracker_name:
        label = f"{label} — {opp.tracker_name}"
    return f"[{label}]"


# Vigencia del pase que viaja en el correo. Las convocatorias se resuelven en
# semanas, así que un aviso viejo debe seguir abriendo.
ACCESS_PASS_DAYS = 45


def _dashboard_url(
    opp: Opportunity,
    base_url: str | None,
    *,
    api_token: str = "",
    now: datetime | None = None,
) -> str | None:
    """Enlace a la ficha del panel, donde se acepta, descarta o se pide un
    borrador.

    Sin `base_url` configurado no se emite: el panel escucha solo en localhost
    y un enlace muerto es peor que ninguno.

    Si hay contraseña configurada, el enlace incorpora un **pase firmado con
    caducidad**, de modo que quien recibe el aviso entra de un toque sin teclear
    nada. Sin `api_token` el enlace sigue siendo válido: lleva al formulario.
    """
    if not base_url or opp.id is None:
        return None
    url = f"{base_url.rstrip('/')}/opportunities/{opp.id}"
    if not api_token:
        return url

    reference = now or datetime.now(UTC)
    expires_at = int((reference + timedelta(days=ACCESS_PASS_DAYS)).timestamp())
    return f"{url}?acceso={sign_access(api_token, expires_at=expires_at)}"


def _is_deduced(opp: Opportunity) -> bool:
    """¿Hay que enseñar el plazo con reservas?

    Lee `DEDUCED_ORIGINS` en vez de repetir la lista, que es para lo que existe
    esa constante. La copia que había aquí se quedó sin `registro_texto` al
    añadirse ese origen, y el efecto se veía en el correo: la tarjeta pintaba la
    etiqueta «verifica en las bases» y se callaba la cita que dice QUÉ hay que
    verificar. Justo donde más falta hace — un plazo suelo de `registro_texto`
    es el que necesita enseñar desde qué alta se contó.
    """
    return opp.deadline is not None and opp.deadline_origin in DEDUCED_ORIGINS


def _opportunity_to_dict(
    opp: Opportunity,
    verdict: GateVerdict | None = None,
    *,
    dashboard_base_url: str | None = None,
    api_token: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Aplana una opportunity para las plantillas. Si trae veredicto del gate,
    manda su título limpio y su resumen sobre lo que dedujo el crawler — que es
    justo lo que el gate está ahí para corregir.

    El plazo ya NO se toma del veredicto. `verdict.deadline_iso` era una segunda
    fuente de verdad: el correo lo pintaba y el panel no lo veía, así que el
    mismo dato tenía dos valores según dónde se mirara. Ahora entra por
    `deadline.resolver` como una fuente más (la de menor rango) y acaba en
    `opportunities.deadline`, que es lo que se lee aquí y en el panel.
    """
    reference = today or datetime.now(UTC).date()
    deadline = opp.deadline.isoformat() if opp.deadline else None
    # Un plazo contado desde un ancla estimada es un SUELO, no un cierre. La
    # marca viaja al dict porque de aquí para adelante nadie vuelve a mirar la
    # opportunity: `ordering` y las plantillas solo ven estos diccionarios.
    es_suelo = bool(opp.deadline is not None and opp.deadline_base_estimada)

    # `source` de Tavily lleva la query pegada ("tavily:Fundación Iberdrola…"):
    # en el correo solo interesa de qué canal vino.
    source_label = opp.source.split(":", 1)[0]

    meta: list[str] = [f"Fuente: {source_label}"]
    if opp.organism:
        meta.append(f"Organismo: {opp.organism}")
    if not deadline:
        meta.append("Plazo: sin confirmar")
    elif es_suelo:
        # «Plazo: 2026-08-11» a secas es la misma afirmación falsa que arregla
        # la etiqueta de urgencia, escrita en otro renglón del mismo correo.
        meta.append(f"Plazo: a partir del {deadline}, sin confirmar")
    else:
        meta.append(f"Plazo: {deadline}")
    if opp.amount_eur:
        meta.append(f"Importe: {opp.amount_eur}€")
    if verdict:
        meta.append(f"Encaje: {verdict.encaje_perfil:.0%}")

    return {
        "title": (verdict.titulo_limpio if verdict and verdict.titulo_limpio else opp.title),
        "source": source_label,
        "organism": opp.organism,
        "deadline": deadline,
        "deadline_origin": opp.deadline_origin,
        "deadline_label": ORIGIN_LABELS[opp.deadline_origin],
        "deadline_evidence": opp.deadline_evidence,
        "deadline_source_url": opp.deadline_source_url,
        # Lo deducido se marca en la tarjeta: no es lo mismo un plazo que consta
        # en el registro oficial que uno que hemos inferido leyendo un PDF.
        "deadline_is_deduced": _is_deduced(opp),
        # Y de lo deducido, si además la fecha es un SUELO. Son dos marcas
        # distintas: `deducido` habla de cómo de fiable es la fecha, y esto de
        # qué significa —una fecha deducida de un ancla firme cierra ese día
        # aunque nos hayamos podido equivocar; un suelo no cierra ese día ni
        # aunque esté perfectamente calculado.
        "deadline_es_suelo": es_suelo,
        "days_left": days_left(opp.deadline, today=reference),
        "urgency": urgency_of(opp.deadline, today=reference),
        "urgency_label": urgency_label(
            opp.deadline, today=reference, es_suelo=es_suelo
        ),
        "amount_eur": opp.amount_eur,
        "meta_line": " · ".join(meta),
        "url": opp.url,
        "profile_match_reason": opp.profile_match_reason,
        "classification_kind": opp.classification_kind,
        "tracker_name": opp.tracker_name,
        "classification_label": _classification_label(opp),
        "resumen": verdict.resumen_1_linea if verdict else None,
        "encaje": f"{verdict.encaje_perfil:.0%}" if verdict else None,
        # Numérico aparte del formateado: `ordering` desempata por encaje y no
        # puede hacerlo sobre la cadena "85%".
        "encaje_valor": verdict.encaje_perfil if verdict else 0.0,
        "sin_evaluar": bool(verdict and verdict.origen == "determinista"),
        "dashboard_url": _dashboard_url(opp, dashboard_base_url, api_token=api_token),
    }


# Alias público: lo usa la CLI (`reevaluate`) para renderizar sin enviar.
opportunity_to_dict = _opportunity_to_dict


def _build_message(
    from_addr: str,
    to_addr: str,
    subject: str,
    text: str,
    html: str,
) -> MIMEMultipart:
    """Construye un mensaje MIME multipart/alternative con encoding UTF-8 explícito.

    MIMEText con charset='utf-8' base64-encodea el body → wire format 100% ASCII.
    Header(..., 'utf-8') aplica RFC 2047 al subject → también ASCII en el wire.
    Esto evita que smtplib intente encodear como ASCII directamente.
    """
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    return msg


class SMTPNotifier:
    """Envía emails. Síncrono (smtplib) — corre fuera del event loop si lo llamas con asyncio.to_thread."""

    def __init__(self, config: SMTPConfig) -> None:
        self.config = config

    def _send(self, msg: MIMEMultipart) -> SendResult:
        try:
            context = ssl.create_default_context()
            with smtplib.SMTP(self.config.host, self.config.port, timeout=30) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                if self.config.user and self.config.password:
                    server.login(self.config.user, self.config.password)
                server.send_message(msg)
            return SendResult(success=True)
        except Exception as exc:
            log.error("smtp.send.error", error=str(exc), to=self.config.to_addr)
            return SendResult(success=False, error=str(exc))

    def send_new_opportunities(
        self,
        opportunities: list[Opportunity],
        *,
        verdicts: dict[str, GateVerdict] | None = None,
        hints: list[Opportunity] | None = None,
        open_items: list[dict[str, Any]] | None = None,
        gate_warning: str | None = None,
        retry_note: str | None = None,
        today: date | None = None,
    ) -> SendResult:
        """`verdicts` va claveado por fingerprint. `hints` son las noticias que
        acompañan al aviso sin ser convocatorias.

        `open_items` llega ya aplanado desde `notifier.open_set` —no como
        `Opportunity`— porque esa sección se lee de la base con su propio
        veredicto, no del lote de la pasada.

        `retry_note` solo lo lleva el segundo correo de la mañana. Dice por qué
        llega, y marca el asunto para que no se confunda con el de la noche.

        Un correo con abiertas y sin novedades SÍ se manda: es el caso que
        arregla todo esto. Antes, sin convocatorias nuevas no salía nada, y por
        eso una abierta podía pasarse semanas sin que nadie la mencionara.
        """
        if not opportunities and not hints and not open_items:
            return SendResult(success=True)

        reference = today or datetime.now(UTC).date()
        verdicts = verdicts or {}
        base = self.config.dashboard_base_url
        token = self.config.api_token
        opp_dicts = [
            _opportunity_to_dict(
                o,
                verdicts.get(o.fingerprint),
                dashboard_base_url=base,
                api_token=token,
                today=reference,
            )
            for o in opportunities
        ]
        hint_dicts = [
            _opportunity_to_dict(
                o,
                verdicts.get(o.fingerprint),
                dashboard_base_url=base,
                api_token=token,
                today=reference,
            )
            for o in (hints or [])
        ]
        # El asunto se calcula sobre los grupos, no sobre el recuento: lo que
        # hay que saber sin abrir el correo es si algo cierra ya. Sin novedades
        # lo calcula la sección de abiertas, que es lo único que lleva dentro —
        # decir «0 nuevas» sería exacto y a la vez inútil.
        if opp_dicts:
            subject = subject_for(group_opportunities(opp_dicts, today=reference))
        else:
            subject = subject_for_open_only(
                group_open(open_items or [], today=reference)
            )
        if retry_note:
            subject += SUBJECT_RETRY_SUFFIX
        html = render_new_opportunities_html(
            opp_dicts,
            hints=hint_dicts,
            open_items=open_items,
            gate_warning=gate_warning,
            retry_note=retry_note,
            today=reference,
        )
        text = render_new_opportunities_text(
            opp_dicts,
            hints=hint_dicts,
            open_items=open_items,
            gate_warning=gate_warning,
            retry_note=retry_note,
            today=reference,
        )

        msg = _build_message(
            from_addr=self.config.from_addr or self.config.user,
            to_addr=self.config.to_addr,
            subject=subject,
            text=text,
            html=html,
        )
        log.info(
            "smtp.send.new_opportunities",
            count=len(opportunities),
            abiertas=len(open_items or []),
            to=self.config.to_addr,
        )
        return self._send(msg)

    def send_test(self) -> SendResult:
        msg = _build_message(
            from_addr=self.config.from_addr or self.config.user,
            to_addr=self.config.to_addr,
            subject=SUBJECT_TEST,
            text=render_test_text(),
            html=render_test_html(),
        )
        log.info("smtp.send.test", to=self.config.to_addr)
        return self._send(msg)


def _normalize_credential(value: str) -> str:
    """Limpia credenciales SMTP de whitespace problemático.

    Caso típico: el App Password de Gmail copiado del UI trae non-breaking
    spaces (\\xa0) entre los grupos `xxxx xxxx xxxx xxxx`. smtplib los manda
    al servidor sin codificar y peta con UnicodeEncodeError ascii.
    Normalizamos eliminando TODO whitespace (incluido NBSP).
    """
    if not value:
        return value
    # Elimina cualquier whitespace Unicode (espacios, tabs, NBSP, etc.)
    return "".join(c for c in value if not c.isspace())


def build_smtp_notifier_from_settings(settings: Any) -> SMTPNotifier:
    return SMTPNotifier(
        SMTPConfig(
            host=settings.smtp_host,
            port=settings.smtp_port,
            user=settings.smtp_user.strip() if settings.smtp_user else "",
            password=_normalize_credential(settings.smtp_password),
            from_addr=(settings.smtp_from or settings.smtp_user or "").strip(),
            to_addr=settings.notify_to.strip() if settings.notify_to else "",
            dashboard_base_url=getattr(settings, "dashboard_base_url", "").strip(),
            api_token=getattr(settings, "api_token", "").strip(),
        )
    )
