"""Tracker de convocatorias recurrentes.

Carga la lista de convocatorias conocidas (tracker.yaml), evalúa opportunities
recién detectadas contra esa lista, y mantiene `tracker_state` (cuándo se vio
por última vez cada convocatoria conocida).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import structlog
import yaml

from grant_radar.crawler.base import Opportunity
from grant_radar.storage.db import connect
from grant_radar.tracker.heuristics import (
    TrackerEntry,
    TrackerMatch,
    match_opportunity,
)

log = structlog.get_logger(__name__)


def load_tracker_entries(yaml_path: Path) -> list[TrackerEntry]:
    """Carga tracker.yaml y devuelve la lista de TrackerEntry."""
    if not yaml_path.exists():
        return []
    with yaml_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    raw_entries = data.get("trackers", []) or []
    return [
        TrackerEntry(
            tracker_key=e["tracker_key"],
            name=e["name"],
            organism=e.get("organism", ""),
            organism_keywords=e.get("organism_keywords", []) or [],
            title_keywords_any_of=e.get("title_keywords_any_of", []) or [],
            title_keywords_all_of=e.get("title_keywords_all_of", []) or [],
            apertura_meses_historico=e.get("apertura_meses_historico", []) or [],
            url_template=e.get("url_template"),
            notes=e.get("notes", ""),
            enabled=bool(e.get("enabled", True)),
        )
        for e in raw_entries
    ]


@dataclass
class TrackerStateRow:
    tracker_key: str
    last_seen_opportunity_id: int | None
    last_seen_at: datetime | None
    last_known_year: int | None
    notes: str


class TrackerStateRepo:
    """Persiste el estado del tracker en SQLite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def get(self, tracker_key: str) -> TrackerStateRow | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM tracker_state WHERE tracker_key = ?",
                (tracker_key,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return TrackerStateRow(
            tracker_key=row["tracker_key"],
            last_seen_opportunity_id=row["last_seen_opportunity_id"],
            last_seen_at=datetime.fromisoformat(row["last_seen_at"])
            if row["last_seen_at"]
            else None,
            last_known_year=row["last_known_year"],
            notes=row["notes"] or "",
        )

    async def upsert(
        self,
        tracker_key: str,
        *,
        opportunity_id: int,
        year: int | None,
        notes: str = "",
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO tracker_state (
                    tracker_key, last_seen_opportunity_id,
                    last_seen_at, last_known_year, notes
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tracker_key) DO UPDATE SET
                    last_seen_opportunity_id = excluded.last_seen_opportunity_id,
                    last_seen_at = excluded.last_seen_at,
                    last_known_year = excluded.last_known_year,
                    notes = excluded.notes
                """,
                (tracker_key, opportunity_id, now_iso, year, notes),
            )
            await conn.commit()

    async def list_all(self) -> list[TrackerStateRow]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute("SELECT * FROM tracker_state ORDER BY tracker_key")
            rows = await cursor.fetchall()
        return [
            TrackerStateRow(
                tracker_key=r["tracker_key"],
                last_seen_opportunity_id=r["last_seen_opportunity_id"],
                last_seen_at=datetime.fromisoformat(r["last_seen_at"])
                if r["last_seen_at"]
                else None,
                last_known_year=r["last_known_year"],
                notes=r["notes"] or "",
            )
            for r in rows
        ]


def _match_strength(m: TrackerMatch) -> tuple[float, int]:
    """Tupla para comparación: (score, total_keywords_matched)."""
    total_kw = len(m.matched_organism_keywords) + len(m.matched_title_keywords)
    return (m.score, total_kw)


def best_match(opp: Opportunity, entries: list[TrackerEntry]) -> TrackerMatch | None:
    """Devuelve el match con score máximo. Empate se rompe por nº de keywords matched."""
    best: TrackerMatch | None = None
    for entry in entries:
        m = match_opportunity(opp, entry)
        if m is None:
            continue
        if best is None or _match_strength(m) > _match_strength(best):
            best = m
    return best
