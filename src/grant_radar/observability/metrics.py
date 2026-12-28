"""Contadores in-memory para métricas operativas (no Prometheus aún)."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass
class MetricsSnapshot:
    opportunities_discovered: int
    opportunities_filtered: int
    opportunities_stored: int
    notifications_sent: int
    crawler_errors: int
    last_run_at: datetime | None
    started_at: datetime


class Metrics:
    """Singleton thread-safe con contadores básicos."""

    _instance: Metrics | None = None
    _lock = threading.Lock()

    def __new__(cls) -> Metrics:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._init()
            return cls._instance

    def _init(self) -> None:
        self._counters: dict[str, int] = {
            "opportunities_discovered": 0,
            "opportunities_filtered": 0,
            "opportunities_stored": 0,
            "notifications_sent": 0,
            "crawler_errors": 0,
        }
        self._last_run_at: datetime | None = None
        self._started_at: datetime = datetime.now(UTC)
        self._mutex = threading.Lock()

    def incr(self, key: str, by: int = 1) -> None:
        with self._mutex:
            self._counters[key] = self._counters.get(key, 0) + by

    def mark_run(self) -> None:
        with self._mutex:
            self._last_run_at = datetime.now(UTC)

    def snapshot(self) -> MetricsSnapshot:
        with self._mutex:
            return MetricsSnapshot(
                opportunities_discovered=self._counters["opportunities_discovered"],
                opportunities_filtered=self._counters["opportunities_filtered"],
                opportunities_stored=self._counters["opportunities_stored"],
                notifications_sent=self._counters["notifications_sent"],
                crawler_errors=self._counters["crawler_errors"],
                last_run_at=self._last_run_at,
                started_at=self._started_at,
            )

    def reset(self) -> None:
        with self._mutex:
            for k in self._counters:
                self._counters[k] = 0
            self._last_run_at = None


def metrics() -> Metrics:
    return Metrics()
