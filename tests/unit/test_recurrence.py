"""Tests del clasificador de recurrencia."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.recurrence.classifier import classify
from grant_radar.recurrence.matcher import (
    find_similar_in_history,
    title_similarity,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo
from grant_radar.tracker.heuristics import TrackerEntry


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


def _opp(
    title: str,
    *,
    fingerprint: str = "x",
    organism: str | None = "MINISTERIO DERECHOS SOCIALES",
    raw_text: str = "",
) -> Opportunity:
    return Opportunity(
        fingerprint=fingerprint,
        source="boe",
        url="https://example.com",
        title=title,
        organism=organism,
        raw_text=raw_text,
        detected_at=datetime.now(UTC),
    )


class TestTitleSimilarity:
    def test_identical(self) -> None:
        assert title_similarity("Convocatoria IRPF 2024", "Convocatoria IRPF 2024") == 1.0

    def test_year_difference(self) -> None:
        sim = title_similarity(
            "Convocatoria de subvenciones IRPF 2024",
            "Convocatoria de subvenciones IRPF 2025",
        )
        assert sim > 0.85

    def test_different_topic(self) -> None:
        sim = title_similarity(
            "Convocatoria IRPF infancia",
            "Subvenciones para deporte profesional",
        )
        assert sim < 0.5

    def test_accent_insensitive(self) -> None:
        sim = title_similarity("Convocatoría", "convocatoria")
        assert sim == 1.0


class TestFindSimilarInHistory:
    async def test_finds_match_same_organism(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        old = _opp("Convocatoria IRPF 2024 programas interés general", fingerprint="old")
        await repo.upsert(old)
        new = _opp("Convocatoria IRPF 2025 programas interés general", fingerprint="new")
        # No persistido todavía: id es None.
        match = await find_similar_in_history(new, db_path)
        assert match is not None
        assert match.similarity > 0.85
        assert match.candidate_year == 2024

    async def test_no_match_below_threshold(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_opp("Convocatoria IRPF 2024", fingerprint="a"))
        new = _opp("Subvenciones deporte profesional", fingerprint="b")
        assert await find_similar_in_history(new, db_path) is None

    async def test_excludes_self(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp = _opp("Convocatoria IRPF 2025", fingerprint="self")
        opp_id, _ = await repo.upsert(opp)
        opp.id = opp_id
        # Solo está la propia opp en DB → debería devolver None excluyéndola.
        assert await find_similar_in_history(opp, db_path) is None


class TestIntraRunPoisoning:
    """El bug que marcó 100 de 227 opportunities del sembrado como recurrentes.

    Las opportunities se persisten ANTES de clasificarse, así que sin acotar el
    histórico una opp se compara con las de su propio run.
    """

    async def test_same_run_opportunities_do_not_match_each_other(
        self, db_path: Path
    ) -> None:
        repo = OpportunityRepo(db_path)
        run_started_at = datetime.now(UTC)

        # Dos opps del MISMO run, ya persistidas (detected_at >= inicio del run).
        for i, fp in enumerate(("a", "b")):
            opp = _opp(
                "Convocatoria de subvenciones para programas de interés general",
                fingerprint=fp,
            )
            opp.detected_at = run_started_at + timedelta(seconds=i)
            await repo.upsert(opp)

        nueva = _opp(
            "Convocatoria de subvenciones para programas de interés general",
            fingerprint="c",
        )
        nueva.detected_at = run_started_at + timedelta(seconds=2)

        assert await find_similar_in_history(nueva, db_path) is not None, (
            "sin el corte sí se matchean: es justo lo que ocurría"
        )
        assert (
            await find_similar_in_history(
                nueva, db_path, detected_before=run_started_at
            )
            is None
        )

    async def test_previous_runs_still_match(self, db_path: Path) -> None:
        """El corte no puede cargarse la detección legítima de recurrencia."""
        repo = OpportunityRepo(db_path)
        vieja = _opp("Convocatoria IRPF 2025 programas interés general", fingerprint="old")
        vieja.detected_at = datetime.now(UTC) - timedelta(days=365)
        await repo.upsert(vieja)

        run_started_at = datetime.now(UTC)
        nueva = _opp("Convocatoria IRPF 2026 programas interés general", fingerprint="new")
        match = await find_similar_in_history(
            nueva, db_path, detected_before=run_started_at
        )
        assert match is not None
        assert match.similarity > 0.85


class TestGenericTitleGuard:
    """Dos títulos "disposicion" dan similitud 1.0 sin tener nada que ver."""

    async def test_weak_titles_never_match(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_opp("disposicion", fingerprint="a"))
        nueva = _opp("disposicion", fingerprint="b")
        assert await find_similar_in_history(nueva, db_path) is None

    async def test_missing_organism_never_matches(self, db_path: Path) -> None:
        """Sin organismo la consulta degeneraba en "compárate con las últimas 50"."""
        repo = OpportunityRepo(db_path)
        await repo.upsert(
            _opp("Convocatoria de ayudas a la inclusión social 2025", fingerprint="a")
        )
        nueva = _opp(
            "Convocatoria de ayudas a la inclusión social 2026",
            fingerprint="b",
            organism=None,
        )
        assert await find_similar_in_history(nueva, db_path) is None


class TestClassify:
    @pytest.fixture
    def irpf_entry(self) -> TrackerEntry:
        return TrackerEntry(
            tracker_key="irpf",
            name="IRPF",
            organism="MINISTERIO DERECHOS SOCIALES",
            organism_keywords=["derechos sociales"],
            title_keywords_any_of=["interés general", "irpf"],
            title_keywords_all_of=[],
            apertura_meses_historico=[],
            url_template=None,
            notes="",
            enabled=True,
        )

    async def test_classifies_recurrent_via_tracker(
        self, db_path: Path, irpf_entry: TrackerEntry
    ) -> None:
        opp = _opp("Convocatoria IRPF programas interés general 2026")
        cls = await classify(
            opp,
            tracker_entries=[irpf_entry],
            db_path=db_path,
        )
        assert cls.kind == "recurrent"
        assert cls.tracker_match is not None
        assert cls.confidence >= 0.5

    async def test_classifies_reactivated_via_watcher(
        self, db_path: Path, irpf_entry: TrackerEntry
    ) -> None:
        irpf_entry.enabled = False
        opp = _opp("Convocatoria IRPF programas interés general 2026")
        cls = await classify(opp, tracker_entries=[irpf_entry], db_path=db_path)
        assert cls.kind == "reactivated"
        assert cls.tracker_match is not None
        assert "reactivada" in cls.reason

    async def test_enabled_tracker_wins_over_watcher(
        self, db_path: Path, irpf_entry: TrackerEntry
    ) -> None:
        watcher = TrackerEntry(
            tracker_key="irpf-viejo",
            name="IRPF línea vieja",
            organism="MINISTERIO DERECHOS SOCIALES",
            organism_keywords=["derechos sociales"],
            title_keywords_any_of=["interés general", "irpf"],
            title_keywords_all_of=[],
            apertura_meses_historico=[],
            url_template=None,
            notes="",
            enabled=False,
        )
        opp = _opp("Convocatoria IRPF programas interés general 2026")
        cls = await classify(opp, tracker_entries=[watcher, irpf_entry], db_path=db_path)
        assert cls.kind == "recurrent"
        assert cls.tracker_match.entry.tracker_key == "irpf"

    async def test_classifies_recurrent_via_history(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_opp("Convocatoria IRPF 2024 programas interés general", fingerprint="old"))
        new = _opp("Convocatoria IRPF 2025 programas interés general", fingerprint="new")
        cls = await classify(
            new, tracker_entries=[], db_path=db_path
        )
        assert cls.kind == "recurrent"
        assert cls.historical_match is not None
        assert cls.confidence >= 0.85

    async def test_classifies_analogous(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(
            _opp(
                "Subvenciones para programas de inclusión social en zonas rurales",
                fingerprint="old",
            )
        )
        new = _opp(
            "Subvenciones para inclusión social y juventud rural Andalucía",
            fingerprint="new",
        )
        cls = await classify(new, tracker_entries=[], db_path=db_path)
        # Similar pero no idéntica → análoga
        assert cls.kind in {"analogous", "recurrent"}
        if cls.kind == "analogous":
            assert cls.historical_match is not None

    async def test_classifies_new_when_no_match(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_opp("Convocatoria IRPF infancia", fingerprint="old"))
        new = _opp(
            "Subvenciones para deporte profesional federado",
            fingerprint="new",
            organism="MINISTERIO DEPORTE",
        )
        cls = await classify(new, tracker_entries=[], db_path=db_path)
        assert cls.kind == "new"
        assert cls.confidence == 0.0
