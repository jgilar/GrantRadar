"""Tests del tracker recurrente: matching de opportunities contra tracker.yaml."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from grant_radar.crawler.base import Opportunity
from grant_radar.tracker.heuristics import (
    TrackerEntry,
    match_opportunity,
    url_for_year,
)
from grant_radar.tracker.recurring import best_match, load_tracker_entries


def _opp(title: str, organism: str | None = None, raw_text: str = "") -> Opportunity:
    return Opportunity(
        fingerprint="x",
        source="boe",
        url="https://example.com",
        title=title,
        organism=organism,
        raw_text=raw_text,
        detected_at=datetime.now(UTC),
    )


@pytest.fixture
def irpf_entry() -> TrackerEntry:
    return TrackerEntry(
        tracker_key="irpf",
        name="IRPF",
        organism="MINISTERIO DE DERECHOS SOCIALES",
        organism_keywords=["ministerio de derechos sociales", "derechos sociales"],
        title_keywords_any_of=["interés general", "irpf"],
        title_keywords_all_of=[],
        apertura_meses_historico=[3, 4],
        url_template=None,
        notes="",
        enabled=True,
    )


class TestMatchOpportunity:
    def test_match_by_organism_and_keyword(self, irpf_entry: TrackerEntry) -> None:
        opp = _opp(
            "Convocatoria de programas de interés general 2026",
            organism="MINISTERIO DE DERECHOS SOCIALES Y AGENDA 2030",
        )
        m = match_opportunity(opp, irpf_entry)
        assert m is not None
        assert m.score > 0.5
        assert "ministerio de derechos sociales" in [k.lower() for k in m.matched_organism_keywords]

    def test_no_match_wrong_organism(self, irpf_entry: TrackerEntry) -> None:
        opp = _opp(
            "Convocatoria de programas de interés general",
            organism="MINISTERIO DE EDUCACIÓN",
        )
        assert match_opportunity(opp, irpf_entry) is None

    def test_no_match_missing_keyword(self, irpf_entry: TrackerEntry) -> None:
        opp = _opp(
            "Convocatoria de subvenciones varias",
            organism="MINISTERIO DE DERECHOS SOCIALES",
        )
        assert match_opportunity(opp, irpf_entry) is None

    def test_disabled_entry_still_matches(self, irpf_entry: TrackerEntry) -> None:
        # El matching es puro: enabled lo interpreta el classifier (disabled →
        # "convocatoria antigua reactivada"), no el matcher.
        irpf_entry.enabled = False
        opp = _opp("Convocatoria IRPF", organism="MINISTERIO DE DERECHOS SOCIALES")
        assert match_opportunity(opp, irpf_entry) is not None

    def test_accent_insensitive(self, irpf_entry: TrackerEntry) -> None:
        opp = _opp(
            "Convocatoria interes general 2026",  # sin tilde
            organism="ministerio de derechos sociales",
        )
        m = match_opportunity(opp, irpf_entry)
        assert m is not None

    def test_all_of_strict(self) -> None:
        entry = TrackerEntry(
            tracker_key="x", name="x", organism="X",
            organism_keywords=["fundacion la caixa"],
            title_keywords_any_of=["infancia"],
            title_keywords_all_of=["beca", "estudios"],
            apertura_meses_historico=[],
            url_template=None, notes="", enabled=True,
        )
        opp_match = _opp(
            "Beca infancia para estudios",
            organism="Fundacion La Caixa",
        )
        opp_partial = _opp(
            "Beca infancia",
            organism="Fundacion La Caixa",
        )
        assert match_opportunity(opp_match, entry) is not None
        assert match_opportunity(opp_partial, entry) is None


class TestBestMatch:
    def test_picks_highest_score(self, irpf_entry: TrackerEntry) -> None:
        other = TrackerEntry(
            tracker_key="other", name="Other", organism="X",
            organism_keywords=["ministerio"],
            title_keywords_any_of=["programas"],
            title_keywords_all_of=[],
            apertura_meses_historico=[],
            url_template=None, notes="", enabled=True,
        )
        opp = _opp(
            "Programas de interés general IRPF",
            organism="MINISTERIO DE DERECHOS SOCIALES",
        )
        m = best_match(opp, [other, irpf_entry])
        assert m is not None
        assert m.entry.tracker_key == "irpf"

    def test_returns_none_when_no_match(self, irpf_entry: TrackerEntry) -> None:
        opp = _opp("Subvenciones para deporte profesional", organism="Federación")
        assert best_match(opp, [irpf_entry]) is None


class TestLoadTrackerEntries:
    def test_loads_from_yaml(self, tmp_path: Path) -> None:
        yaml_path = tmp_path / "tracker.yaml"
        yaml_path.write_text(
            yaml.safe_dump(
                {
                    "trackers": [
                        {
                            "tracker_key": "test",
                            "name": "Test",
                            "organism": "X",
                            "organism_keywords": ["x"],
                            "title_keywords_any_of": ["foo"],
                            "title_keywords_all_of": [],
                            "apertura_meses_historico": [4],
                            "url_template": None,
                            "notes": "",
                            "enabled": True,
                        }
                    ]
                },
                allow_unicode=True,
            )
        )
        entries = load_tracker_entries(yaml_path)
        assert len(entries) == 1
        assert entries[0].tracker_key == "test"

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        assert load_tracker_entries(tmp_path / "nope.yaml") == []


def test_url_for_year_template() -> None:
    assert url_for_year("https://example.com/{year}/conv", 2026) == "https://example.com/2026/conv"
    assert url_for_year(None, 2026) is None


class TestOrganismOverMatching:
    """Bug del sembrado: `organism_keywords` se evaluaba sobre el `raw_text`
    completo, así que una mención de pasada en el cuerpo bastaba para atribuir
    la convocatoria a un organismo que no la convoca."""

    @pytest.fixture
    def imserso_entry(self) -> TrackerEntry:
        return TrackerEntry(
            tracker_key="imserso-envejecimiento-activo",
            name="IMSERSO programas de envejecimiento activo",
            organism="INSTITUTO DE MAYORES Y SERVICIOS SOCIALES IMSERSO",
            organism_keywords=["imserso", "instituto de mayores y servicios sociales"],
            title_keywords_any_of=["subvenciones", "convocatoria", "ayudas"],
            title_keywords_all_of=[],
            apertura_meses_historico=[7],
            url_template=None,
            notes="",
            enabled=True,
        )

    def test_body_mention_does_not_attribute_the_organism(
        self, imserso_entry: TrackerEntry
    ) -> None:
        """Caso real con el tema cambiado: una página divulgativa quedó etiquetada
        como si convocara el organismo que solo mencionaba."""
        opp = _opp(
            "Recursos y ayudas para personas mayores",
            organism="portal divulgativo",
            raw_text=(
                "Portal de recursos para mayores. Colaboramos con entidades "
                "financiadas por el IMSERSO, el instituto de mayores y servicios sociales."
            ),
        )
        assert match_opportunity(opp, imserso_entry) is None

    def test_organism_field_still_matches(self, imserso_entry: TrackerEntry) -> None:
        opp = _opp(
            "Convocatoria de subvenciones para programas de envejecimiento activo",
            organism="INSTITUTO DE MAYORES Y SERVICIOS SOCIALES (IMSERSO)",
        )
        assert match_opportunity(opp, imserso_entry) is not None

    def test_title_still_matches_when_organism_is_empty(
        self, imserso_entry: TrackerEntry
    ) -> None:
        """Muchas fuentes no rellenan `organism` pero lo llevan en el título."""
        opp = _opp(
            "IMSERSO: convocatoria de subvenciones a entidades del tercer sector",
            organism=None,
        )
        assert match_opportunity(opp, imserso_entry) is not None

    def test_consultancy_is_not_the_irpf_convener(
        self, irpf_entry: TrackerEntry
    ) -> None:
        """Otro caso real: una consultora etiquetada como IRPF."""
        opp = _opp(
            "Servicios de consultoría para entidades sociales",
            organism="Consultora Ejemplo S.L.",
            raw_text=(
                "Te ayudamos a presentar tu convocatoria de interés general del "
                "IRPF ante el ministerio de derechos sociales."
            ),
        )
        assert match_opportunity(opp, irpf_entry) is None
