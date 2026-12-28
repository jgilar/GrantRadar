"""La traza del embudo: clave estable, etapa de pérdida y coste cero apagada.

Lo que hay que blindar aquí no es tanto el formato del volcado como las dos
propiedades de las que depende la auditoría de cobertura:

1. Que la clave sea la misma en todas las etapas — el crawler solo tiene el
   código BDNS y el resto del embudo solo tiene la URL.
2. Que apagada no acumule nada. Una traza que se llena en el job de cada noche
   sería una fuga de memoria a cambio de un fichero que nadie lee.
"""

from __future__ import annotations

import json

from grant_radar.observability.trace import (
    RunTrace,
    lost_at,
    reset_trace,
    trace,
    trace_key,
)

FICHA = "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/900123"


class TestTraceKey:
    def test_codigo_explicito_y_url_dan_la_misma_clave(self) -> None:
        """La propiedad de la que depende todo: el crawler anota por código y
        el pre-filtro por URL, y tienen que caer en la misma fila."""
        assert trace_key(None, codigo="900123") == trace_key(FICHA)

    def test_url_ajena_se_usa_tal_cual(self) -> None:
        assert trace_key("https://fundacionmapfre.org/ayudas") == (
            "https://fundacionmapfre.org/ayudas"
        )

    def test_sin_url_no_revienta(self) -> None:
        assert trace_key(None) == "sin-url"


class TestApagada:
    def test_no_acumula_ni_escribe(self, tmp_path) -> None:
        t = RunTrace(None)
        assert not t.enabled
        t.record("bdns:1", "crawler", resultado="aceptada")
        assert t.rows() == []
        assert t.dump() == 0

    def test_sin_variable_de_entorno_la_global_esta_apagada(self, monkeypatch) -> None:
        monkeypatch.delenv("GRANT_TRACE_PATH", raising=False)
        reset_trace(None)
        try:
            assert not trace().enabled
        finally:
            reset_trace(None)


class TestEtapas:
    def test_las_etapas_no_se_pisan(self, tmp_path) -> None:
        t = RunTrace(tmp_path / "traza.jsonl")
        t.record("bdns:1", "crawler", titulo="Ayudas", resultado="aceptada")
        t.record("bdns:1", "prefilter", resultado="kept")
        t.record("bdns:1", "gate", resultado="no_notificable", criterios=["encaje"])

        (row,) = t.rows()
        assert row["crawler"]["titulo"] == "Ayudas"
        assert row["prefilter"]["resultado"] == "kept"
        assert row["gate"]["criterios"] == ["encaje"]

    def test_segunda_llamada_a_la_misma_etapa_actualiza(self, tmp_path) -> None:
        t = RunTrace(tmp_path / "traza.jsonl")
        t.record("bdns:1", "crawler", titulo="Ayudas")
        t.record("bdns:1", "crawler", resultado="descartado_plazo")

        (row,) = t.rows()
        assert row["crawler"] == {"titulo": "Ayudas", "resultado": "descartado_plazo"}


class TestLostAt:
    def test_devuelve_la_primera_etapa_que_descarta(self) -> None:
        row = {
            "crawler": {"resultado": "aceptada"},
            "prefilter": {"resultado": "kept"},
            "gate": {"resultado": "no_notificable"},
        }
        assert lost_at(row) == "gate"

    def test_none_si_llego_al_correo(self) -> None:
        row = {
            "crawler": {"resultado": "aceptada"},
            "prefilter": {"resultado": "kept"},
            "gate": {"resultado": "notificable"},
            "deadline": {"resultado": "resuelto"},
            "notify": {"resultado": "enviada"},
        }
        assert lost_at(row) is None

    def test_sin_plazo_no_cuenta_como_perdida(self) -> None:
        """Una convocatoria sin fecha sigue yendo al correo: la falta de un dato
        no es una exclusión, y la traza no debe contarla como tal."""
        row = {
            "gate": {"resultado": "notificable"},
            "deadline": {"resultado": "sin_plazo"},
            "notify": {"resultado": "enviada"},
        }
        assert lost_at(row) is None


class TestDump:
    def test_escribe_jsonl_con_la_etapa_de_perdida(self, tmp_path) -> None:
        destino = tmp_path / "sub" / "traza.jsonl"
        t = RunTrace(destino)
        t.record("bdns:2", "crawler", resultado="descartado_concesion_directa")
        t.record("bdns:1", "crawler", resultado="aceptada")

        assert t.dump() == 2
        filas = [json.loads(line) for line in destino.read_text().splitlines()]
        assert [f["key"] for f in filas] == ["bdns:1", "bdns:2"]
        assert filas[1]["perdida_en"] == "crawler"
        assert filas[0]["perdida_en"] is None

    def test_un_destino_imposible_no_levanta(self, tmp_path) -> None:
        """La traza mide el run; no puede tumbarlo."""
        fichero = tmp_path / "fichero"
        fichero.write_text("no soy un directorio")
        t = RunTrace(fichero / "traza.jsonl")
        t.record("bdns:1", "crawler", resultado="aceptada")
        assert t.dump() == 0
