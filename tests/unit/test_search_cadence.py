"""Cadencia del search web: diaria por defecto, semanal sin tocar código.

El cambio del 13/08/2026 no fue de configuración. Con la comparación anterior
—`today.weekday() == settings.search_weekday`— NO existía ningún valor que
significara «todos los días», así que pasar a diario exigía tocar el
orquestador. Lo que se fija aquí es que ya no: que el valor por defecto es
diario y que se vuelve a semanal solo con `GRANT_SEARCH_DAYS`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import structlog

from grant_radar.config.settings import Settings, parse_search_days
from grant_radar.orchestrator import _should_run_search

# Lunes 10 → domingo 16 de agosto de 2026.
SEMANA = [datetime(2026, 8, 10 + d, 2, 30, tzinfo=UTC) for d in range(7)]


def _settings(**kw) -> Settings:
    return Settings(smtp_user="", notify_to="", **kw)


class TestParseSearchDays:
    def test_asterisco_es_todos_los_dias(self) -> None:
        assert parse_search_days("*") is None

    def test_un_dia_suelto(self) -> None:
        assert parse_search_days("0") == frozenset({0})

    def test_lista_de_dias(self) -> None:
        assert parse_search_days("0,3") == frozenset({0, 3})

    def test_tolera_espacios(self) -> None:
        assert parse_search_days(" 0 , 3 ") == frozenset({0, 3})

    @pytest.mark.parametrize("spec", ["", "lunes", "7", "-1", "0,9", "0;3", "1.5"])
    def test_lo_que_no_se_entiende_levanta(self, spec: str) -> None:
        with pytest.raises(ValueError, match="GRANT_SEARCH_DAYS"):
            parse_search_days(spec)


class TestCadencia:
    def test_por_defecto_corre_todos_los_dias(self) -> None:
        """El requisito del cambio: diario sin configurar nada."""
        settings = _settings()
        assert settings.search_days == "*"
        assert [_should_run_search(settings, d) for d in SEMANA] == [True] * 7

    def test_se_vuelve_a_semanal_sin_tocar_codigo(self) -> None:
        """La cadencia de antes —lunes— era `search_weekday = 0`. Ahora es un
        valor de entorno, que es lo que se pedía: la decisión depende de una
        cuota que puede cambiar."""
        settings = _settings(search_days="0")
        corre = [_should_run_search(settings, d) for d in SEMANA]
        assert corre == [True, False, False, False, False, False, False]

    def test_admite_el_escalon_intermedio(self) -> None:
        """Dos veces por semana (~8 % del plan Tavily) era una de las opciones
        medidas, y con un solo entero no cabía."""
        settings = _settings(search_days="0,3")
        corre = [_should_run_search(settings, d) for d in SEMANA]
        assert corre == [True, False, False, True, False, False, False]

    def test_un_valor_roto_avisa_pero_no_apaga_el_search(self) -> None:
        """Entre las dos formas de equivocarse en un job desatendido, un search
        de más cuesta nueve créditos de una cuota que sobra y un search de menos
        es un día ciego del que nadie se entera. Lo que no puede es callarse."""
        settings = _settings(search_days="lunes")
        with structlog.testing.capture_logs() as logs:
            assert _should_run_search(settings, SEMANA[2]) is True

        avisos = [e for e in logs if e["event"] == "orchestrator.search_days.invalido"]
        assert len(avisos) == 1
        assert avisos[0]["log_level"] == "warning"
        assert avisos[0]["fallback"] == "diario"
