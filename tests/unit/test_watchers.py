"""Tests de los watchers de financiadores privados (hash/diff sin red)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from grant_radar.crawler.watchers import (
    WatcherCrawler,
    WatcherEntry,
    content_hash,
    load_watcher_entries,
    normalize_for_hash,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import WatcherStateRepo

PAGINA = b"""<html><body>
<h1>Convocatoria de ayudas sociales 2026</h1>
<p>La fundacion convoca ayudas dirigidas a entidades sin animo de lucro para
proyectos de intervencion social, con un presupuesto total de 500.000 euros.</p>
<p>El plazo de presentacion de solicitudes permanece abierto durante las
proximas semanas segun las bases publicadas en esta misma pagina.</p>
</body></html>"""

PAGINA_CAMBIADA = PAGINA.replace(b"ayudas sociales 2026", b"ayudas sociales 2027")

NOW = datetime(2026, 8, 10, tzinfo=UTC)


@pytest.fixture
async def state(tmp_path: Path) -> WatcherStateRepo:
    db = tmp_path / "test.db"
    await init_db(db)
    return WatcherStateRepo(db)


class _FakeClient:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.calls = 0

    async def get(self, url: str) -> httpx.Response:
        self.calls += 1
        return httpx.Response(
            self.status, content=self.body, request=httpx.Request("GET", url)
        )

    async def aclose(self) -> None:  # pragma: no cover - interfaz
        return None


def _entry() -> WatcherEntry:
    return WatcherEntry(
        key="fundacion-x",
        nombre="Fundación X",
        url="https://fundacionx.example/convocatorias",
    )


class TestNormalization:
    def test_dates_do_not_change_the_hash(self) -> None:
        """Sin esto, un "última actualización" en el pie daría falsa alarma diaria."""
        a = content_hash("Convocatoria abierta. Actualizado el 10/08/2026 a las 09:15")
        b = content_hash("Convocatoria abierta. Actualizado el 11/08/2026 a las 10:42")
        assert a == b

    def test_real_content_changes_the_hash(self) -> None:
        assert content_hash("Convocatoria 2026") != content_hash("Convocatoria 2027")

    def test_whitespace_is_irrelevant(self) -> None:
        assert normalize_for_hash("hola   mundo\n\n") == normalize_for_hash("Hola mundo")


class TestWatcherDiff:
    async def test_first_check_only_takes_the_baseline(
        self, state: WatcherStateRepo
    ) -> None:
        """El día del despliegue no puede salir una avalancha de 10 avisos."""
        client = _FakeClient(PAGINA)
        crawler = WatcherCrawler([_entry()], state, client=client)
        assert await crawler.discover() == []
        assert await state.get_hash("fundacion-x") is not None

    async def test_unchanged_page_emits_nothing(self, state: WatcherStateRepo) -> None:
        client = _FakeClient(PAGINA)
        crawler = WatcherCrawler([_entry()], state, client=client)
        await crawler.discover()
        assert await crawler.discover() == []

    async def test_changed_page_emits_one_opportunity(
        self, state: WatcherStateRepo
    ) -> None:
        crawler = WatcherCrawler([_entry()], state, client=_FakeClient(PAGINA))
        await crawler.discover()

        crawler = WatcherCrawler(
            [_entry()], state, client=_FakeClient(PAGINA_CAMBIADA)
        )
        results = await crawler.discover()

        assert len(results) == 1
        assert results[0].source == "watcher:fundacion-x"
        assert results[0].organism == "Fundación X"
        assert "2027" in results[0].raw_text

    async def test_http_error_is_recorded_not_confused_with_no_change(
        self, state: WatcherStateRepo
    ) -> None:
        class _Broken(_FakeClient):
            async def get(self, url: str) -> httpx.Response:
                raise httpx.ConnectError("sin DNS")

        crawler = WatcherCrawler([_entry()], state, client=_Broken(b""))
        assert await crawler.discover() == []
        assert crawler.failures == ["fundacion-x"]

        rows = await state.list_all()
        assert rows[0]["error"] and "DNS" in rows[0]["error"]

    async def test_cookie_wall_is_a_failure_not_a_change(
        self, state: WatcherStateRepo
    ) -> None:
        """Una página que solo trae el muro de cookies no es contenido útil."""
        crawler = WatcherCrawler(
            [_entry()], state, client=_FakeClient(b"<html><body><p>ok</p></body></html>")
        )
        assert await crawler.discover() == []
        assert crawler.failures == ["fundacion-x"]
        assert await state.get_hash("fundacion-x") is None

    async def test_disabled_entries_are_not_checked(
        self, state: WatcherStateRepo
    ) -> None:
        entry = _entry()
        entry.enabled = False
        client = _FakeClient(PAGINA)
        crawler = WatcherCrawler([entry], state, client=client)
        assert await crawler.discover() == []
        assert client.calls == 0


class TestConfigLoading:
    def test_loads_shipped_watchers_yaml(self) -> None:
        from grant_radar.config.settings import load_watchers

        entries = load_watcher_entries(load_watchers())
        keys = {e.key for e in entries}
        # Los financiadores privados recurrentes de la taxonomía §5.
        assert {"caixa-social", "fundacion-iberdrola-social", "fundacion-once"} <= keys
        assert all(e.url.startswith("https://") for e in entries)

    def test_incomplete_entry_is_skipped(self) -> None:
        entries = load_watcher_entries({"watchers": [{"nombre": "sin url"}]})
        assert entries == []


class TestRediscovery:
    """La URL del YAML es una semilla: las convocatorias cambian de dirección
    entre ediciones y 2 de las 10 URLs iniciales ya estaban muertas el primer
    día. El diff determinista necesita una capa por encima que lo verifique."""

    def test_repeated_failures_trigger_rediscovery(self) -> None:
        from grant_radar.crawler.watchers import needs_rediscovery

        state = {"consecutive_failures": 2, "last_changed_at": None}
        assert needs_rediscovery(state, now=NOW) is not None

    def test_a_single_failure_does_not(self) -> None:
        from grant_radar.crawler.watchers import needs_rediscovery

        assert needs_rediscovery({"consecutive_failures": 1}, now=NOW) is None

    def test_frozen_page_triggers_rediscovery(self) -> None:
        """200 pero congelada media año: la actividad se mudó a otra URL."""
        from grant_radar.crawler.watchers import needs_rediscovery

        viejo = (NOW - timedelta(days=300)).isoformat()
        state = {"consecutive_failures": 0, "last_changed_at": viejo}
        assert needs_rediscovery(state, now=NOW) is not None

    def test_recently_changed_page_is_healthy(self) -> None:
        from grant_radar.crawler.watchers import needs_rediscovery

        reciente = (NOW - timedelta(days=10)).isoformat()
        assert needs_rediscovery({"last_changed_at": reciente}, now=NOW) is None

    def test_cooldown_prevents_daily_searches(self) -> None:
        from grant_radar.crawler.watchers import needs_rediscovery

        state = {
            "consecutive_failures": 5,
            "last_rediscovery_at": (NOW - timedelta(days=2)).isoformat(),
        }
        assert needs_rediscovery(state, now=NOW) is None

    def test_query_is_scoped_to_the_funder_domain(self) -> None:
        from grant_radar.crawler.watchers import rediscovery_query

        q = rediscovery_query(_entry(), year=2026)
        assert q.startswith("site:fundacionx.example")
        assert "2026" in q

    async def test_broken_watcher_is_relocated_and_candidates_reach_the_gate(
        self, state: WatcherStateRepo
    ) -> None:
        class _Broken(_FakeClient):
            async def get(self, url: str) -> httpx.Response:
                raise httpx.ConnectError("404")

        async def fake_search(query: str) -> list[dict]:
            return [
                {
                    "url": "https://fundacionx.example/convocatorias-2027",
                    "title": "Convocatoria de ayudas sociales 2027",
                    "content": "Nueva edición de la convocatoria.",
                },
                # De otro dominio: no puede secuestrar el watcher.
                {"url": "https://otrositio.es/x", "title": "Otra cosa", "content": ""},
            ]

        entry = _entry()
        for _ in range(2):  # dos fallos seguidos
            crawler = WatcherCrawler([entry], state, client=_Broken(b""), search=fake_search)
            results = await crawler.discover()

        assert crawler.rediscovered == ["fundacion-x"]
        assert [o.url for o in results] == [
            "https://fundacionx.example/convocatorias-2027"
        ]
        # La URL efectiva queda fijada y manda sobre la del YAML.
        row = await state.get("fundacion-x")
        assert row["resolved_url"] == "https://fundacionx.example/convocatorias-2027"

    async def test_healthy_watcher_never_spends_a_search(
        self, state: WatcherStateRepo
    ) -> None:
        llamadas = []

        async def fake_search(query: str) -> list[dict]:
            llamadas.append(query)
            return []

        crawler = WatcherCrawler(
            [_entry()], state, client=_FakeClient(PAGINA), search=fake_search
        )
        await crawler.discover()
        await crawler.discover()
        assert llamadas == []

    async def test_resolved_url_is_used_over_the_yaml_seed(
        self, state: WatcherStateRepo
    ) -> None:
        await state.record(
            "fundacion-x", url="https://fundacionx.example/convocatorias",
            content_hash=None, changed=False,
        )
        await state.set_resolved_url("fundacion-x", "https://fundacionx.example/nueva")

        client = _FakeClient(PAGINA)
        pedidas: list[str] = []

        class _Spy(_FakeClient):
            async def get(self, url: str) -> httpx.Response:
                pedidas.append(url)
                return await _FakeClient.get(self, url)

        crawler = WatcherCrawler([_entry()], state, client=_Spy(PAGINA))
        await crawler.discover()
        assert pedidas == ["https://fundacionx.example/nueva"]
        assert client.calls == 0
