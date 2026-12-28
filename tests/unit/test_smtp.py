"""Tests del notificador SMTP (mock smtplib)."""

from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.notifier.smtp import (
    SMTPConfig,
    SMTPNotifier,
    _normalize_credential,
    build_smtp_notifier_from_settings,
)


@pytest.fixture
def config() -> SMTPConfig:
    return SMTPConfig(
        host="smtp.gmail.com",
        port=587,
        user="test@example.org",
        password="secret",
        from_addr="test@example.org",
        to_addr="dest@example.com",
    )


@pytest.fixture
def notifier(config: SMTPConfig) -> SMTPNotifier:
    return SMTPNotifier(config)


@pytest.fixture
def sample_opp() -> Opportunity:
    return Opportunity(
        fingerprint="abc123",
        source="boe",
        url="https://boe.es/test",
        title="Convocatoria infancia y juventud — Andalucía 2026",
        organism="Ministerio de Derechos Sociales",
        raw_text="programas interés general",
        detected_at=datetime.now(UTC),
        matches_ong_profile=True,
        profile_match_reason="Temas: infancia, territorio: Andalucía",
    )


def _capture_message(notifier: SMTPNotifier, call_fn) -> EmailMessage:
    """Llama a call_fn y captura el EmailMessage pasado a send_message."""
    captured: list[EmailMessage] = []

    mock_smtp = MagicMock()
    mock_smtp.__enter__ = lambda s: mock_smtp
    mock_smtp.__exit__ = MagicMock(return_value=False)
    mock_smtp.send_message.side_effect = lambda m: captured.append(m)

    with patch("smtplib.SMTP", return_value=mock_smtp):
        result = call_fn()

    assert result.success, f"Expected success but got error: {result.error}"
    assert captured, "send_message no fue llamado"
    return captured[0]


class TestSendTest:
    def test_send_test_succeeds(self, notifier: SMTPNotifier) -> None:
        mock_smtp = MagicMock()
        mock_smtp.__enter__ = lambda s: mock_smtp
        mock_smtp.__exit__ = MagicMock(return_value=False)

        with patch("smtplib.SMTP", return_value=mock_smtp):
            result = notifier.send_test()

        assert result.success
        assert result.error is None

    def test_send_test_utf8_subject(self, notifier: SMTPNotifier) -> None:
        msg = _capture_message(notifier, notifier.send_test)
        # Header devuelve un objeto Header — str() lo decodifica
        subject = str(msg["Subject"])
        assert "GrantRadar" in subject

    def test_send_test_message_encodable(self, notifier: SMTPNotifier) -> None:
        """El mensaje completo debe poder convertirse a bytes sin UnicodeEncodeError."""
        msg = _capture_message(notifier, notifier.send_test)
        # Esto replica exactamente lo que smtplib hace internamente
        try:
            as_bytes = msg.as_bytes()
        except (UnicodeEncodeError, UnicodeDecodeError) as exc:
            pytest.fail(f"El mensaje no es encodable: {exc}")
        assert len(as_bytes) > 0

    def test_send_test_has_html_alternative(self, notifier: SMTPNotifier) -> None:
        msg = _capture_message(notifier, notifier.send_test)
        payloads = msg.get_payload()
        content_types = [p.get_content_type() for p in payloads]
        assert "text/html" in content_types


class TestSendNewOpportunities:
    def test_empty_list_returns_success(self, notifier: SMTPNotifier) -> None:
        result = notifier.send_new_opportunities([])
        assert result.success

    def test_sends_with_non_ascii_title(
        self, notifier: SMTPNotifier, sample_opp: Opportunity
    ) -> None:
        msg = _capture_message(notifier, lambda: notifier.send_new_opportunities([sample_opp]))
        try:
            msg.as_bytes()
        except (UnicodeEncodeError, UnicodeDecodeError) as exc:
            pytest.fail(f"Fallo encoding con título no-ASCII: {exc}")

    def test_sends_with_special_chars_in_organism(
        self, notifier: SMTPNotifier, sample_opp: Opportunity
    ) -> None:
        sample_opp.organism = "Ministerio de Educación, Cultura y Deporte"
        msg = _capture_message(notifier, lambda: notifier.send_new_opportunities([sample_opp]))
        try:
            msg.as_bytes()
        except (UnicodeEncodeError, UnicodeDecodeError) as exc:
            pytest.fail(f"Fallo encoding con organismo con tildes: {exc}")

    def test_html_alternative_present(
        self, notifier: SMTPNotifier, sample_opp: Opportunity
    ) -> None:
        msg = _capture_message(notifier, lambda: notifier.send_new_opportunities([sample_opp]))
        payloads = msg.get_payload()
        content_types = [p.get_content_type() for p in payloads]
        assert "text/html" in content_types


