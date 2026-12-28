"""Métricas agregadas del drafter.

Calcula estadísticos del ratio de similitud (mean, mediana, p25, p75) +
counts categóricos + breakdown por section_label y por organism. La métrica
primaria es el ratio continuo; los outcomes son derivados.

NO accede a draft_telemetry — solo a draft_runs y draft_section_proposals,
que contienen agregados no sensibles. Por eso se puede exponer públicamente
en /metrics aunque telemetría con textos completos esté off.
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any

from grant_radar.storage.db import connect


def _quantile_or_none(values: list[float], q: float) -> float | None:
    """Devuelve el percentil q (0..1) o None si la lista es muy corta."""
    if len(values) < 2:
        return values[0] if values else None
    # statistics.quantiles devuelve los cuartiles cuando n=4
    quartiles = statistics.quantiles(values, n=4)
    if q == 0.25:
        return round(quartiles[0], 3)
    if q == 0.50:
        return round(quartiles[1], 3)
    if q == 0.75:
        return round(quartiles[2], 3)
    return None


async def compute_drafter_metrics(db_path: Path) -> dict[str, Any]:
    """Construye el bloque `drafter` del JSON `/metrics`."""
    async with connect(db_path) as conn:
        # Total runs ok / error
        cursor = await conn.execute(
            "SELECT COUNT(*) AS c FROM draft_runs WHERE status='ok'"
        )
        total_drafts_generated = (await cursor.fetchone())["c"]

        cursor = await conn.execute(
            "SELECT COUNT(DISTINCT run_id) AS c FROM draft_section_proposals "
            "WHERE text_similarity_ratio IS NOT NULL"
        )
        total_drafts_finalized = (await cursor.fetchone())["c"]

        # Latencia y secciones medias
        cursor = await conn.execute(
            "SELECT AVG(latency_seconds) AS avg_lat, "
            "AVG(n_sections_proposed) AS avg_n "
            "FROM draft_runs WHERE status='ok'"
        )
        row = await cursor.fetchone()
        avg_latency_seconds = row["avg_lat"] if row else None
        avg_sections_proposed = row["avg_n"] if row else None

        # Todos los ratios (cabe en memoria con holgura para N<5000)
        cursor = await conn.execute(
            "SELECT text_similarity_ratio FROM draft_section_proposals "
            "WHERE text_similarity_ratio IS NOT NULL"
        )
        all_ratios = [r["text_similarity_ratio"] for r in await cursor.fetchall()]

        # Counts por outcome
        cursor = await conn.execute(
            "SELECT outcome, COUNT(*) AS c FROM draft_section_proposals "
            "WHERE outcome IS NOT NULL GROUP BY outcome"
        )
        outcome_counts = {r["outcome"]: r["c"] for r in await cursor.fetchall()}

        # Por section_label
        cursor = await conn.execute(
            """
            SELECT section_label, AVG(text_similarity_ratio) AS mean_ratio,
                   COUNT(*) AS n
            FROM draft_section_proposals
            WHERE text_similarity_ratio IS NOT NULL
            GROUP BY section_label
            ORDER BY section_label
            """
        )
        section_rows = await cursor.fetchall()

        # Para mediana por sección, traer ratios individuales
        cursor = await conn.execute(
            "SELECT section_label, text_similarity_ratio "
            "FROM draft_section_proposals "
            "WHERE text_similarity_ratio IS NOT NULL"
        )
        ratios_by_section: dict[str, list[float]] = {}
        for r in await cursor.fetchall():
            ratios_by_section.setdefault(r["section_label"], []).append(
                r["text_similarity_ratio"]
            )

        by_section_label: dict[str, dict[str, Any]] = {}
        for srow in section_rows:
            label = srow["section_label"]
            section_ratios = ratios_by_section.get(label, [])
            by_section_label[label] = {
                "mean_ratio": round(srow["mean_ratio"], 3),
                "n": srow["n"],
                "p25": _quantile_or_none(section_ratios, 0.25),
                "p50": _quantile_or_none(section_ratios, 0.50),
                "p75": _quantile_or_none(section_ratios, 0.75),
            }

        # Top organisms con n>=3
        cursor = await conn.execute(
            """
            SELECT o.organism,
                   AVG(p.text_similarity_ratio) AS mean_ratio,
                   COUNT(*) AS n
            FROM draft_section_proposals p
            JOIN draft_runs r ON r.id = p.run_id
            JOIN opportunities o ON o.id = r.opp_id
            WHERE p.text_similarity_ratio IS NOT NULL
              AND o.organism IS NOT NULL
              AND o.organism != ''
            GROUP BY o.organism
            HAVING COUNT(*) >= 3
            ORDER BY COUNT(*) DESC
            LIMIT 10
            """
        )
        by_organism_top = [
            {
                "organism": r["organism"],
                "mean_ratio": round(r["mean_ratio"], 3),
                "n": r["n"],
            }
            for r in await cursor.fetchall()
        ]

    return {
        "total_drafts_generated": total_drafts_generated,
        "total_drafts_finalized": total_drafts_finalized,
        "n_proposals_evaluated": len(all_ratios),
        "ratio_overall": {
            "mean": round(statistics.mean(all_ratios), 3) if all_ratios else None,
            "p25": _quantile_or_none(all_ratios, 0.25),
            "p50": _quantile_or_none(all_ratios, 0.50),
            "p75": _quantile_or_none(all_ratios, 0.75),
        },
        "outcome_counts": {
            "accepted": outcome_counts.get("accepted", 0),
            "modified": outcome_counts.get("modified", 0),
            "rejected": outcome_counts.get("rejected", 0),
            "rejected_clean": outcome_counts.get("rejected_clean", 0),
        },
        "avg_latency_seconds": round(avg_latency_seconds, 2) if avg_latency_seconds else None,
        "avg_sections_proposed": round(avg_sections_proposed, 2) if avg_sections_proposed else None,
        "by_section_label": by_section_label,
        "by_organism_top": by_organism_top,
    }
