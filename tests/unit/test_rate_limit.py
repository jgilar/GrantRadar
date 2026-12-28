"""Tests del freno de fuerza bruta de /login.

El reloj se inyecta (`now=`) en vez de dormir: los tests deben poder comprobar
la expiración de la ventana sin tardar 15 minutos.
"""

from __future__ import annotations

from grant_radar.api.rate_limit import LoginRateLimiter


def _limiter(**kw) -> LoginRateLimiter:
    base = dict(per_ip_max=3, global_max=10, window_seconds=600)
    base.update(kw)
    return LoginRateLimiter(**base)


class TestPerIpBucket:
    def test_allows_until_limit_then_blocks(self) -> None:
        rl = _limiter()
        for i in range(3):
            assert rl.check("1.2.3.4", now=i).allowed
            rl.record_failure("1.2.3.4", now=i)
        assert not rl.check("1.2.3.4", now=3).allowed

    def test_other_ip_unaffected(self) -> None:
        """Quien falla se bloquea a sí mismo, no a los demás."""
        rl = _limiter()
        for i in range(3):
            rl.record_failure("1.2.3.4", now=i)
        assert not rl.check("1.2.3.4", now=3).allowed
        assert rl.check("5.6.7.8", now=3).allowed

    def test_window_expires(self) -> None:
        rl = _limiter()
        for i in range(3):
            rl.record_failure("1.2.3.4", now=i)
        assert not rl.check("1.2.3.4", now=100).allowed
        # Pasada la ventana, los fallos viejos ya no cuentan.
        assert rl.check("1.2.3.4", now=700).allowed

    def test_success_clears_the_ip(self) -> None:
        rl = _limiter()
        for i in range(2):
            rl.record_failure("1.2.3.4", now=i)
        rl.reset("1.2.3.4")
        for i in range(3):
            assert rl.check("1.2.3.4", now=10 + i).allowed
            rl.record_failure("1.2.3.4", now=10 + i)

    def test_retry_after_is_positive_and_bounded(self) -> None:
        rl = _limiter()
        for i in range(3):
            rl.record_failure("1.2.3.4", now=i)
        decision = rl.check("1.2.3.4", now=10)
        assert not decision.allowed
        assert 0 < decision.retry_after <= 600


class TestGlobalBucket:
    def test_rotating_ips_still_hits_the_global_cap(self) -> None:
        """El cubo por IP se evade falsificando X-Forwarded-For; el global no."""
        rl = _limiter(per_ip_max=3, global_max=5)
        for i in range(5):
            key = f"10.0.0.{i}"
            assert rl.check(key, now=i).allowed
            rl.record_failure(key, now=i)
        assert not rl.check("10.0.0.99", now=6).allowed

    def test_success_does_not_clear_the_global_bucket(self) -> None:
        """Si un acierto vaciara el cubo global, una credencial propia
        reabriría la puerta a un ataque en curso."""
        rl = _limiter(per_ip_max=3, global_max=5)
        for i in range(5):
            rl.record_failure(f"10.0.0.{i}", now=i)
        rl.reset("10.0.0.0")
        assert not rl.check("10.0.0.0", now=6).allowed


class TestMemoryBounds:
    def test_tracked_ips_are_capped(self) -> None:
        """Rotar la cabecera no debe hacer crecer la memoria sin límite."""
        rl = _limiter(per_ip_max=3, global_max=10_000, max_tracked_ips=50)
        for i in range(500):
            rl.record_failure(f"10.1.{i // 256}.{i % 256}", now=i)
        assert len(rl._by_ip) <= 50