class TestEscapadoPorParte:
    """Cada parte del correo se escapa como pide SU formato, y solo esa.

    El fallo: el Environment de Jinja se creaba con
    `select_autoescape(["html", "xml"])`, que decide por extensión de fichero,
    pero las plantillas se renderizan con `from_string` — y ahí manda su
    `default_for_string`, que es True. La plantilla de texto se escapaba igual
    que la de HTML, así que la parte text/plain salía con «Fundación &#39;la
    Caixa&#39;» en TODOS los correos, no en uno.

    Los asertos van en las dos direcciones a propósito: si alguien vuelve a
    escapar el texto, falla el primer bloque; si alguien quita el escapado del
    HTML —que sería una inyección, porque estos títulos vienen del boletín—,
    falla el segundo. No pueden volver a divergir sin que se note.
    """

    # Comillas, tilde y ampersand, los tres a la vez: es el caso real.
    TITULO = "Fundación 'la Caixa' & Obra Social"
    TITULO_ESCAPADO = "Fundación &#39;la Caixa&#39; &amp; Obra Social"

    @staticmethod
    def _opp() -> Opportunity:
        return Opportunity(
            fingerprint="fp-escapado",
            source="bdns",
            url="https://www.infosubvenciones.es/c/1",
            title=TestEscapadoPorParte.TITULO,
            organism="Fundación 'la Caixa' & Obra Social",
            detected_at=datetime(2026, 8, 16, tzinfo=UTC),
        )

    @staticmethod
    def _partes(msg: EmailMessage) -> dict[str, str]:
        """Las dos alternativas del multipart, ya decodificadas de base64."""
        return {
            parte.get_content_type(): parte.get_payload(decode=True).decode("utf-8")
            for parte in msg.get_payload()
        }

    def test_la_parte_de_texto_va_literal(self, notifier: SMTPNotifier) -> None:
        msg = _capture_message(
            notifier, lambda: notifier.send_new_opportunities([self._opp()])
        )
        texto = self._partes(msg)["text/plain"]

        assert self.TITULO in texto
        assert "&#39;" not in texto
        assert "&amp;" not in texto

    def test_la_parte_html_va_escapada(self, notifier: SMTPNotifier) -> None:
        msg = _capture_message(
            notifier, lambda: notifier.send_new_opportunities([self._opp()])
        )
        html = self._partes(msg)["text/html"]

        assert self.TITULO_ESCAPADO in html
        # El literal sin escapar NO puede aparecer: es lo que abriría la
        # inyección si alguien «arreglara» también este lado.
        assert self.TITULO not in html

    def test_la_tilde_no_se_escapa_en_ninguna(self, notifier: SMTPNotifier) -> None:
        """`ó` no es sintaxis de HTML: va literal en las dos, y del transporte
        se encarga el charset utf-8 de cada `MIMEText`."""
        msg = _capture_message(
            notifier, lambda: notifier.send_new_opportunities([self._opp()])
        )
        partes = self._partes(msg)

        for tipo in ("text/plain", "text/html"):
            assert "Fundación" in partes[tipo]
            assert "&oacute;" not in partes[tipo]

    def test_los_dos_renders_no_pueden_divergir(self) -> None:
        """Lo mismo contra las plantillas, para que un fallo señale a
        `notifier.templates` y no al notificador."""
        from grant_radar.notifier.smtp import opportunity_to_dict
        from grant_radar.notifier.templates import (
            render_new_opportunities_html,
            render_new_opportunities_text,
        )

        dicts = [opportunity_to_dict(self._opp())]

        texto = render_new_opportunities_text(dicts)
        assert self.TITULO in texto
        assert "&#39;" not in texto and "&amp;" not in texto

        html = render_new_opportunities_html(dicts)
        assert self.TITULO_ESCAPADO in html
        assert self.TITULO not in html


