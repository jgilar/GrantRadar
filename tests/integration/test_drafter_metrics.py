"""Tests integración del bloque drafter en /metrics + vista admin."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from grant_radar.api.app import build_app
from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.drafter.metrics import compute_drafter_metrics
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import (
    DraftRunRepo,
    DraftSectionProposalRepo,
    OpportunityRepo,
)


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "test.db"
    starter_dir = tmp_path / "starters"
    starter_dir.mkdir()
    await init_db(db)
    return Settings(
        smtp_user="",
        notify_to="",
        api_token="",
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=starter_dir,
        log_file=tmp_path / "test.log",
    )


async def _seed_runs_with_outcomes(settings: Settings) -> None:
    """Crea 3 opps + draft_runs con varias proposals con outcomes diversos."""
    opps_repo = OpportunityRepo(settings.db_path)
    runs_repo = DraftRunRepo(settings.db_path)
    proposals_repo = DraftSectionProposalRepo(settings.db_path)

    organisms = ["Ministerio Derechos Sociales", "Junta Andalucía", "Ministerio Derechos Sociales"]
    for i, org in enumerate(organisms):
        opp_id, _ = await opps_repo.upsert(
            Opportunity(
                fingerprint=f"fp-{i}",
                source="boe",
                url=f"https://x/{i}",
                title=f"Convocatoria {i}",
                organism=org,
                raw_text="",
                detected_at=datetime.now(UTC),
                matches_ong_profile=True,
            )
        )
        run_id = await runs_repo.create(
            opp_id=opp_id,
            base_doc_id=None,
            base_doc_confidence="medium",
            model="qwen-test",
            prompt_version="v1",
        )
        # Cuatro proposals con ratios diversos
        ratios_for_this_run = [
            ("presupuesto", 0.95),  # accepted
            ("objetivos", 0.50),    # modified
            ("metodologia", 0.30),  # rejected
            ("equipo", 0.0),        # rejected_clean
        ]
        for label, ratio in ratios_for_this_run:
            prop_id = await proposals_repo.create(
                run_id=run_id,
                section_label=label,
                action="replace",
                reason="test",
                original_chars=100,
                proposed_chars=100,
            )
            outcome = (
                "accepted" if ratio >= 0.85
                else "modified" if ratio >= 0.40
                else "rejected" if ratio > 0
                else "rejected_clean"
            )
            await proposals_repo.update_outcome_with_ratio(
                prop_id, outcome=outcome, ratio=ratio
            )
        await runs_repo.finish(
            run_id, status="ok", n_sections_total=8,
            n_sections_proposed=4, n_sections_kept=4,
            latency_seconds=120.0,
        )


async def test_compute_metrics_with_seeded_data(settings: Settings) -> None:
    await _seed_runs_with_outcomes(settings)
    metrics = await compute_drafter_metrics(settings.db_path)

    assert metrics["total_drafts_generated"] == 3
    assert metrics["total_drafts_finalized"] == 3
    assert metrics["n_proposals_evaluated"] == 12  # 3 runs x 4 proposals

    # Outcome counts
    counts = metrics["outcome_counts"]
    assert counts["accepted"] == 3   # 1 por run
    assert counts["modified"] == 3
    assert counts["rejected"] == 3
    assert counts["rejected_clean"] == 3

    # Ratio overall — median debería estar entre los outcomes "modified" y "rejected"
    assert metrics["ratio_overall"]["mean"] is not None
    assert 0.0 < metrics["ratio_overall"]["mean"] < 1.0
    # Mediana de [0.0, 0.0, 0.0, 0.30, 0.30, 0.30, 0.50, 0.50, 0.50, 0.95, 0.95, 0.95]
    assert metrics["ratio_overall"]["p50"] == pytest.approx(0.40, abs=0.05)

    # By section: presupuesto debería tener mean alto, equipo bajo
    by_label = metrics["by_section_label"]
    assert "presupuesto" in by_label
    assert by_label["presupuesto"]["mean_ratio"] == pytest.approx(0.95, abs=0.01)
    assert by_label["equipo"]["mean_ratio"] == 0.0
    assert by_label["presupuesto"]["n"] == 3

    # By organism — ambos organismos tienen >=3 proposals (4 cada run)
    organisms = {o["organism"] for o in metrics["by_organism_top"]}
    assert "Ministerio Derechos Sociales" in organisms
    # Junta tiene solo 4 proposals (1 run x 4) → cumple n>=3
    assert "Junta Andalucía" in organisms


async def test_compute_metrics_empty_db(settings: Settings) -> None:
    """Sin runs ni proposals, devuelve estructura válida con ceros."""
    metrics = await compute_drafter_metrics(settings.db_path)
    assert metrics["total_drafts_generated"] == 0
    assert metrics["total_drafts_finalized"] == 0
    assert metrics["n_proposals_evaluated"] == 0
    assert metrics["ratio_overall"]["mean"] is None
    assert metrics["by_section_label"] == {}
    assert metrics["by_organism_top"] == []


def test_metrics_endpoint_includes_drafter(settings: Settings) -> None:
    app = build_app(settings, enable_scheduler=False)
    client = TestClient(app)
    response = client.get("/metrics")
    assert response.status_code == 200
    body = response.json()
    assert "drafter" in body
    assert "ratio_overall" in body["drafter"]
    assert "by_section_label" in body["drafter"]


def test_admin_drafter_stats_renders(settings: Settings) -> None:
    """La vista /admin/drafter-stats responde 200 con HTML válido."""
    import asyncio

    asyncio.run(_seed_runs_with_outcomes(settings))
    app = build_app(settings, enable_scheduler=False)
    client = TestClient(app)
    response = client.get("/admin/drafter-stats")
    assert response.status_code == 200
    html = response.text
    assert "Drafter — calidad y telemetría" in html
    assert "presupuesto" in html
    assert "Convocatoria 0" in html


def test_admin_drafter_stats_empty(settings: Settings) -> None:
    """Sin runs, la vista renderiza sin error mostrando mensajes vacíos."""
    app = build_app(settings, enable_scheduler=False)
    client = TestClient(app)
    response = client.get("/admin/drafter-stats")
    assert response.status_code == 200
    assert "No hay borradores" in response.text
