"""Tests del wrapper convo_differ."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.diff_engine.change_summary import ConvocatoriaDiff
from grant_radar.drafter.convo_differ import diff_convocatorias_for_opp
from grant_radar.storage.db import connect, init_db


def _make_opp(**kwargs) -> Opportunity:
    base = {
        "fingerprint": "fp",
        "source": "boe",
        "url": "https://x",
        "title": "Conv test",
        "raw_text": "",
        "detected_at": datetime.now(UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "test.db"
    await init_db(p)
    return p


async def _insert_convocatoria_pdf(
    db_path: Path,
    opp_id: int,
    text: str,
    file_path: str = "/dev/null",
) -> None:
    async with connect(db_path) as conn:
        await conn.execute(
            """
            INSERT INTO convocatorias_pdfs
            (opportunity_id, file_hash, file_path, source_url,
             extracted_text, n_pages, n_chars, downloaded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                opp_id,
                f"hash-{opp_id}-{len(text)}",
                file_path,
                "https://x",
                text,
                1,
                len(text),
            ),
        )
        await conn.commit()


async def test_returns_empty_when_no_previous(db_path: Path) -> None:
    opp = _make_opp(id=1)  # sin previous_year_match_id
    diff = await diff_convocatorias_for_opp(opp, db_path)
    assert isinstance(diff, ConvocatoriaDiff)
    assert diff.has_changes is False


async def test_returns_empty_when_pdfs_missing(db_path: Path) -> None:
    opp = _make_opp(id=1, previous_year_match_id=2)
    # Ni opp ni previa tienen convocatoria_pdfs persistida
    diff = await diff_convocatorias_for_opp(opp, db_path)
    assert diff.has_changes is False


async def test_detects_changes_when_pdfs_present(db_path: Path) -> None:
    """Con dos convocatorias con texto distinto, el diff debe detectar bloques
    añadidos y/o eliminados."""
    from grant_radar.storage.repos import OpportunityRepo
    repo = OpportunityRepo(db_path)
    prev_id, _ = await repo.upsert(_make_opp(fingerprint="prev"))
    new_id, _ = await repo.upsert(_make_opp(fingerprint="new"))

    await _insert_convocatoria_pdf(
        db_path,
        opp_id=prev_id,
        text=(
            "Importe total: 100.000 euros. "
            "Plazo: 30 de septiembre de 2025. "
            "Requisito: declaración de utilidad pública."
        ),
    )
    await _insert_convocatoria_pdf(
        db_path,
        opp_id=new_id,
        text=(
            "Importe total: 150.000 euros. "
            "Plazo: 15 de octubre de 2026. "
            "Requisito: declaración de utilidad pública. "
            "Nuevo requisito: certificado de transparencia."
        ),
    )

    new_opp = _make_opp(id=new_id, previous_year_match_id=prev_id)
    diff = await diff_convocatorias_for_opp(new_opp, db_path)
    assert diff.has_changes is True