class TestCredentialNormalization:
    """El App Password de Gmail copiado del UI suele traer NBSP (\\xa0)
    entre grupos. smtplib peta al codificarlos como ASCII para AUTH LOGIN.
    """

    def test_strips_regular_spaces(self) -> None:
        assert _normalize_credential("abcd efgh ijkl mnop") == "abcdefghijklmnop"

    def test_strips_nbsp(self) -> None:
        # \xa0 = non-breaking space, el caso real de Gmail
        assert _normalize_credential("abcd\xa0efgh\xa0ijkl\xa0mnop") == "abcdefghijklmnop"

    def test_strips_mixed_whitespace(self) -> None:
        assert _normalize_credential(" abcd\tefgh\nijkl\xa0mnop ") == "abcdefghijklmnop"

    def test_empty_passthrough(self) -> None:
        assert _normalize_credential("") == ""

    def test_password_after_normalization_is_ascii_safe(self) -> None:
        """Reproducción del bug: password con NBSP debe poder codificarse a ASCII."""
        raw = "abcd\xa0efgh\xa0ijkl\xa0mnop"
        # Antes del fix: raw.encode('ascii') petaba en posición 4
        normalized = _normalize_credential(raw)
        normalized.encode("ascii")  # no debe lanzar

    def test_build_from_settings_normalizes_password(self) -> None:
        """`build_smtp_notifier_from_settings` debe limpiar el password aunque
        venga con NBSP del .env."""

        class FakeSettings:
            smtp_host = "smtp.gmail.com"
            smtp_port = 587
            smtp_user = "test@example.org"
            smtp_password = "abcd\xa0efgh\xa0ijkl\xa0mnop"
            smtp_from = ""
            notify_to = "dest@example.com"

        notifier = build_smtp_notifier_from_settings(FakeSettings())
        assert notifier.config.password == "abcdefghijklmnop"
        # Y la auth no fallará en encode ascii
        notifier.config.password.encode("ascii")


class TestDashboardLink:
    """El aviso debe llevar a donde se gestiona la convocatoria (aceptar,
    descartar, pedir borrador), no solo a las bases oficiales."""

    def _opp(self, opp_id: int | None = 42) -> Opportunity:
        return Opportunity(
            id=opp_id,
            fingerprint="fp",
            source="bdns",
            url="https://www.infosubvenciones.es/x",
            title="Convocatoria de prueba",
            detected_at=datetime.now(UTC),
        )

    def test_link_points_to_the_opportunity_detail(self) -> None:
        from grant_radar.notifier.smtp import opportunity_to_dict

        data = opportunity_to_dict(
            self._opp(), dashboard_base_url="https://panel.example/"
        )
        assert data["dashboard_url"] == "https://panel.example/opportunities/42"

    def test_no_base_url_means_no_link(self) -> None:
        """El panel escucha solo en localhost: un enlace muerto es peor que
        ninguno."""
        from grant_radar.notifier.smtp import opportunity_to_dict

        assert opportunity_to_dict(self._opp())["dashboard_url"] is None
        assert (
            opportunity_to_dict(self._opp(), dashboard_base_url="")["dashboard_url"]
            is None
        )

    def test_unpersisted_opportunity_has_no_link(self) -> None:
        from grant_radar.notifier.smtp import opportunity_to_dict

        data = opportunity_to_dict(
            self._opp(opp_id=None), dashboard_base_url="https://panel.example"
        )
        assert data["dashboard_url"] is None

    def test_link_is_rendered_in_both_bodies(self) -> None:
        from grant_radar.notifier.smtp import opportunity_to_dict
        from grant_radar.notifier.templates import (
            render_new_opportunities_html,
            render_new_opportunities_text,
        )

        dicts = [
            opportunity_to_dict(self._opp(), dashboard_base_url="https://panel.example")
        ]
        assert "https://panel.example/opportunities/42" in render_new_opportunities_html(dicts)
        assert "https://panel.example/opportunities/42" in render_new_opportunities_text(dicts)


