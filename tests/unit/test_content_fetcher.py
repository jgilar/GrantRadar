"""Tests del content_fetcher."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grant_radar.enrichment.content_fetcher import (
    _detect_kind,
    _extract_html,
    fetch_excerpt,
    is_weak_title,
)


class TestIsWeakTitle:
    @pytest.mark.parametrize(
        "title,expected",
        [
            ("disposicion", True),
            ("DOCM", True),
            ("descargarArchivo.do", True),
            ("I.- DISPOSICIONES GENERALES", True),
            ("DOCM. Diario Oficial Castilla - La Mancha", True),
            ("Convocatoria de subvenciones para programas de discapacidad 2026", False),
            ("", True),
            ("Texto larguito y descriptivo de la convocatoria de algo importante", False),
        ],
    )
    def test_classify(self, title: str, expected: bool) -> None:
        assert is_weak_title(title) == expected


class TestDetectKind:
    @pytest.mark.parametrize(
        "ct,url,expected",
        [
            ("application/pdf", "https://x.com/a", "pdf"),
            ("text/html", "https://x.com/a", "html"),
            ("text/html; charset=utf-8", "https://x.com/a", "html"),
            ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
             "https://x.com/a.docx", "docx"),
            ("", "https://x.com/foo.pdf", "pdf"),
            ("", "https://x.com/foo.docx", "docx"),
            ("", "https://x.com/foo.html", "html"),
            ("", "https://x.com/path", "html"),
        ],
    )
    def test_detect(self, ct: str, url: str, expected: str) -> None:
        assert _detect_kind(ct, url) == expected


class TestExtractHtml:
    def test_extracts_h1_and_paragraphs(self) -> None:
        html = b"""
        <html><body>
            <h1>Convocatoria de Subvenciones 2026</h1>
            <p>Las entidades del tercer sector pueden solicitar.</p>
            <p>El plazo finaliza el 31 de diciembre.</p>
            <script>ignored()</script>
        </body></html>
        """
        text = _extract_html(html)
        assert "Convocatoria de Subvenciones 2026" in text
        assert "tercer sector" in text
        assert "plazo finaliza" in text
        assert "ignored()" not in text

    def test_empty_returns_empty(self) -> None:
        assert _extract_html(b"<html></html>") == ""


@pytest.mark.asyncio
class TestFetchExcerpt:
    async def test_html_success(self) -> None:
        html_body = b"<html><body><h1>Convocatoria 2026 importante</h1><p>Detalles aqui</p></body></html>"
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                200,
                content=html_body,
                headers={"content-type": "text/html"},
                request=httpx.Request("GET", "https://x.com/a"),
            )
            text = await fetch_excerpt("https://x.com/a")
        assert "Convocatoria 2026 importante" in text

    async def test_404_returns_empty(self) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                404,
                request=httpx.Request("GET", "https://x.com/a"),
            )
            text = await fetch_excerpt("https://x.com/a")
        assert text == ""

    async def test_network_error_returns_empty(self) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = httpx.ConnectError("connection refused")
            text = await fetch_excerpt("https://x.com/a")
        assert text == ""
