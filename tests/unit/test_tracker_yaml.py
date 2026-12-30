"""Valida el tracker.yaml propio o, si no está, el de ejemplo.

Dos bloques:
1. Invariantes estructurales del YAML (claves únicas, keywords seguras, meses
   válidos) — protegen contra ediciones manuales rotas.
2. Clasificación end-to-end con títulos sintéticos de convocatorias públicas
   (compuestos desde conocimiento público, nunca desde el corpus): las líneas
   recurrentes deben matchear su tracker con score >= 0.5 y el ruido no.
"""

import typing
from datetime import UTC, datetime

import pytest

from grant_radar.config.settings import PROJECT_ROOT, tracker_yaml_path
from grant_radar.crawler.base import Opportunity
from grant_radar.recurrence.classifier import TRACKER_MIN_SCORE
from grant_radar.tracker.recurring import best_match, load_tracker_entries


@pytest.fixture(scope="module")
def entries():
    loaded = load_tracker_entries(tracker_yaml_path())
    assert loaded, "tracker.yaml no cargó ninguna entrada"
    return loaded


def _opp(title: str, organism: str | None = None, raw_text: str = "") -> Opportunity:
    return Opportunity(
        fingerprint="x",
        source="test",
        url="https://example.com",
        title=title,
        organism=organism,
        raw_text=raw_text,
        detected_at=datetime.now(UTC),
    )


class TestYamlInvariants:
    def test_covers_taxonomy(self, entries) -> None:
        if tracker_yaml_path().name == "tracker.example.yaml":
            pytest.skip("solo aplica al tracker propio, no al de ejemplo")
        # El mínimo sale de la taxonomía de la entidad, que no se publica. Sin
        # ella no hay nada que cubrir: es un clon con el ejemplo copiado a
        # `tracker.yaml`, como pide el README, o el tracker de otra organización.
        if not (PROJECT_ROOT / "docs" / "taxonomia-corpus.md").exists():
            pytest.skip("solo aplica donde está la taxonomía de la entidad")
        # La taxonomía identifica ~30 líneas recurrentes activas + watchers.
        assert len(entries) >= 30
        assert sum(1 for e in entries if e.enabled) >= 25

    def test_unique_keys(self, entries) -> None:
        keys = [e.tracker_key for e in entries]
        assert len(keys) == len(set(keys))

    def test_required_fields(self, entries) -> None:
        for e in entries:
            assert e.tracker_key and e.name, f"entrada sin key/name: {e}"
            assert e.organism_keywords, f"{e.tracker_key}: sin organism_keywords"
            assert e.title_keywords_any_of or e.title_keywords_all_of, (
                f"{e.tracker_key}: sin keywords de título"
            )

    def test_months_valid(self, entries) -> None:
        for e in entries:
            for m in e.apertura_meses_historico:
                assert 1 <= m <= 12, f"{e.tracker_key}: mes inválido {m}"

    def test_no_substring_trap_keywords(self, entries) -> None:
        """El matching es substring: keywords <3 chars (o 'pris'/'once' sueltas)
        matchearían dentro de otras palabras ('aprisa', 'once de marzo')."""
        forbidden = {"pris", "once", "coop", "ab", "gu", "cr", "cu"}
        for e in entries:
            for kw in e.organism_keywords + e.title_keywords_any_of + e.title_keywords_all_of:
                assert len(kw) >= 3, f"{e.tracker_key}: keyword demasiado corta {kw!r}"
                assert kw.lower() not in forbidden, (
                    f"{e.tracker_key}: keyword-trampa por substring {kw!r}"
                )


class TestRecurrentLinesMatch:
    """Títulos sintéticos (conocimiento público) → tracker esperado."""

    CASES: typing.ClassVar = [
        (
            "Resolución por la que se convocan subvenciones para la realización de "
            "programas de interés general con cargo a la asignación tributaria del IRPF",
            "MINISTERIO DE DERECHOS SOCIALES Y AGENDA 2030",
            "irpf-nacional",
        ),
        (
            "Convocatoria de subvenciones para proyectos de cooperación internacional "
            "al desarrollo de la Junta de Comunidades de Castilla-La Mancha",
            "Junta de Comunidades de Castilla-La Mancha",
            "jccm-cooperacion",
        ),
        (
            "Convocatoria de subvenciones a proyectos de inclusión social del sistema "
            "público de servicios sociales de Castilla-La Mancha",
            "Consejería de Bienestar Social",
            "jccm-pris",
        ),
        (
            "Convocatoria de subvenciones de cooperación al desarrollo de la "
            "Diputación Provincial de Guadalajara",
            "Diputación de Guadalajara",
            "dipu-guadalajara-cooperacion",
        ),
        (
            "Convocatoria de Ayudas a Proyectos Sociales de la Fundación Mutua Madrileña",
            "Fundación Mutua Madrileña",
            "fundacion-mutua-madrilena",
        ),
        (
            "Programa Social de la Fundación Iberdrola España: convocatoria de ayudas",
            "Fundación Iberdrola España",
            "fundacion-iberdrola-social",
        ),
    ]

    @pytest.mark.parametrize(("title", "organism", "expected_key"), CASES)
    def test_matches_expected_tracker(
        self, entries, title: str, organism: str, expected_key: str
    ) -> None:
        m = best_match(_opp(title, organism), entries)
        assert m is not None, f"sin match para: {title}"
        assert m.entry.tracker_key == expected_key
        assert m.score >= TRACKER_MIN_SCORE


class TestNoiseDoesNotMatch:
    NOISE: typing.ClassVar = [
        ("Subvenciones para la modernización de explotaciones agrarias", "Consejería de Agricultura"),
        ("Ayudas al deporte profesional y de élite", "Consejo Superior de Deportes"),
        ("Convocatoria de becas de investigación en física de partículas", "CSIC"),
    ]

    @pytest.mark.parametrize(("title", "organism"), NOISE)
    def test_noise(self, entries, title: str, organism: str) -> None:
        m = best_match(_opp(title, organism), entries)
        assert m is None or m.score < TRACKER_MIN_SCORE, (
            f"ruido matcheó {m.entry.tracker_key} con score {m.score:.2f}: {title}"
        )
