"""Localización de la fecha de publicación en el diario oficial.

El caso de control es la BDNS 900123, que es donde se midió el problema: el
registro da el alta (22/07/2026) y no la publicación (28/07/2026), y contar los
quince días hábiles desde el alta la enseña vencida cuando está viva.

Ningún test de aquí toca la red: la búsqueda entra siempre por un doble, y el
cliente de Gemini por `respx`. Un test que dependiera de una búsqueda real
mediría el buscador, no el código.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from datetime import date as date_cls
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import publication, resolver
from grant_radar.deadline.model import ORIGIN_PRECEDENCE
from grant_radar.enrichment.base import (
    Citation,
    ProviderError,
    RateLimitError,
    SearchAnswer,
    date_in_url,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.enrichment.tavily_search import (
    TAVILY_ENDPOINT,
    TavilyAgenticSearch,
)

TODAY = date_cls(2026, 8, 13)
ALTA = date_cls(2026, 7, 22)
PUBLICACION = date_cls(2026, 7, 28)
DOCM_URL = "https://docm.jccm.es/docm/2026/07/28/pdf/2026_6543.pdf"

TEXT_FIN = "15 días hábiles desde el día siguiente a su publicación en el DOCM"


def _answer(
    payload: dict[str, Any] | str,
    *,
    dominios: tuple[str, ...] = ("docm.jccm.es",),
    consultas: tuple[str, ...] = (
        "convocatoria Fundación Asistencial bienes de inversión DOCM",
        "DOCM 28 julio 2026 sumario resolución Fundación Asistencial",
    ),
) -> SearchAnswer:
    """Respuesta de búsqueda con sus citas, como la devuelve el grounding."""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return SearchAnswer(
        text=text,
        citations=tuple(
            Citation(domain=d, uri=f"https://redirect.example/{d}") for d in dominios
        ),
        queries=consultas,
    )


def _payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "encontrada": True,
        "fecha_publicacion": PUBLICACION.isoformat(),
        "diario": "DOCM",
        "url": DOCM_URL,
        "evidencia": "Sumario del DOCM núm. 145, de 28 de julio de 2026",
    }
    base.update(overrides)
    return base


class _FakeSearch:
    """Doble del buscador. Registra las consultas que se le mandan."""

    model = "fake"

    def __init__(self, *respuestas: SearchAnswer | Exception) -> None:
        self.respuestas = list(respuestas)
        self.prompts: list[str] = []
        self.seeds: list[str | None] = []

    async def search(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        seed_query: str | None = None,
    ) -> SearchAnswer:
        self.prompts.append(user)
        self.seeds.append(seed_query)
        if not self.respuestas:
            raise ProviderError("sin respuestas preparadas")
        siguiente = self.respuestas.pop(0)
        if isinstance(siguiente, Exception):
            raise siguiente
        return siguiente


def _opp(**kwargs: Any) -> Opportunity:
    base: dict[str, Any] = {
        "fingerprint": "fp-900123",
        "source": "bdns",
        "url": "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/900123",
        "title": "Adquisición de bienes de inversión en recursos de atención a DCA",
        "organism": "Fundación Asistencial de Castilla-La Mancha",
        "detected_at": datetime(2026, 8, 12, tzinfo=UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)


def _opp_900123(**registry_extra: Any) -> Opportunity:
    """La convocatoria del caso de control, tal y como llega del registro."""
    registry: dict[str, Any] = {
        "codigo_bdns": "900123",
        "fecha_fin": None,
        "fecha_recepcion": ALTA.isoformat(),
        "text_fin": TEXT_FIN,
    }
    registry.update(registry_extra)
    return _opp(registry=registry, raw_text=f"Convocatoria\n\n{TEXT_FIN}")


class TestGuardas:
    """Cinco guardas, y ninguna sobra. Cualquier fallo devuelve `None`."""

    def test_la_respuesta_buena_sale_entera(self) -> None:
        found = publication.parse_answer(
            _answer(_payload()), today=TODAY, alta_bdns=ALTA
        )
        assert found is not None
        assert found.fecha == PUBLICACION
        assert found.url == DOCM_URL
        assert found.diario == "DOCM"
        assert len(found.consultas) == 2

    def test_sin_citas_no_hay_dato(self) -> None:
        """G2: sin citas lo que hay es un recuerdo, y un recuerdo de una fecha
        es justo lo que no se puede usar."""
        sin_citas = SearchAnswer(text=json.dumps(_payload()), citations=(), queries=())
        assert publication.parse_answer(sin_citas, today=TODAY, alta_bdns=ALTA) is None

    def test_la_url_tiene_que_estar_entre_lo_citado(self) -> None:
        """G2: citar el DOCM y devolver otra URL no la respalda."""
        answer = _answer(_payload(), dominios=("lamancha-noticias.example",))
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_una_nota_de_prensa_no_respalda_una_publicacion(self) -> None:
        """G3: es el ruido medido — la búsqueda genérica devuelve prensa."""
        answer = _answer(
            _payload(url="https://prensa.example/nota-fundacion-asistencial"),
            dominios=("prensa.example",),
        )
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_la_edicion_del_ano_anterior_se_cae_contra_el_alta(self) -> None:
        """G4: art. 20.8 de la Ley 38/2003 — el alta precede a la publicación.

        Es la guarda que mata el fallo empírico avisado: una búsqueda genérica
        sobre esta convocatoria devuelve la edición del año pasado.
        """
        answer = _answer(
            _payload(
                fecha_publicacion="2025-07-28",
                url="https://docm.jccm.es/docm/2025/07/28/pdf/2025_1234.pdf",
            )
        )
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_una_publicacion_del_futuro_no_existe(self) -> None:
        answer = _answer(_payload(fecha_publicacion="2026-09-01"))
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_demasiado_vieja_para_que_siga_abierto_un_plazo(self) -> None:
        """G5: sin alta que contrastar, la ventana sigue acotando por antigüedad."""
        answer = _answer(
            _payload(
                fecha_publicacion="2025-01-15",
                url="https://docm.jccm.es/docm/2025/01/15/pdf/2025_1.pdf",
            )
        )
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=None) is None

    def test_no_encontrada_es_una_respuesta_valida(self) -> None:
        answer = _answer({"encontrada": False})
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_una_respuesta_sin_json_no_inventa_nada(self) -> None:
        answer = _answer("Creo recordar que se publicó a finales de julio.")
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    @pytest.mark.parametrize("url", ["", "ftp://docm.jccm.es/x", "docm.jccm.es/x"])
    def test_sin_url_utilizable_no_hay_dato(self, url: str) -> None:
        """G1: la fecha viaja con su respaldo o no viaja."""
        answer = _answer(_payload(url=url))
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_el_nombre_del_diario_se_sanea(self) -> None:
        """Acaba renderizado en el correo: no lleva markup."""
        answer = _answer(_payload(diario="<b>DOCM</b>"))
        found = publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA)
        assert found is not None
        assert found.diario == "bDOCM/b"


class TestNuncaDevuelveElPlazo:
    """La restricción de diseño: la herramienta devuelve la publicación y su
    URL, jamás el vencimiento. El cálculo se queda en `rules`."""

    def test_lo_que_vuelve_no_tiene_donde_llevar_un_plazo(self) -> None:
        answer = _answer(
            _payload(fecha_limite="2026-08-31", plazo="15 días hábiles")
        )
        found = publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA)
        assert found is not None
        assert not hasattr(found, "fecha_limite")
        assert not hasattr(found, "plazo")
        # Y nada de eso se cuela por la puerta de atrás de la evidencia.
        assert "2026-08-31" not in found.evidencia

    def test_al_modelo_se_le_prohibe_calcularlo(self) -> None:
        assert "NO calcules plazos" in publication.SYSTEM_PROMPT


class TestCasoDeControl:
    """BDNS 900123: de una base estimada a una publicación con respaldo."""

    async def _resolver(
        self, opp: Opportunity, search: Any
    ) -> Any:
        async with httpx.AsyncClient() as client:
            return await resolver.resolve_online(
                opp,
                today=TODAY,
                client=client,
                db_path=Path("no-usada.db"),
                convocatorias_dir=Path("no-usada"),
                publication_search=search,
            )

    async def test_encuentra_la_publicacion_y_rules_calcula_el_plazo(self) -> None:
        """El plazo tiene que salir EXACTAMENTE igual que si la publicación la
        hubiera dado el registro en `anuncios[]`.

        Se compara contra ese camino en vez de contra una fecha escrita a mano
        a propósito: lo que se afirma es que una publicación localizada por
        búsqueda no es un cálculo distinto, es la misma aritmética con la fecha
        buena. Hoy son las dos el 18/08/2026.
        """
        gemelo = _opp_900123(anuncios=[{"fecha_publicacion": PUBLICACION.isoformat()}])
        esperado = resolver.resolve_offline(gemelo, today=TODAY)
        assert esperado.fecha == date_cls(2026, 8, 18)

        search = _FakeSearch(_answer(_payload()))
        resolved = await self._resolver(_opp_900123(), search)

        assert resolved.fecha == esperado.fecha
        # El plazo lo redacta el registro en `textFin`, así que el origen es
        # `registro_texto`: lo que aporta la publicación es el ancla, no quién
        # escribió el plazo. `calculada` es lo que dice que se contó desde ella.
        assert resolved.origen == "registro_texto"
        assert resolved.calculada
        assert resolved.fuente_url is not None

    async def test_la_fecha_de_publicacion_y_su_url_viajan_en_la_evidencia(
        self,
    ) -> None:
        """Sin cita verificable esto sería otra fecha deducida más."""
        search = _FakeSearch(_answer(_payload()))
        resolved = await self._resolver(_opp_900123(), search)

        assert "28/07/2026" in resolved.evidencia
        assert DOCM_URL in resolved.evidencia
        assert "localizada por búsqueda" in resolved.evidencia

    async def test_no_asciende_a_registro_ni_a_humano(self) -> None:
        """La publicación es un dato ENCONTRADO, no una confirmación de nadie:
        el correo lo tiene que seguir enseñando con reservas.

        `registro_texto` está por encima de `texto` pero sigue dentro de
        `DEDUCED_ORIGINS`, que es lo que decide si se enseña con reservas y si
        un automatismo puede retirarlo.
        """
        search = _FakeSearch(_answer(_payload()))
        resolved = await self._resolver(_opp_900123(), search)
        assert resolved.origen == "registro_texto"
        assert resolved.rank < ORIGIN_PRECEDENCE["registro"]
        assert resolved.is_deduced

    async def test_le_gana_a_la_fecha_sesgada_por_el_alta(self) -> None:
        """Las once vencidas de la auditoría lo estaban por este sesgo."""
        sin_buscar = resolver.resolve_offline(_opp_900123(), today=TODAY)
        assert sin_buscar.fecha == date_cls(2026, 8, 12)      # ya vencida el 13
        assert sin_buscar.confianza < 0.5                     # base estimada

        search = _FakeSearch(_answer(_payload()))
        resolved = await self._resolver(_opp_900123(), search)
        assert resolved.fecha > TODAY
        assert resolved.confianza > sin_buscar.confianza

    async def test_la_consulta_lleva_el_alta_para_acotar_el_ano(self) -> None:
        search = _FakeSearch(_answer(_payload()))
        await self._resolver(_opp_900123(), search)

        prompt = search.prompts[0]
        assert "900123" in prompt
        assert ALTA.isoformat() in prompt
        assert "DOCM" in prompt


class TestCuandoNoSeEncuentra:
    """«No la sé» es un resultado válido, y tiene que dejarlo todo como estaba."""

    async def _resolver(self, opp: Opportunity, search: Any) -> Any:
        async with httpx.AsyncClient() as client:
            return await resolver.resolve_online(
                opp,
                today=TODAY,
                client=client,
                db_path=Path("no-usada.db"),
                convocatorias_dir=Path("no-usada"),
                publication_search=search,
            )

    @pytest.mark.parametrize(
        "respuesta",
        [
            RateLimitError("429 sin cuota"),
            ProviderError("la red se cayó"),
            _answer({"encontrada": False}),
            _answer(_payload(), dominios=("prensa.example",)),
        ],
        ids=["cuota", "red", "no_encontrada", "sin_respaldo_oficial"],
    )
    async def test_degrada_a_lo_de_siempre(self, respuesta: Any) -> None:
        opp = _opp_900123()
        sin_buscar = resolver.resolve_offline(opp, today=TODAY)
        resolved = await self._resolver(opp, _FakeSearch(respuesta))

        assert resolved.fecha == sin_buscar.fecha
        assert resolved.origen == sin_buscar.origen
        assert resolved.evidencia == sin_buscar.evidencia

    async def test_sin_plazo_relativo_no_hay_nada_que_anclar(self) -> None:
        """Una convocatoria sin plazo que anclar se queda en `desconocido`, no
        estrena una fecha porque hayamos encontrado una publicación."""
        opp = _opp(registry={"fecha_recepcion": ALTA.isoformat()}, raw_text="")
        resolved = await self._resolver(opp, _FakeSearch(_answer(_payload())))
        assert resolved.origen == "desconocido"
        assert resolved.fecha is None


class TestCuandoNoSeGastaLaBusqueda:
    """La cuota es el recurso escaso: solo se busca donde puede cambiar algo."""

    def test_no_se_busca_si_el_registro_publica_la_fecha_de_fin(self) -> None:
        opp = _opp_900123(fecha_fin="2026-09-01")
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert not resolver.needs_publication_lookup(opp, resolved)

    def test_no_se_busca_si_el_registro_ya_da_el_anuncio(self) -> None:
        """La base ya es firme: una búsqueda solo podría empeorarla."""
        opp = _opp_900123(anuncios=[{"fecha_publicacion": PUBLICACION.isoformat()}])
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert not resolver.needs_publication_lookup(opp, resolved)

    def test_no_se_busca_sin_plazo_relativo_que_anclar(self) -> None:
        opp = _opp(registry={"fecha_recepcion": ALTA.isoformat()}, raw_text="")
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert not resolver.needs_publication_lookup(opp, resolved)

    def test_se_busca_justo_en_la_poblacion_medida(self) -> None:
        opp = _opp_900123()
        resolved = resolver.resolve_offline(opp, today=TODAY)
        assert resolver.needs_publication_lookup(opp, resolved)

    def test_una_publicacion_firme_no_la_pisa_la_buscada(self) -> None:
        """`_prefer_publication` solo sustituye bases ESTIMADAS."""
        firme = resolver.BaseDate(PUBLICACION, False, "el anuncio en el diario oficial")
        encontrada = publication.PublishedOn(
            fecha=date_cls(2026, 7, 1), url=DOCM_URL, diario="DOCM"
        )
        assert resolver._prefer_publication(firme, encontrada) is firme

    async def test_el_tope_por_pasada_se_respeta(self, tmp_path: Path) -> None:
        """Un día con muchas convocatorias no puede llevarse la cuota."""
        settings = Settings(db_path=tmp_path / "x.db", convocatorias_dir=tmp_path)
        opps = [
            _opp_900123() for _ in range(4)
        ]
        for i, opp in enumerate(opps):
            opp.fingerprint = f"fp{i}"
        search = _FakeSearch(*[_answer({"encontrada": False}) for _ in range(4)])

        _, stats = await resolver.resolve_deadlines(
            opps,
            settings=settings,
            today=TODAY,
            publication_search=search,
            max_publication_lookups=2,
        )
        assert stats.publicaciones_buscadas == 2
        assert stats.publicaciones_encontradas == 0

    async def test_las_encontradas_se_cuentan_aparte(self, tmp_path: Path) -> None:
        """Buscadas y encontradas separadas: su diferencia es la medida honesta
        de si la vía sirve."""
        settings = Settings(db_path=tmp_path / "x.db", convocatorias_dir=tmp_path)
        search = _FakeSearch(_answer(_payload()))

        _, stats = await resolver.resolve_deadlines(
            [_opp_900123()],
            settings=settings,
            today=TODAY,
            publication_search=search,
        )
        assert stats.publicaciones_buscadas == 1
        assert stats.publicaciones_encontradas == 1


class TestApagadoPorDefecto:
    def test_sin_variable_de_entorno_no_hay_buscador(self) -> None:
        assert publication.build_publication_search(Settings()) is None

    def test_encendido_pero_sin_clave_de_busqueda_tampoco(self) -> None:
        settings = Settings(
            publication_search_enabled=True, tavily_api_key="", gemini_api_key="k"
        )
        assert publication.build_publication_search(settings) is None

    def test_encendido_y_con_las_dos_patas_arranca(self) -> None:
        settings = Settings(
            publication_search_enabled=True, tavily_api_key="tvl", gemini_api_key="k"
        )
        assert isinstance(
            publication.build_publication_search(settings), TavilyAgenticSearch
        )


# --- El bucle de búsqueda -------------------------------------------------

PRENSA = {
    "title": "El Gobierno regional autoriza la concesión de subvenciones",
    "url": "https://www.castillalamancha.es/actualidad/notasdeprensa/el-gobierno-x",
    "content": "El Gobierno regional ha autorizado la concesión de ayudas...",
}
SUMARIO_DOCM = {
    "title": "III.- OTRAS DISPOSICIONES Y ACTOS",
    "url": DOCM_URL,
    "content": "Resolución de 22/07/2026, de la Fundación Asistencial... "
               "DOCM núm. 145 de 28 de julio de 2026.",
}


class _FakeProvider:
    """Pata de cascada de mentira. Devuelve respuestas preparadas, en orden."""

    name = "fake"
    model = "fake-1"

    def __init__(self, *respuestas: str) -> None:
        self.respuestas = list(respuestas)
        self.prompts: list[str] = []
        self.systems: list[str] = []

    async def complete(
        self, *, system: str, user: str, max_tokens: int = 600,
        json_object: bool = True,
    ) -> str:
        self.prompts.append(user)
        self.systems.append(system)
        if not self.respuestas:
            raise ProviderError("sin respuestas preparadas")
        return self.respuestas.pop(0)

    async def enrich(self, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError


def _buscar(query: str) -> str:
    return json.dumps({"accion": "buscar", "query": query})


def _tavily_search(*args: Any) -> Any:
    """Encadena una respuesta de Tavily por llamada."""
    return [httpx.Response(200, json={"results": list(r)}) for r in args]


class TestBucleDeBusqueda:
    """Lo que aporta frente a una consulta fija: poder cambiarla."""

    def _search(self, *respuestas: str, **kwargs: Any) -> TavilyAgenticSearch:
        provider = _FakeProvider(*respuestas)
        search = TavilyAgenticSearch(
            api_key="tvl", cascade=CascadeEnricher([provider]), **kwargs
        )
        search.provider = provider  # type: ignore[attr-defined]
        return search

    @respx.mock
    async def test_reformula_cuando_los_resultados_no_son_el_boletin(self) -> None:
        """Es el caso medido: la consulta obvia devuelve prensa; la segunda,
        con el mes y el objeto de la convocatoria, saca el DOCM."""
        route = respx.post(TAVILY_ENDPOINT).mock(
            side_effect=_tavily_search([PRENSA], [SUMARIO_DOCM, PRENSA])
        )
        search = self._search(
            _buscar("BDNS 900123 Fundación Asistencial DOCM"),
            _buscar("DOCM julio 2026 bienes de inversión daño cerebral adquirido"),
            json.dumps(_payload()),
        )
        answer = await search.search(system="s", user="u")

        assert route.call_count == 2
        assert len(answer.queries) == 2
        assert "docm.jccm.es" in [c.domain for c in answer.citations]

        found = publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA)
        assert found is not None
        assert found.fecha == PUBLICACION

    @respx.mock
    async def test_las_citas_son_lo_que_devolvio_el_buscador(self) -> None:
        """No lo que dice el modelo haber visto. Con esto, una URL recordada de
        memoria no pasa la guarda de anclaje: lo comprueba código."""
        respx.post(TAVILY_ENDPOINT).mock(side_effect=_tavily_search([PRENSA]))
        search = self._search(
            _buscar("convocatoria fundación asistencial"),
            json.dumps(_payload()),   # jura haber visto el DOCM
        )
        answer = await search.search(system="s", user="u")

        assert [c.domain for c in answer.citations] == ["castillalamancha.es"]
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    @respx.mock
    async def test_no_gasta_dos_veces_la_misma_consulta(self) -> None:
        respx.post(TAVILY_ENDPOINT).mock(side_effect=_tavily_search([PRENSA]))
        search = self._search(
            _buscar("la misma"),
            _buscar("la misma"),
            json.dumps({"encontrada": False}),
        )
        answer = await search.search(system="s", user="u")

        assert answer.queries == ("la misma",)
        assert "ya la has hecho" in search.provider.prompts[-1]  # type: ignore[attr-defined]

    @respx.mock
    async def test_en_la_ultima_ronda_se_le_obliga_a_contestar(self) -> None:
        """Sin esto, un modelo que solo sabe pedir búsquedas gasta la cuota
        entera y no contesta nunca."""
        respx.post(TAVILY_ENDPOINT).mock(
            side_effect=_tavily_search([PRENSA], [PRENSA], [PRENSA])
        )
        search = self._search(*[_buscar(f"q{i}") for i in range(5)], max_rounds=3)
        answer = await search.search(system="s", user="u")

        assert len(answer.queries) == 2          # la tercera ronda ya no busca
        assert "Ya no te quedan búsquedas" in search.provider.prompts[-1]  # type: ignore[attr-defined]
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    @respx.mock
    async def test_una_busqueda_caida_no_tumba_la_ronda(self) -> None:
        respx.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(500))
        search = self._search(
            _buscar("lo que sea"), json.dumps({"encontrada": False})
        )
        answer = await search.search(system="s", user="u")
        assert answer.citations == ()
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    @respx.mock
    async def test_si_no_hay_modelo_es_un_error_del_provider(self) -> None:
        """Y `lookup_publication_date` lo traga: el correo no depende de esto."""
        # La consulta semilla se lanza antes de preguntar al modelo, así que el
        # buscador sí recibe una llamada aunque luego no haya quien la lea.
        semilla = respx.post(TAVILY_ENDPOINT).mock(
            side_effect=_tavily_search([SUMARIO_DOCM])
        )
        search = self._search()          # la pata falla a la primera
        with pytest.raises(ProviderError):
            await search.search(system="s", user="u")

        found = await publication.lookup_publication_date(
            search, titulo="Convocatoria", today=TODAY
        )
        assert found is None
        assert semilla.call_count == 1

    @respx.mock
    async def test_al_modelo_se_le_explica_como_buscar(self) -> None:
        respx.post(TAVILY_ENDPOINT).mock(side_effect=_tavily_search([SUMARIO_DOCM]))
        search = self._search(_buscar("q"), json.dumps(_payload()))
        await search.search(system=publication.SYSTEM_PROMPT, user="u")

        system = search.provider.systems[0]  # type: ignore[attr-defined]
        assert "NO calcules plazos" in system          # lo que pide el llamante
        assert '"accion": "buscar"' in system          # cómo se busca


class TestFechaEnLaUrl:
    """Los boletines publican por fecha y la llevan en el enlace. Leerla es
    leer, no interpretar — y por eso sirve para contrastar al modelo."""

    @pytest.mark.parametrize(
        ("url", "esperada"),
        [
            (DOCM_URL, date_cls(2026, 7, 28)),
            ("https://docm.jccm.es/docm/2026/07/28/pdf/x.pdf", date_cls(2026, 7, 28)),
            ("https://docm.jccm.es/docm/eli/es-cm/o/2023/07/13", date_cls(2023, 7, 13)),
            ("https://boe.es/diario_boe/txt.php?id=BOE-B-2026-1234", None),
            ("https://docm.jccm.es/docm", None),
            ("https://x.example/2026/13/40/a.pdf", None),      # mes 13 no existe
        ],
    )
    def test_la_saca_de_la_ruta_aunque_venga_escapada(
        self, url: str, esperada: date_cls | None
    ) -> None:
        assert date_in_url(url) == esperada

    def test_si_no_cuadra_con_la_declarada_no_hay_dato(self) -> None:
        """G4. El enlace es del 28; decir que es del 30 invalida el par entero,
        porque una de las dos cosas está mal y no se sabe cuál."""
        answer = _answer(_payload(fecha_publicacion="2026-07-30"))
        assert publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA) is None

    def test_una_url_sin_fecha_no_estorba(self) -> None:
        """No todos los boletines la llevan: sin fecha en la URL, deciden las
        demás guardas."""
        answer = _answer(
            _payload(url="https://www.boe.es/diario_boe/txt.php?id=BOE-B-2026-9"),
            dominios=("boe.es",),
        )
        found = publication.parse_answer(answer, today=TODAY, alta_bdns=ALTA)
        assert found is not None
        assert found.fecha == PUBLICACION


class TestConsultaSembrada:
    """La primera consulta la pone el código, no el modelo.

    Medido el 13/08/2026 sobre el caso de control: escribiéndola el modelo, el
    boletín aparecía 1 vez de 6; sembrada, 6 de 6 y con una sola búsqueda.
    """

    def test_lleva_titulo_organismo_diario_y_mes(self) -> None:
        query = publication.seed_query(
            titulo="Adquisición de bienes de inversión",
            organismo="Fundación Asistencial de Castilla-La Mancha",
            diario="DOCM",
            ventana="julio de 2026 o agosto de 2026",
        )
        assert query == (
            "Adquisición de bienes de inversión "
            "Fundación Asistencial de Castilla-La Mancha "
            "DOCM julio de 2026 o agosto de 2026"
        )

    def test_conserva_las_tildes(self) -> None:
        """Sin ellas la misma consulta deja de encontrar el boletín: está
        medido, y es la razón de que el texto viaje sin normalizar."""
        query = publication.seed_query(titulo="Adquisición de bienes de inversión")
        assert "Adquisición" in query

    def test_aguanta_que_falte_todo_menos_el_titulo(self) -> None:
        assert publication.seed_query(titulo="Ayudas") == "Ayudas"

    def test_la_ventana_de_meses_sale_del_alta_y_de_hoy(self) -> None:
        prompt = publication.build_user_prompt(
            titulo="x", alta_bdns=ALTA, today=TODAY
        )
        assert "julio de 2026 o agosto de 2026" in prompt

    def test_una_ventana_demasiado_ancha_no_acota_y_se_calla(self) -> None:
        """Enumerar diez meses devuelve al modelo al año a secas."""
        prompt = publication.build_user_prompt(
            titulo="x", alta_bdns=date_cls(2025, 1, 1), today=TODAY
        )
        assert "La publicación es de" not in prompt

    async def test_el_lookup_siembra_la_consulta(self) -> None:
        search = _FakeSearch(_answer(_payload()))
        await publication.lookup_publication_date(
            search,
            titulo="Adquisición de bienes de inversión",
            today=TODAY,
            organismo="Fundación Asistencial de Castilla-La Mancha",
            diario="DOCM",
            alta_bdns=ALTA,
        )
        seed = search.seeds[0]
        assert seed is not None
        assert "Adquisición de bienes de inversión" in seed
        assert "DOCM" in seed
        assert "julio de 2026" in seed


class TestBucleSembrado:
    @respx.mock
    async def test_la_semilla_se_busca_antes_de_preguntar_al_modelo(self) -> None:
        """El modelo arranca con resultados delante: su primera decisión ya es
        si vale lo que hay, no qué escribir."""
        route = respx.post(TAVILY_ENDPOINT).mock(
            side_effect=_tavily_search([SUMARIO_DOCM])
        )
        provider = _FakeProvider(json.dumps(_payload()))
        search = TavilyAgenticSearch(
            api_key="tvl", cascade=CascadeEnricher([provider])
        )
        answer = await search.search(
            system="s", user="u", seed_query="la consulta construida"
        )

        assert route.call_count == 1
        assert answer.queries == ("la consulta construida",)
        assert "docm.jccm.es" in [c.domain for c in answer.citations]
        # Y el modelo la ve ya resuelta en su primer turno.
        assert "RESULTADOS DE «la consulta construida»" in provider.prompts[0]
        assert "fecha en la URL: 28/07/2026" in provider.prompts[0]

    @respx.mock
    async def test_la_semilla_gasta_una_ronda_pero_deja_reformular(self) -> None:
        route = respx.post(TAVILY_ENDPOINT).mock(
            side_effect=_tavily_search([PRENSA], [SUMARIO_DOCM])
        )
        provider = _FakeProvider(_buscar("otra cosa"), json.dumps(_payload()))
        search = TavilyAgenticSearch(
            api_key="tvl", cascade=CascadeEnricher([provider]), max_rounds=3
        )
        answer = await search.search(system="s", user="u", seed_query="la semilla")

        assert route.call_count == 2
        assert answer.queries == ("la semilla", "otra cosa")
