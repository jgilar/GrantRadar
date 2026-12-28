"""Tests del notificador ntfy (mock HTTP via respx)."""

from datetime import UTC, datetime

import httpx
import pytest
import respx

from grant_radar.crawler.base import Opportunity
from grant_radar.notifier.ntfy import NtfyConfig, NtfyNotifier


def _opp(title: str = "Convocatoria X") -> Opportunity:
    return Opportunity(
        fingerprint="x", source="boe", url="https://example.com",
        title=title, organism="Org",
        detected_at=datetime.now(UTC),
    )


@pytest.fixture
def notifier() -> NtfyNotifier:
    return NtfyNotifier(NtfyConfig(base_url="https://ntfy.sh", topic="test-topic-x"))


class TestNtfyNotifier:
    @respx.mock
    async def test_send_basic(self, notifier: NtfyNotifier) -> None:
        route = respx.post("https://ntfy.sh/test-topic-x").mock(
            return_value=httpx.Response(200, json={"id": "abc"})
        )
        result = await notifier.send("hola mundo", title="Test")
        assert result.success is True
        assert route.called
        # Verifica que el header Title se envíe
        request = route.calls[0].request
        assert request.headers["Title"] == "Test"
        assert request.content == b"hola mundo"

    @respx.mock
    async def test_send_with_tags_and_click(self, notifier: NtfyNotifier) -> None:
        route = respx.post("https://ntfy.sh/test-topic-x").mock(
            return_value=httpx.Response(200)
        )
        await notifier.send(
            "body", title="t",
            tags=["bell", "alert"],
            click_url="https://example.com/path",
        )
        req = route.calls[0].request
        assert req.headers["Tags"] == "bell,alert"
        assert req.headers["Click"] == "https://example.com/path"

    @respx.mock
    async def test_send_handles_http_error(self, notifier: NtfyNotifier) -> None:
        respx.post("https://ntfy.sh/test-topic-x").mock(
            return_value=httpx.Response(500)
        )
        result = await notifier.send("body", title="t")
        assert result.success is False
        assert result.error is not None

    @respx.mock
    async def test_notify_new_opportunities(self, notifier: NtfyNotifier) -> None:
        respx.post("https://ntfy.sh/test-topic-x").mock(
            return_value=httpx.Response(200)
        )
        opp = _opp("Convocatoria IRPF")
        opp.id = 42
        result = await notifier.notify_new_opportunities(
            [opp], dashboard_base_url="https://dash.example.com"
        )
        assert result.success is True

    async def test_notify_empty_list_short_circuits(self, notifier: NtfyNotifier) -> None:
        result = await notifier.notify_new_opportunities([])
        assert result.success is True


class TestBuildFromSettings:
    def test_returns_none_when_no_topic(self) -> None:
        from grant_radar.notifier.ntfy import build_ntfy_notifier_from_settings

        class FakeSettings:
            ntfy_topic = ""
            ntfy_url = "https://ntfy.sh"

        assert build_ntfy_notifier_from_settings(FakeSettings()) is None

    def test_returns_notifier_when_topic_set(self) -> None:
        from grant_radar.notifier.ntfy import build_ntfy_notifier_from_settings

        class FakeSettings:
            ntfy_topic = "my-topic"
            ntfy_url = "https://ntfy.sh"

        n = build_ntfy_notifier_from_settings(FakeSettings())
        assert n is not None
