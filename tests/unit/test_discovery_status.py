"""Tests del guardián de discovery compartido (botón del panel + job diario)."""

from __future__ import annotations

from grant_radar.discovery_status import DiscoveryTracker, discovery_tracker


class TestClaim:
    def test_first_claim_wins_and_second_is_refused(self) -> None:
        """Es lo que evita que dos clics seguidos dupliquen el gasto de cuota."""
        tracker = DiscoveryTracker()
        assert tracker.try_claim("manual") is True
        assert tracker.try_claim("manual") is False
        assert tracker.try_claim("scheduled") is False

    def test_claim_available_again_after_finishing(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_ok(discovered=3, new_in_db=1, notifiable=1)
        assert tracker.try_claim("scheduled") is True

    def test_claim_available_again_after_error(self) -> None:
        """Un fallo no puede dejar el botón inservible hasta reiniciar."""
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_error("boom")
        assert tracker.try_claim("manual") is True


class TestRelease:
    """Soltar el turno sin haber hecho una búsqueda (el reintento de la mañana)."""

    def test_el_panel_vuelve_a_la_ultima_busqueda(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_ok(discovered=60, new_in_db=3, notifiable=2)
        antes = tracker.snapshot()
        tracker.try_claim("scheduled")
        tracker.release()

        assert tracker.snapshot() == antes
        assert tracker.try_claim("manual") is True

    def test_conserva_tambien_un_error(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("scheduled")
        tracker.finish_error("boom")
        tracker.try_claim("scheduled")
        tracker.release()
        assert tracker.snapshot().error == "boom"

    def test_sin_turno_no_hace_nada(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_ok(discovered=1, new_in_db=0, notifiable=0)
        antes = tracker.snapshot()
        tracker.release()
        assert tracker.snapshot() == antes


class TestSnapshot:
    def test_idle_snapshot_has_no_finished_run(self) -> None:
        snap = DiscoveryTracker().snapshot()
        assert snap.running is False
        assert snap.has_finished_run is False
        assert snap.elapsed_seconds is None

    def test_running_snapshot_reports_elapsed(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        snap = tracker.snapshot()
        assert snap.running is True
        assert snap.trigger == "manual"
        assert snap.elapsed_seconds is not None
        assert snap.elapsed_seconds >= 0
        assert snap.has_finished_run is False

    def test_finished_snapshot_carries_counts(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("scheduled")
        tracker.finish_ok(discovered=12, new_in_db=2, notifiable=1)
        snap = tracker.snapshot()
        assert snap.running is False
        assert snap.has_finished_run is True
        assert (snap.discovered, snap.new_in_db, snap.notifiable) == (12, 2, 1)
        assert snap.error is None

    def test_error_snapshot_carries_message(self) -> None:
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_error("tavily 429")
        snap = tracker.snapshot()
        assert snap.error == "tavily 429"
        assert snap.running is False

    def test_new_claim_clears_previous_error(self) -> None:
        """Si no, un reintento arrancaría mostrando el fallo anterior."""
        tracker = DiscoveryTracker()
        tracker.try_claim("manual")
        tracker.finish_error("tavily 429")
        tracker.try_claim("manual")
        snap = tracker.snapshot()
        assert snap.error is None
        assert snap.running is True


class TestSingleton:
    def test_tracker_is_shared_across_callers(self) -> None:
        """El panel y el scheduler tienen que ver el mismo estado."""
        assert discovery_tracker() is discovery_tracker()

    def test_reset_clears_state(self) -> None:
        tracker = discovery_tracker()
        tracker.try_claim("manual")
        tracker.reset()
        assert tracker.snapshot().running is False
