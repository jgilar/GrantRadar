"""Tests del filtro por perfil ONG."""

from datetime import UTC, datetime

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.ong_filter import filter_opportunity


@pytest.fixture
def profile() -> dict:
    return {
        "themes": ["infancia", "cooperación internacional", "inclusión social"],
        "exclude_keywords": ["investigación científica", "startup"],
        "eligible_entity_types": ["asociación", "fundación", "ong"],
        "amounts": {"min_eur": 1000, "max_eur": 500000, "warn_outside_range": True},
        "territory": {
            "scopes": ["nacional", "europa"],
            "comunidades_autonomas": ["andalucia"],
            "provincias": [],
            "municipios": [],
        },
    }


def _make_opp(title: str, raw_text: str = "", amount_eur: int | None = None) -> Opportunity:
    return Opportunity(
        fingerprint="x",
        source="test",
        url="https://example.com",
        title=title,
        raw_text=raw_text,
        amount_eur=amount_eur,
        detected_at=datetime.now(UTC),
    )


class TestFilterOpportunity:
    def test_matching_theme_passes(self, profile: dict) -> None:
        opp = _make_opp(
            "Convocatoria de subvenciones para programas de infancia",
            raw_text="Asociaciones del tercer sector pueden solicitar.",
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert "infancia" in decision.reason.lower()

    def test_no_theme_match_rejected(self, profile: dict) -> None:
        opp = _make_opp(
            "Subvenciones para deporte profesional",
            raw_text="Convocatoria para clubes deportivos federados.",
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is False
        assert "tema" in decision.reason.lower()

    def test_excluded_keyword_with_theme_passes_with_a_warning(self, profile: dict) -> None:
        """Antes esto se descartaba, y era deliberado. Se invirtió el criterio:
        bastaba una palabra suelta en cualquier punto del texto —y el raw_text
        de BDNS trae la finalidad entera— para tirar una convocatoria buena sin
        dejar rastro visible. Con temas del perfil presentes, la exclusión pasa
        a ser un aviso y decide el gate, que lee el texto en contexto."""
        opp = _make_opp(
            "Subvenciones para infancia mediante investigación científica",
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert any("excluidas" in w.lower() for w in decision.warnings)

    def test_excluded_keyword_without_theme_still_rejects(self, profile: dict) -> None:
        """Sin nada del perfil que lo contradiga, la exclusión sigue vetando."""
        opp = _make_opp("Programa para startup de base tecnológica")
        decision = filter_opportunity(opp, profile)
        assert decision.matches is False
        assert "exclu" in decision.reason.lower()

    def test_amount_below_range_warns_but_passes(self, profile: dict) -> None:
        opp = _make_opp(
            "Ayudas a programas de infancia",
            amount_eur=500,
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert any("por debajo" in w.lower() for w in decision.warnings)

    def test_amount_above_range_warns_but_passes(self, profile: dict) -> None:
        opp = _make_opp(
            "Convocatoria de cooperación internacional",
            amount_eur=10_000_000,
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert any("por encima" in w.lower() for w in decision.warnings)

    def test_amount_in_range_no_warning(self, profile: dict) -> None:
        opp = _make_opp("Subvenciones de inclusión social", amount_eur=20000)
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert decision.warnings == []

    def test_legal_alias_explicit_mention_matches_without_themes(
        self, profile: dict
    ) -> None:
        """Si la convocatoria nombra explícitamente a la ONG, match aunque no
        haya tema relevante (caso: resolución de prórroga, convenio nominal)."""
        profile_with_aliases = {
            **profile,
            "ong": {
                "name": "Test Foundation",
                "legal_aliases": [
                    "asociación de prueba",
                    "fundación ejemplo social",
                ],
            },
        }
        opp = _make_opp(
            "Resolución de prórroga del convenio con Fundación Ejemplo Social",
            raw_text="Se prorroga el convenio firmado con la entidad.",
        )
        decision = filter_opportunity(opp, profile_with_aliases)
        assert decision.matches is True
        assert "mención explícita" in decision.reason.lower()
        assert "fundación ejemplo social" in decision.reason.lower()

    def test_legal_alias_now_overrides_hard_exclude(self, profile: dict) -> None:
        """Criterio invertido a propósito: que un texto nombre a la entidad pesa
        más que una palabra de la blocklist.

        El coste conocido es este caso: una convocatoria para startups que cite
        a la ONG de pasada entra igual. Se asume porque el caso contrario
        —perder una resolución o una prórroga que la nombra— es mucho más caro,
        y el falso positivo se descarta de un clic en el panel."""
        profile_with_aliases = {
            **profile,
            "ong": {"legal_aliases": ["fundación ejemplo social"]},
        }
        opp = _make_opp(
            "Convocatoria startup acelera con menciones a Fundación Ejemplo Social",
            raw_text="Fondo para startups innovadoras.",
        )
        decision = filter_opportunity(opp, profile_with_aliases)
        assert decision.matches is True
        assert "mención explícita" in decision.reason.lower()

    def test_no_legal_aliases_field_is_safe(self, profile: dict) -> None:
        """Profile sin `ong.legal_aliases` no rompe el filtro (back-compat)."""
        opp = _make_opp(
            "Convocatoria infancia",
            raw_text="Asociaciones",
        )
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True

    def test_accent_insensitive_match(self, profile: dict) -> None:
        opp = _make_opp("Subvencion para INFANCIA en Andalucia")
        decision = filter_opportunity(opp, profile)
        assert decision.matches is True
        assert "andalucia" in decision.reason.lower() or "territorio" in decision.reason.lower()