class TestPlazoEnElCorreo:
    """El correo lee `opportunities.deadline` y nada más.

    Antes había dos verdades para el mismo dato: el correo pintaba
    `verdict.deadline_iso` y el panel leía la columna, así que la misma
    convocatoria salía con fecha en el aviso y «sin plazo» en la web.
    """

    @staticmethod
    def _opp(**kwargs) -> Opportunity:
        base = {
            "fingerprint": "fp1",
            "source": "bdns",
            "url": "https://example.org/c/1",
            "title": "Ayudas a entidades sociales",
            "detected_at": datetime(2026, 8, 10, tzinfo=UTC),
            "id": 42,
        }
        base.update(kwargs)
        return Opportunity(**base)

    @staticmethod
    def _verdict(deadline_iso: str | None):
        from grant_radar.gate.schema import GateVerdict

        return GateVerdict(
            item_id="fp1",
            tipo_pagina="convocatoria_abierta",
            elegible_entidades_sin_animo_lucro=True,
            territorio_aplica=True,
            plazo_vigente=True,
            encaje_perfil=0.8,
            titulo_limpio="Ayudas",
            deadline_iso=deadline_iso,
            resumen_1_linea="Resumen",
        )

    def test_ignora_el_deadline_del_veredicto(self) -> None:
        """Regresión: `deadline_iso` ya no es una segunda fuente de pintado.

        Entra por `deadline.resolver`, que lo vuelca a `opportunities.deadline`
        si gana. Aquí llega una opportunity sin plazo, así que el correo dice
        «sin confirmar» — igual que el panel.
        """
        from grant_radar.notifier.smtp import opportunity_to_dict

        data = opportunity_to_dict(self._opp(), self._verdict("2026-09-30"))
        assert data["deadline"] is None
        assert data["deadline_origin"] == "desconocido"
        assert "sin confirmar" in data["urgency_label"]

    def test_marca_lo_deducido(self) -> None:
        from datetime import date

        from grant_radar.notifier.smtp import opportunity_to_dict

        data = opportunity_to_dict(
            self._opp(
                deadline=date(2026, 9, 30),
                deadline_origin="derivado",
                deadline_confidence=0.6,
                deadline_evidence="quince días hábiles desde la publicación",
            ),
            today=date(2026, 8, 11),
        )
        assert data["deadline_is_deduced"]
        assert "Estimada" in data["deadline_label"]
        assert data["days_left"] == 50

    def test_no_marca_lo_registral(self) -> None:
        from datetime import date

        from grant_radar.notifier.smtp import opportunity_to_dict

        data = opportunity_to_dict(
            self._opp(
                deadline=date(2026, 9, 30),
                deadline_origin="registro",
                deadline_confidence=1.0,
            ),
            today=date(2026, 8, 11),
        )
        assert not data["deadline_is_deduced"]
        assert data["deadline_label"] == "Fecha del registro BDNS"

    def test_los_tres_bloques_se_renderizan(self) -> None:
        from datetime import date

        from grant_radar.notifier.smtp import opportunity_to_dict
        from grant_radar.notifier.templates import (
            render_new_opportunities_html,
            render_new_opportunities_text,
        )

        hoy = date(2026, 8, 11)
        dicts = [
            opportunity_to_dict(
                self._opp(
                    fingerprint=f, title=t, deadline=d, deadline_origin=o,
                    deadline_confidence=1.0, deadline_evidence=e,
                ),
                today=hoy,
            )
            for f, t, d, o, e in [
                ("a", "viva", date(2026, 9, 30), "registro", None),
                ("b", "sin fecha", None, "desconocido", None),
                ("c", "vencida", date(2026, 7, 1), "derivado", "hasta el 1 de julio"),
            ]
        ]
        html = render_new_opportunities_html(dicts, today=hoy)
        text = render_new_opportunities_text(dicts, today=hoy)

        for cuerpo in (html, text):
            assert "viva" in cuerpo and "sin fecha" in cuerpo and "vencida" in cuerpo
        assert "Plazo sin confirmar" in html
        assert "aparentemente vencido" in html.lower()
        # La cita literal solo acompaña a lo deducido.
        assert "hasta el 1 de julio" in html

    def test_el_asunto_avisa_de_lo_urgente(self, notifier: SMTPNotifier) -> None:
        from datetime import date

        hoy = date(2026, 8, 11)
        opps = [
            self._opp(fingerprint="a", title="lejana", deadline=date(2026, 12, 1)),
            self._opp(fingerprint="b", title="manana", deadline=date(2026, 8, 12)),
        ]
        msg = _capture_message(
            notifier,
            lambda: notifier.send_new_opportunities(opps, today=hoy),
        )
        subject = str(msg["Subject"])
        assert "=?utf-8?" in subject or "⏰" in subject
