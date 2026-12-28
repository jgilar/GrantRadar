"""Golden test del pre-filtro con el ruido REAL del email de sembrado.

Todo lo que aparece aquí salió del primer run: 102 items marcados como
notificables de los que ~15 eran convocatorias. Lo que este test fija es qué
parte de ese ruido se puede matar sin gastar una sola llamada LLM.

Lo que NO cae aquí (la ayuda de Muface a personas físicas, un directorio
de centros, la home de fundaciononce.es) necesita juicio semántico y le toca al
gate: ver `tests/integration/test_gate_golden_live.py`.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from itertools import cycle, islice

import pytest

from grant_radar.config.settings import load_ong_profile
from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.ong_filter import filter_opportunity
from grant_radar.gate.prefilter import (
    BLOCKED_DOMAINS,
    MOTIVO_DOMINIO,
    MOTIVO_OTRA_CCAA,
    MOTIVO_SIN_TEMAS,
    MOTIVO_VIEJO,
    OTHER_REGION_DOMAINS,
    is_blocked_domain,
    is_other_region_domain,
    is_stale,
    prefilter,
    rejection_reason,
)
from grant_radar.gate.prompt import summarize_profile

HOY = datetime(2026, 8, 10, tzinfo=UTC)


def _opp(title: str, url: str, *, source: str = "tavily", raw_text: str = "") -> Opportunity:
    return Opportunity(
        fingerprint=url,
        source=source,
        url=url,
        title=title,
        raw_text=raw_text or title,
        detected_at=HOY,
    )


@pytest.fixture
def profile() -> dict:
    return {
        "ong": {"legal_aliases": ["fundación ejemplo social"]},
        "themes": ["discapacidad", "personas mayores", "inclusión social", "cooperación"],
        "eligible_entity_types": ["fundación", "entidad sin ánimo de lucro"],
        "exclude_keywords": ["i+d+i empresarial"],
        "territory": {
            "scopes": ["nacional"],
            "comunidades_autonomas": ["castilla-la mancha"],
            "provincias": ["guadalajara", "toledo"],
            "municipios": [],
        },
        "amounts": {"min_eur": 2000, "max_eur": 300000},
    }


class TestBlockedDomains:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch?v=abc123",
            "https://youtu.be/abc123",
            "https://www.facebook.com/fundacion/posts/1",
            "https://x.com/alguien/status/1",
            "https://es.linkedin.com/pulse/subvenciones",
        ],
    )
    def test_social_media_never_is_a_convocatoria(self, url: str) -> None:
        assert is_blocked_domain(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.iberley.es/temas/ayudas-entidades-sin-fines-lucro",
            "https://infoayudas.com/buscar-subvenciones",
            "https://www.corresponsables.com/actualidad/fundacion-iberdrola",
            "https://ayudaspublicas.minsait.com/detalle/123",
        ],
    )
    def test_aggregators_and_press_are_blocked(self, url: str) -> None:
        """Hablan de convocatorias ajenas: no hay dónde solicitar. El gate no
        los frena —iberley.es entró con encaje 1.0— y además duplican la
        convocatoria real cuando la web oficial también se detecta."""
        assert is_blocked_domain(url)

    def test_official_sources_pass(self) -> None:
        assert not is_blocked_domain("https://www.infosubvenciones.es/bdnstrans/x")
        assert not is_blocked_domain("https://docm.jccm.es/docm/sumario.do")

    def test_femp_clm_is_not_blocked(self) -> None:
        """Parece un agregador y no lo es: convoca en nombre propio."""
        assert not is_blocked_domain("https://www.fempclm.es/convocatorias/1")


class TestFreshness:
    def test_old_pdf_is_stale(self) -> None:
        assert is_stale(
            "Bases reguladoras 2019",
            "https://ejemplo.es/docs/bases_2019.pdf",
            today=HOY,
        )

    def test_current_year_is_fresh(self) -> None:
        assert not is_stale("Convocatoria 2026", "https://ejemplo.es/x", today=HOY)

    def test_previous_year_still_passes(self) -> None:
        """El año anterior puede seguir vigente: no se descarta."""
        assert not is_stale("Convocatoria 2025", "https://ejemplo.es/x", today=HOY)

    def test_no_year_is_not_evidence_of_age(self) -> None:
        assert not is_stale("Convocatoria de ayudas", "https://ejemplo.es/x", today=HOY)

    def test_recent_year_wins_over_old_one(self) -> None:
        assert not is_stale(
            "Convocatoria 2026 (modifica las bases de 2019)",
            "https://ejemplo.es/x",
            today=HOY,
        )


class TestOtherRegions:
    def test_gva_is_another_region(self) -> None:
        assert is_other_region_domain("https://www.gva.es/es/inicio/procedimientos")

    def test_clm_and_state_are_not(self) -> None:
        assert not is_other_region_domain("https://docm.jccm.es/x")
        assert not is_other_region_domain("https://www.boe.es/diario_boe/x")
        assert not is_other_region_domain("https://www.infosubvenciones.es/x")


class TestGoldenNoise:
    """El ruido concreto del email de sembrado que debe morir sin LLM."""

    def test_deterministic_noise_is_dropped(self, profile: dict) -> None:
        ruido = [
            _opp(
                "Charla sobre discapacidad en jóvenes",
                "https://www.youtube.com/watch?v=xyz",
            ),
            _opp(
                "Bases reguladoras discapacidad 2019",
                "https://ejemplo.es/bases_2019.pdf",
            ),
            _opp(
                "Convocatoria de subvenciones para entidades de discapacidad",
                "https://www.gva.es/es/inicio/procedimientos?id=1",
            ),
        ]
        survivors, stats = prefilter(ruido, profile, today=HOY)

        assert survivors == []
        assert stats.dropped_domain == 1
        assert stats.dropped_stale == 1
        assert stats.dropped_other_region == 1

    def test_real_convocatorias_survive(self, profile: dict) -> None:
        buenas = [
            _opp(
                "Fundación Iberdrola España — Programa Social 2026",
                "https://www.fundacioniberdrolaespana.org/programa-social/",
                raw_text="Convocatoria de ayudas a entidades sin ánimo de lucro "
                "para proyectos de inclusión social",
            ),
            _opp(
                "Bases de la convocatoria EROSKI 2026",
                "https://www.fundacioneroski.es/convocatorias/",
                raw_text="Ayudas a entidades sin ánimo de lucro, inclusión social",
            ),
            _opp(
                "IRPF Castilla-La Mancha: proyectos de interés social 2026",
                "https://docm.jccm.es/docm/descargarArchivo.do?ruta=x",
                raw_text="Subvenciones para proyectos de discapacidad e inclusión "
                "social en Castilla-La Mancha",
            ),
        ]
        survivors, stats = prefilter(buenas, profile, today=HOY)
        assert len(survivors) == 3
        assert stats.kept == 3

    def test_registry_items_skip_domain_rules(self, profile: dict) -> None:
        """BDNS viene de un registro ya filtrado por región: sus items no se
        descartan por keywords ni por dominio, los juzga el gate."""
        bdns = _opp(
            "Subvención nominativa para el club deportivo",
            "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/924300",
            source="bdns",
        )
        survivors, stats = prefilter([bdns], profile, today=HOY)
        assert survivors == [bdns]
        assert stats.dropped_keywords == 0

    def test_keyword_filter_still_applies_to_web_results(self, profile: dict) -> None:
        fuera = _opp(
            "Ayudas a la innovación tecnológica de pymes industriales",
            "https://ejemplo.es/pymes",
        )
        survivors, stats = prefilter([fuera], profile, today=HOY)
        assert survivors == []
        assert stats.dropped_keywords == 1


class TestRejectionReason:
    """Releer una fila guardada y saber si el pre-filtro la tiró.

    Es lo que separa, en `notifier.open_set`, «esto lo descartamos a propósito»
    de «esto espera a alguien». Si se equivoca hacia un lado infla el aviso con
    ruido; si se equivoca hacia el otro silencia una retención de verdad.
    """

    def test_las_dos_lecturas_de_las_reglas_coinciden(self, profile: dict) -> None:
        """El test que ata las dos: lo que el pre-filtro tira es EXACTAMENTE lo
        que `rejection_reason` marca después.

        Sin esto, añadir un dominio a `BLOCKED_DOMAINS` y olvidarse de la
        segunda lectura no rompería nada visible — solo haría que el aviso
        contase una cosa distinta de la que pasó, que es el fallo que ninguna
        prueba pilla por sí sola.
        """
        corpus = [
            _opp("Charla sobre discapacidad", "https://www.youtube.com/watch?v=xyz"),
            _opp("Bases discapacidad 2019", "https://ejemplo.es/bases_2019.pdf"),
            _opp(
                "Subvenciones para entidades de discapacidad",
                "https://www.gva.es/es/inicio/procedimientos?id=1",
            ),
            _opp("Ayudas a la innovación de pymes", "https://ejemplo.es/pymes"),
            _opp(
                "IRPF Castilla-La Mancha: interés social 2026",
                "https://docm.jccm.es/docm/x",
                raw_text="Subvenciones de inclusión social en Castilla-La Mancha",
            ),
            _opp(
                "Subvención nominativa del club deportivo",
                "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/924300",
                source="bdns",
            ),
        ]
        survivors, _ = prefilter(corpus, profile, today=HOY)

        supervivientes = {id(o) for o in survivors}
        for opp in corpus:
            paso = id(opp) in supervivientes
            motivo = rejection_reason(opp, profile, today=HOY)
            assert (motivo is None) is paso, (
                f"{opp.title!r}: el pre-filtro dice paso={paso} y la relectura "
                f"dice motivo={motivo!r}"
            )

    def test_cada_regla_da_su_motivo(self, profile: dict) -> None:
        """Los motivos son la etiqueta con la que se agrega. Si dos reglas
        cayeran en la misma, el agregado dejaría de decir qué hay que mirar."""
        casos = [
            (_opp("Charla", "https://www.youtube.com/watch?v=x"), MOTIVO_DOMINIO),
            (_opp("Bases 2019", "https://ejemplo.es/b_2019.pdf"), MOTIVO_VIEJO),
            (_opp("Ayudas", "https://www.gva.es/x"), MOTIVO_OTRA_CCAA),
        ]
        for opp, esperado in casos:
            assert rejection_reason(opp, profile, today=HOY) == esperado

        sin_temas = _opp("Ayudas a pymes", "https://ejemplo.es/pymes")
        assert rejection_reason(sin_temas, profile, today=HOY) == MOTIVO_SIN_TEMAS

        con_temas = _opp(
            "Ayudas a la inclusión social", "https://ejemplo.es/inclusion"
        )
        assert rejection_reason(con_temas, profile, today=HOY) is None

    def test_la_regla_4_tambien_se_evalua_con_el_perfil_de_hoy(
        self, profile: dict
    ) -> None:
        """Las cuatro reglas responden por HOY, y la 4 no era una excepción.

        `matches_ong_profile` es la decisión que se guardó el día del alta, bajo
        el perfil de aquel día. Leerla aquí hacía que la respuesta se congelara
        justo en el eje que más se mueve: el perfil se ensancha —el bloque de
        empleo se añadió el 13/08/2026— y la fila seguía contándose como
        descartada por un vocabulario que ya no rige.

        Y lo guardado no era ni siquiera coherente consigo mismo: `upsert`
        refresca `raw_text` en cada redetección y NO toca `matches_ong_profile`,
        así que la decisión congelada no correspondía ni al perfil de hoy ni al
        texto guardado hoy.
        """
        # Guardada como «no encaja»; con el perfil de hoy encaja. Ya no la
        # tira nadie: pasa a esperar al gate, que es quien decide.
        ensanchada = _opp(
            "Ayudas a la inclusión social", "https://fundacionx.org/ayudas"
        )
        ensanchada.matches_ong_profile = False
        assert rejection_reason(ensanchada, profile, today=HOY) is None

        # Y al revés: guardada como «encaja», hoy no encaja. La decisión vieja
        # no la mantiene en la cola.
        estrechada = _opp("Ayudas a pymes industriales", "https://ejemplo.es/pymes")
        estrechada.matches_ong_profile = True
        assert rejection_reason(estrechada, profile, today=HOY) == MOTIVO_SIN_TEMAS

    def test_la_regla_4_se_recalcula_sobre_el_texto_guardado(
        self, profile: dict
    ) -> None:
        """No solo del título: `raw_text` y `amount_eur` también están en la
        fila, y son lo que `filter_opportunity` necesita además del título.

        Importa porque el título de una convocatoria del DOCM o del BOE suele
        ser el nombre administrativo del expediente, y el tema del perfil vive
        en el cuerpo. Si la relectura mirara solo el título, la mitad de lo que
        el pre-filtro dejó pasar se releería como descartado.
        """
        con_tema_solo_en_el_cuerpo = _opp(
            "Resolución de 3 de marzo de la Consejería de Bienestar",
            "https://ejemplo.es/resolucion",
            raw_text="Subvenciones para proyectos de inclusión social",
        )
        assert rejection_reason(con_tema_solo_en_el_cuerpo, profile, today=HOY) is None

    def test_el_registro_no_lo_tira_ninguna_regla(self, profile: dict) -> None:
        """BDNS salta las cuatro: sus keywords son señal, no veto. Que la regla
        4 se recalcule no lo cambia — un texto suyo sin ningún tema del perfil
        sigue esperando al gate, y leerlo como descarte silenciaría una
        convocatoria real de la Junta retenida por un gate caído."""
        bdns = _opp(
            "Subvención nominativa",
            "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/924300",
            source="bdns",
        )
        bdns.matches_ong_profile = False
        assert rejection_reason(bdns, profile, today=HOY) is None

    def test_el_criterio_es_el_de_hoy(self, profile: dict) -> None:
        """Un dominio que hoy no está bloqueado deja la fila esperando; el día
        que se bloquee, deja de esperar. Se quiere justo eso: el aviso habla de
        lo que hay que mirar HOY, no de lo que se decidió aquel día."""
        opp = _opp("Convocatoria de inclusión social", "https://fundacionx.org/ayudas")
        assert rejection_reason(opp, profile, today=HOY) is None

        opp.url = "https://www.iberley.es/algo"
        assert rejection_reason(opp, profile, today=HOY) == MOTIVO_DOMINIO


class TestElEnsancheDelPerfilNoResucitaNada:
    """La cifra que hay que vigilar cuando la regla 4 pasó a recalcularse.

    MEDIDO SOBRE LA COPIA DE PRODUCCIÓN DEL 19/08/2026, sobre las 100 filas con
    `matches_ong_profile = 0` y sin veredicto del gate:

      - 51 pasarían el perfil de HOY. El perfil se ha ensanchado desde que se
        guardaron esas decisiones, así que recalcular la regla 4 las revive.
      - 0 de esas 51 llegan a ninguna parte: 26 caen antes por dominio de otra
        CCAA, 20 por dominio bloqueado y 5 por material viejo.

    Hoy, por tanto, el cambio no mueve una sola cifra del correo. Lo que se fija
    aquí es ese 0, porque el día que suba habrá cambiado algo de verdad: una
    fila que estaba contada como «descartada a propósito» pasará a contarse como
    «espera a alguien» y levantará el warning de `notifier.open_set`. Puede ser
    correcto —una convocatoria de Castilla-La Mancha congelada bajo un perfil
    viejo es exactamente lo que esto viene a rescatar— pero no puede pasar sin
    que nadie se entere.

    El corpus es sintético y el perfil también, a propósito: reproduce la FORMA
    de lo medido (cuántas encajan hoy, y por qué regla las tira el pre-filtro
    antes de llegar a la 4) sin quedar atado al contenido de `ong_profile.yaml`,
    que se edita a menudo y movería el 51 sin que hubiera cambiado nada del
    mecanismo. Lo que sí son reales son las listas de dominios: las 26 y las 20
    se construyen sobre `OTHER_REGION_DOMAINS` y `BLOCKED_DOMAINS`, de modo que
    sacar un dominio de cualquiera de las dos sube el 0 y hace saltar el test.
    """

    TEMA = "proyectos de inclusión social"
    SIN_TEMA = "Ayudas a la innovación tecnológica de pymes industriales"

    def _corpus(self) -> list[Opportunity]:
        """Las 100 filas con perfil guardado a 0: 51 que hoy encajarían y 49 no.

        Las 51 se reparten como en producción —26 de otra CCAA, 20 de dominio
        bloqueado, 5 de material viejo— y ninguna llega a la regla 4 porque las
        1-3 corren antes. Los años de las viejas son todos anteriores a
        `HOY.year - 1`, que es el corte de `is_stale`.
        """
        otras_ccaa = islice(cycle(sorted(OTHER_REGION_DOMAINS)), 26)
        bloqueados = islice(cycle(sorted(BLOCKED_DOMAINS)), 20)

        corpus = [
            *(
                _opp(f"Ayudas a {self.TEMA}", f"https://www.{d}/convocatoria/{i}")
                for i, d in enumerate(otras_ccaa)
            ),
            *(
                _opp(f"Charla sobre {self.TEMA}", f"https://www.{d}/publicacion/{i}")
                for i, d in enumerate(bloqueados)
            ),
            *(
                _opp(
                    f"Bases reguladoras de {self.TEMA}",
                    f"https://ejemplo.es/bases_{anio}.pdf",
                )
                for anio in range(2019, 2024)
            ),
            *(
                _opp(self.SIN_TEMA, f"https://ejemplo.es/pymes/{i}")
                for i in range(49)
            ),
        ]
        # El alta las guardó como «no encaja». Ese es el punto de partida: la
        # fila dice 0 y el perfil de hoy dice otra cosa.
        for opp in corpus:
            opp.matches_ong_profile = False
        return corpus

    def test_el_corpus_reproduce_la_forma_de_produccion(self, profile: dict) -> None:
        """Guarda del propio corpus: 100 filas, todas con perfil 0."""
        corpus = self._corpus()
        assert len(corpus) == 100
        assert not any(o.matches_ong_profile for o in corpus)

    def test_cincuenta_y_una_encajan_con_el_perfil_de_hoy(self, profile: dict) -> None:
        """El ensanche es real y se mide: 51 de las 100 pasan la regla 4 hoy.

        Es la mitad del corpus, y es lo que hacía que leer `matches_ong_profile`
        no respondiera «por qué se tiraría HOY» sino «por qué se tiró aquel día».
        """
        encajan = [o for o in self._corpus() if filter_opportunity(o, profile).matches]
        assert len(encajan) == 51

    def test_ninguna_de_las_51_llega_al_gate(self, profile: dict) -> None:
        """El 0 de producción, y el reparto por el que se queda en 0.

        Si este test empieza a fallar con un número mayor que 0, NO es un fallo
        del test: es que una fila que hasta ayer se descartaba ha pasado a
        esperar veredicto. Hay que mirar cuál y por qué —típicamente, un dominio
        que ha salido de `BLOCKED_DOMAINS` o de `OTHER_REGION_DOMAINS`— y decidir
        si el warning nuevo de `notifier.open_set` es el que se quiere.
        """
        encajan = [o for o in self._corpus() if filter_opportunity(o, profile).matches]
        motivos = Counter(rejection_reason(o, profile, today=HOY) for o in encajan)

        assert motivos == {
            MOTIVO_OTRA_CCAA: 26,
            MOTIVO_DOMINIO: 20,
            MOTIVO_VIEJO: 5,
        }
        # Dicho del derecho, que es como se lee la cifra: ninguna llega.
        assert motivos[None] == 0
        # Y ninguna de las 51 cae por la regla 4 — las tiran las 1-3, que corren
        # antes. Es justo lo que hace que recalcular la 4 hoy no cambie nada.
        assert motivos[MOTIVO_SIN_TEMAS] == 0

    def test_las_cien_siguen_sin_esperar_nada(self, profile: dict) -> None:
        """Las 49 que tampoco encajan hoy caen por la regla 4, y el total sigue
        siendo que ninguna de las 100 espera a nadie."""
        corpus = self._corpus()
        motivos = Counter(rejection_reason(o, profile, today=HOY) for o in corpus)

        assert motivos[None] == 0
        assert motivos[MOTIVO_SIN_TEMAS] == 49


class TestVocabularioDeEmpleo:
    """El perfil de `ong_profile.yaml` (o su ejemplo), no el sintético de arriba.

    Lo que se fija aquí es el ensanche del 13/08/2026: sin `empleo` en `themes`,
    el pre-filtro tiraba la única pérdida real del barrido auditado antes de que
    el gate llegara a juzgarla. El test usa el YAML de verdad a propósito —
    contra un perfil de mentira no diría nada sobre la convocatoria que se
    perdió.
    """

    @pytest.fixture
    def perfil_real(self) -> dict:
        return load_ong_profile()

    def test_accedemos_llega_al_gate(self, perfil_real: dict) -> None:
        """Caso de control: «Ayudas al empleo ACCEDEMOS» (Fundación MAPFRE,
        cierre 30/09/2026). Que el gate luego la acepte o no es cosa del gate;
        lo que se arregla aquí es que ni siquiera llegaba a que la juzgaran."""
        accedemos = _opp(
            "Convocatoria de Ayudas al Empleo ACCEDEMOS 2026",
            "https://www.fundacionmapfre.org/premios-ayudas/convocatorias/"
            "contratacion/ayudas-empleo",
            raw_text="350 ayudas orientadas a fomentar la creación de nuevos "
            "empleos en pequeñas y medianas empresas, autónomos y entidades "
            "sociales",
        )
        survivors, _ = prefilter([accedemos], perfil_real, today=HOY)

        assert survivors == [accedemos]
        assert "empleo" in accedemos.profile_match_reason

    def test_el_indice_de_mapfre_tambien_pasa(self, perfil_real: dict) -> None:
        """El watcher apunta al índice de convocatorias, cuyo texto dice «Ayudas
        a la contratación» — la otra forma que usa MAPFRE."""
        indice = _opp(
            "Convocatorias — Fundación MAPFRE",
            "https://www.fundacionmapfre.org/premios-ayudas/convocatorias/",
            source="watcher:fundacion-mapfre",
            raw_text="Ayudas a la contratación. XVIII convocatoria de Ayudas a "
            "Proyectos Sociales.",
        )
        survivors, _ = prefilter([indice], perfil_real, today=HOY)
        assert survivors == [indice]

    @pytest.mark.parametrize(
        ("titulo", "url"),
        [
            # El ruido del barrido real que el vocabulario nuevo NO puede
            # resucitar. Cada uno cae por una regla distinta, y todos llevan
            # ahora palabras de empleo a propósito: si alguno empieza a pasar,
            # es que se ha ensanchado de más.
            ("Ayudas a la innovación tecnológica de pymes industriales",
             "https://ejemplo.es/pymes"),
            ("Convocatoria ayudas empleo", "https://www.facebook.com/x/posts/1"),
            ("Ayudas al empleo", "https://www.iberley.es/temas/ayudas-empleo"),
            ("Subvenciones empleo tercer sector", "https://infoayudas.com/buscar"),
            ("Empleo y tercer sector", "https://www.corresponsables.com/actualidad/x"),
            ("Ayudas contratación personas con discapacidad",
             "https://www.gva.es/es/inicio/procedimientos?id=1"),
            ("Ayudas al empleo para entidades sociales",
             "https://www.caib.es/convocatoria/1"),
            ("Fomento del empleo en el tercer sector",
             "https://www.xunta.gal/axudas/1"),
            ("Contratación de personas en riesgo de exclusión",
             "https://www.juntaex.es/convocatoria/1"),
            ("Ayudas a la contratación indefinida",
             "https://www.comunidad.madrid/servicios/empleo/1"),
        ],
    )
    def test_el_ruido_de_regresion_sigue_cayendo(
        self, perfil_real: dict, titulo: str, url: str
    ) -> None:
        survivors, _ = prefilter([_opp(titulo, url)], perfil_real, today=HOY)
        assert survivors == []

    def test_el_gate_ve_el_empleo_en_el_perfil(self, perfil_real: dict) -> None:
        """Ensanchar solo el pre-filtro sería media solución: el resumen del
        perfil que viaja al system prompt está recortado a 60 temas
        (`_dedupe_themes`), así que una keyword añadida al final de la lista
        pasa el filtro pero deja al gate juzgando el encaje de una convocatoria
        de empleo contra un perfil que no menciona el empleo por ninguna parte.
        """
        assert "empleo" in summarize_profile(perfil_real)
