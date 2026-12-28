"""El gate con las patas cayéndose: qué se reintenta, cuánto se espera y cuándo
se deja de esperar.

Entre el 12 y el 27/12/2026 el gate se cayó 12 noches de 16, siempre igual: un
503 pasajero de Gemini, Groq con el modelo retirado, Gemma ahogada con un lote
de 18 y la pata local sin descargar. Un solo fallo tiraba la noche entera.

Las APIs las simula respx y el tiempo un reloj falso, así que aquí no hay ni red
ni esperas de verdad. La cascada se monta con el `gate.yaml` REAL: si alguien
sube un lote por encima de lo que admite Groq, estos tests lo dicen.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import respx
import structlog

from grant_radar.config.settings import Settings, load_gate_config
from grant_radar.enrichment.base import (
    CascadeExhaustedError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    RequestTooLargeError,
    TransientProviderError,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.enrichment.gemini import GeminiProvider
from grant_radar.enrichment.openai_compat import OpenAICompatProvider
from grant_radar.gate.batch import (
    GATE_BUDGET_SECONDS,
    LEG_HOLD_SECONDS,
    escalate_ambiguous,
    evaluate,
)
from grant_radar.gate.cascade_builder import build_gate_cascade
from grant_radar.gate.prompt import GateItem
from grant_radar.observability.logging import setup_logging

CLAVE_GEMINI = "clave-de-gemini-que-no-debe-verse"
GROQ_TPM = 8_000


class Reloj:
    """Reloj falso: `sleep` adelanta la hora en vez de esperar."""

    def __init__(self) -> None:
        self.ahora = 1_000.0
        self.esperas: list[float] = []

    def __call__(self) -> float:
        return self.ahora

    async def sleep(self, segundos: float) -> None:
        self.esperas.append(segundos)
        self.ahora += segundos


@pytest.fixture
def reloj() -> Reloj:
    return Reloj()


@pytest.fixture
def profile() -> dict:
    """Sintético, pero con el tamaño del real: el system prompt se repite en
    cada petición y cuenta para los tokens por minuto."""
    return {
        "ong": {"name": "Entidad de prueba para la inclusión social"},
        "themes": [f"{i:02d} ámbito de trabajo social" for i in range(60)],
        "eligible_entity_types": ["fundación", "entidad sin ánimo de lucro", "ONG"],
        "territory": {
            "comunidades_autonomas": ["castilla-la mancha"],
            "provincias": ["Toledo", "Albacete", "Ciudad Real", "Cuenca", "Guadalajara"],
            "scopes": ["nacional", "autonómico", "europeo"],
        },
        "amounts": {"min_eur": 1000, "max_eur": 100000},
        "exclude_keywords": [f"exclusión {i}" for i in range(12)],
    }


def _items(n: int) -> list[GateItem]:
    """Convocatorias con el tamaño de las de BDNS, que son las más largas."""
    return [
        GateItem(
            id=f"{i:064x}",
            titulo=f"Convocatoria {i} de subvenciones en régimen de concurrencia "
            "competitiva a entidades privadas sin ánimo de lucro para programas de "
            "prevención de la exclusión y de atención a personas con discapacidad",
            url=f"https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/{900000 + i}",
            snippet="Texto de las bases reguladoras de la ayuda. " * 12,
            fuente="bdns",
            organismo="Consejería de Bienestar Social de la Junta de Comunidades",
            tipo_convocatoria="Concurrencia competitiva - canónica",
            tipos_beneficiarios=[
                "PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA",
                "PYME Y PERSONAS FÍSICAS QUE DESARROLLAN ACTIVIDAD ECONÓMICA",
            ],
            finalidad="Servicios Sociales y Promoción Social",
        )
        for i in range(n)
    ]


def _veredictos(user: str, *, encaje: float = 0.9) -> str:
    """La respuesta de un modelo sano a un prompt de lote o de escalación."""
    datos = json.loads(user[min(i for i in (user.find("["), user.find("{")) if i >= 0) :])
    return json.dumps(
        {
            "veredictos": [
                {
                    "id": d["id"],
                    "tipo_pagina": "convocatoria_abierta",
                    "elegible_entidades_sin_animo_lucro": True,
                    "territorio_aplica": True,
                    "plazo_vigente": True,
                    "encaje_perfil": encaje,
                    "titulo_limpio": d["titulo"][:80],
                    "deadline_iso": None,
                    "resumen_1_linea": "Resumen",
                }
                for d in (datos if isinstance(datos, list) else [datos])
            ]
        }
    )


class Api:
    """Una API simulada: contesta bien salvo lo que diga `falla(n_petición)`."""

    def __init__(
        self,
        reloj: Reloj,
        falla: Callable[[int], httpx.Response | Exception | None] = lambda _: None,
        *,
        latencia: float = 3.0,
        encaje: float = 0.9,
    ) -> None:
        self.reloj, self.falla = reloj, falla
        self.latencia, self.encaje = latencia, encaje
        self.lotes: list[int] = []
        self.horas: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        gemini = "contents" in body
        user = (
            body["contents"][0]["parts"][0]["text"]
            if gemini
            else body["messages"][1]["content"]
        )
        self.lotes.append(user.count('"titulo"'))
        self.horas.append(self.reloj())
        self.reloj.ahora += self.latencia
        if (fallo := self.responde_mal(body)) is not None:
            if isinstance(fallo, Exception):
                raise fallo
            return fallo
        texto = _veredictos(user, encaje=self.encaje)
        if gemini:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": texto}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": texto}}]})

    def responde_mal(self, body: dict) -> httpx.Response | Exception | None:
        return self.falla(len(self.lotes))


class Groq(Api):
    """Groq con su límite de tokens por minuto, contando `max_tokens`."""

    def __init__(self, reloj: Reloj, *, tpm: int = GROQ_TPM, **kwargs) -> None:
        super().__init__(reloj, **kwargs)
        self.tpm = tpm
        self.tokens: list[int] = []
        self._ventana: list[tuple[float, int]] = []

    def responde_mal(self, body: dict) -> httpx.Response | None:
        # Con estos prompts Groq cuenta un token cada 3,7 caracteres (medido el
        # 27/12/2026): con 3,5 el simulador es algo más estricto que él.
        entrada = int(sum(len(m["content"]) for m in body["messages"]) / 3.5)
        tokens = entrada + body["max_tokens"]
        self.tokens.append(tokens)
        if tokens > self.tpm:
            return httpx.Response(413, json={"error": {"message": "Request too large"}})
        ahora = self.reloj()
        self._ventana = [(t, n) for t, n in self._ventana if ahora - t < 60]
        libres = self.tpm - sum(n for _, n in self._ventana)
        for t, n in self._ventana:
            if libres >= tokens:
                break
            libres += n
            espera = t + 60 - ahora
        if tokens > self.tpm - sum(n for _, n in self._ventana):
            return httpx.Response(
                429,
                headers={"retry-after": str(int(espera))},
                json={"error": {"message": "Rate limit reached (TPM)"}},
            )
        self._ventana.append((ahora, tokens))
        return None


def _503(_: int) -> httpx.Response:
    return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})


def _404(_: int) -> httpx.Response:
    return httpx.Response(404, json={"error": {"message": "model not found"}})


@pytest.fixture
def red() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def _montar(
    red: respx.MockRouter, reloj: Reloj, *, flash: Api, gemma: Api, groq: Api, local: Api
) -> CascadeEnricher:
    red.post(url__regex=r"/models/gemini-.*:generateContent").mock(side_effect=flash)
    red.post(url__regex=r"/models/gemma-.*:generateContent").mock(side_effect=gemma)
    red.post(host="api.groq.com").mock(side_effect=groq)
    red.post(host="ollama.test").mock(side_effect=local)
    cascade = build_gate_cascade(
        Settings(
            gemini_api_key=CLAVE_GEMINI,
            groq_api_key="clave-groq",
            ollama_url="http://ollama.test:11434",
        ),
        config=load_gate_config(),
    )
    assert cascade is not None
    cascade.clock = reloj
    return cascade


class TestLaNocheMala:
    """Los tres escenarios que hundían el correo, con la cascada de producción."""

    async def test_un_503_suelto_no_deja_a_nadie_sin_evaluar(
        self, red: respx.MockRouter, reloj: Reloj, profile: dict
    ) -> None:
        flash = Api(reloj, lambda n: _503(n) if n == 3 else None)
        groq = Groq(reloj)
        cascade = _montar(
            red, reloj, flash=flash, groq=groq,
            gemma=Api(reloj, _503), local=Api(reloj, _404),
        )
        outcome = await evaluate(_items(60), cascade, profile, sleep=reloj.sleep)

        assert len(outcome.verdicts) == 60
        assert outcome.unevaluated == []
        assert not outcome.exhausted
        assert groq.lotes == [], "un tropiezo suelto lo resuelve la misma pata"

    async def test_sin_gemini_en_toda_la_noche_lo_hace_groq(
        self, red: respx.MockRouter, reloj: Reloj, profile: dict
    ) -> None:
        groq = Groq(reloj, encaje=0.45)     # dudosas: fuerza también la escalación
        cascade = _montar(
            red, reloj, groq=groq,
            flash=Api(reloj, _503), gemma=Api(reloj, _503), local=Api(reloj, _404),
        )
        items, inicio = _items(60), reloj()
        outcome = await evaluate(items, cascade, profile, sleep=reloj.sleep)

        assert len(outcome.verdicts) == 60
        assert outcome.unevaluated == []
        assert not outcome.exhausted
        assert max(groq.tokens) <= GROQ_TPM

        # Y con lo que sobra del tope caben las 20 revisiones una a una.
        outcome = await escalate_ambiguous(
            outcome, items, cascade, profile, sleep=reloj.sleep
        )
        assert not outcome.exhausted
        assert max(groq.tokens) <= GROQ_TPM
        assert reloj() - inicio <= GATE_BUDGET_SECONDS

    async def test_con_todo_caido_termina_dentro_del_tope(
        self, red: respx.MockRouter, reloj: Reloj, profile: dict
    ) -> None:
        caidas = [Api(reloj, _503) for _ in range(4)]
        cascade = _montar(
            red, reloj, flash=caidas[0], groq=caidas[1], gemma=caidas[2], local=caidas[3]
        )
        items, inicio = _items(60), reloj()
        outcome = await evaluate(items, cascade, profile, sleep=reloj.sleep)

        assert outcome.exhausted is True
        assert sorted(outcome.unevaluated) == sorted(i.id for i in items)
        assert outcome.verdicts == {}
        assert reloj() - inicio <= GATE_BUDGET_SECONDS
        assert all(len(api.lotes) > 4 for api in caidas), "se insistió, no se abandonó"

    async def test_si_ninguna_va_a_volver_no_se_espera(
        self, red: respx.MockRouter, reloj: Reloj, profile: dict
    ) -> None:
        """Cuatro 404: esperar 35 minutos solo retrasaría el correo."""
        cascade = _montar(
            red, reloj,
            flash=Api(reloj, _404), groq=Api(reloj, _404),
            gemma=Api(reloj, _404), local=Api(reloj, _404),
        )
        outcome = await evaluate(_items(60), cascade, profile, sleep=reloj.sleep)

        assert outcome.exhausted is True
        assert len(outcome.unevaluated) == 60
        assert sum(reloj.esperas) < 60


class Pata:
    """Provider mínimo: ejecuta un guion de respuestas y luego contesta bien."""

    def __init__(
        self, name: str, *guion: Exception | str | None, siempre: Exception | None = None
    ) -> None:
        self.name, self.model = name, "m"
        self.guion, self.siempre = list(guion), siempre
        self.lotes: list[int] = []

    async def complete(self, *, system: str, user: str, max_tokens: int = 600,
                       json_object: bool = True) -> str:
        self.lotes.append(user.count('"titulo"'))
        paso = self.guion.pop(0) if self.guion else self.siempre
        if isinstance(paso, Exception):
            raise paso
        if paso is None and len(self.lotes) > 0 and not self.guion:
            return _veredictos(user)
        return paso  # type: ignore[return-value]


def _cascada(
    reloj: Reloj,
    *patas: Pata,
    lotes: dict[str, int] | None = None,
    ultimas: tuple[str, ...] = (),
) -> CascadeEnricher:
    return CascadeEnricher(
        patas,  # type: ignore[arg-type]
        batch_sizes={f"{n}:m": t for n, t in (lotes or {}).items()},
        last_resort={f"{n}:m" for n in ultimas},
        clock=reloj,
    )


async def _evaluar(n: int, cascade: CascadeEnricher, profile: dict, reloj: Reloj):
    return await evaluate(
        _items(n), cascade, profile, min_interval_seconds=0, sleep=reloj.sleep
    )


class TestCadaFalloTieneSuTrato:
    async def test_la_suplente_recibe_su_lote_y_no_el_de_la_titular(
        self, reloj: Reloj, profile: dict
    ) -> None:
        titular = Pata("titular", siempre=TransientProviderError("503"))
        suplente = Pata("suplente")
        cascade = _cascada(reloj, titular, suplente, lotes={"titular": 18, "suplente": 8})
        outcome = await _evaluar(20, cascade, profile, reloj)

        assert titular.lotes == [18] * 4
        assert suplente.lotes == [8, 8, 4]
        assert len(outcome.verdicts) == 20

    async def test_un_fallo_pasajero_se_repite_a_los_5_15_y_45_segundos(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a, b = Pata("a", siempre=TransientProviderError("503")), Pata("b")
        cascade = _cascada(reloj, a, b)
        await _evaluar(1, cascade, profile, reloj)

        assert reloj.esperas == [5, 15, 45]
        assert len(a.lotes) == 4
        assert cascade.seconds_until_available(a) == LEG_HOLD_SECONDS

    async def test_el_intervalo_entre_peticiones_no_se_suma_a_la_espera(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a = Pata("a", TransientProviderError("503"))
        await evaluate(
            _items(1), _cascada(reloj, a), profile,
            min_interval_seconds=4, sleep=reloj.sleep,
        )
        assert reloj.esperas == [5]

    async def test_un_timeout_aparca_la_pata_sin_repetir(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a, b = Pata("a", siempre=ProviderTimeoutError("ReadTimeout")), Pata("b")
        cascade = _cascada(reloj, a, b)
        await _evaluar(1, cascade, profile, reloj)

        assert len(a.lotes) == 1
        assert cascade.seconds_until_available(a) == LEG_HOLD_SECONDS

    @pytest.mark.parametrize(
        ("retry_after", "espera"), [(30.0, 31.0), (None, 60.0), (600.0, 601.0)]
    )
    async def test_un_429_espera_lo_que_pida(
        self, reloj: Reloj, profile: dict, retry_after: float | None, espera: float
    ) -> None:
        a = Pata("a", RateLimitError("429", retry_after=retry_after))
        outcome = await _evaluar(1, _cascada(reloj, a), profile, reloj)

        assert reloj.esperas == [espera]
        assert len(outcome.verdicts) == 1

    async def test_un_429_de_mas_de_diez_minutos_es_la_cuota_del_dia(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a, b = Pata("a", RateLimitError("429", retry_after=601)), Pata("b")
        outcome = await _evaluar(30, _cascada(reloj, a, b), profile, reloj)

        assert len(a.lotes) == 1, "fuera de todo el run"
        assert len(outcome.verdicts) == 30

    async def test_un_413_parte_el_lote_y_no_insiste_con_el_grande(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a = Pata("a", RequestTooLargeError("413"))
        outcome = await _evaluar(16, _cascada(reloj, a, lotes={"a": 8}), profile, reloj)

        assert a.lotes == [8, 4, 4, 4, 4]
        assert len(outcome.verdicts) == 16

    @pytest.mark.parametrize("vacia", [None, "", "  \n"])
    async def test_una_respuesta_vacia_es_un_fallo_de_la_pata(
        self, reloj: Reloj, profile: dict, vacia: str | None
    ) -> None:
        """Un `content` nulo levantaba un TypeError y dejaba el día sin correo."""

        class Muda(Pata):
            async def complete(self, **kwargs) -> str:  # type: ignore[override]
                self.lotes.append(1)
                return vacia  # type: ignore[return-value]

        muda, b = Muda("muda"), Pata("b")
        outcome = await _evaluar(1, _cascada(reloj, muda, b), profile, reloj)

        assert len(muda.lotes) == 4
        assert next(iter(outcome.verdicts.values())).item_id == _items(1)[0].id
        assert outcome.unevaluated == [], "que falle una pata no gasta intentos"

    async def test_un_lote_ilegible_se_repite_en_dos_mitades(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a = Pata("a", "no puedo ayudarte con eso", None)
        outcome = await _evaluar(8, _cascada(reloj, a, lotes={"a": 8}), profile, reloj)

        assert a.lotes == [8, 4, 4]
        assert len(outcome.verdicts) == 8


class TestUltimoRecurso:
    """Preguntarles cuesta más tiempo que esperar a las demás: entran las últimas."""

    async def test_no_entra_si_otra_vuelve_en_menos_de_dos_minutos(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a, local = Pata("a", RateLimitError("429", retry_after=100)), Pata("local")
        cascade = _cascada(reloj, a, local, ultimas=("local",))
        outcome = await _evaluar(1, cascade, profile, reloj)

        assert local.lotes == []
        assert reloj.esperas == [101]
        assert len(outcome.verdicts) == 1

    async def test_entra_si_las_demas_tardan_mas(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a, local = Pata("a", RateLimitError("429", retry_after=130)), Pata("local")
        cascade = _cascada(reloj, a, local, ultimas=("local",))
        await _evaluar(1, cascade, profile, reloj)

        assert len(local.lotes) == 1
        assert reloj.esperas == []

    async def test_espera_tambien_a_otra_de_ultimo_recurso_que_va_antes(
        self, reloj: Reloj, profile: dict
    ) -> None:
        a = Pata("a", siempre=ProviderError("404"))
        lenta, local = Pata("lenta", RateLimitError("429", retry_after=60)), Pata("local")
        cascade = _cascada(reloj, a, lenta, local, ultimas=("lenta", "local"))
        outcome = await _evaluar(1, cascade, profile, reloj)

        assert len(lenta.lotes) == 2
        assert local.lotes == []
        assert len(outcome.verdicts) == 1

    def test_en_gate_yaml_van_las_ultimas_gemma_y_la_local(self) -> None:
        cascade = build_gate_cascade(
            Settings(gemini_api_key="g", groq_api_key="q", ollama_url="http://o:11434")
        )
        assert cascade is not None
        ultimas = [cascade.label(p) for p in cascade.providers][2:]
        assert [label.split(":")[1][:5] for label in ultimas] == ["gemma", "qwen2"]
        assert cascade.last_resort == set(ultimas)


class TestElTopeEsDeTodoElGate:
    async def test_la_escalacion_hereda_el_tiempo_que_quede(
        self, reloj: Reloj, profile: dict
    ) -> None:
        items = _items(3)
        a = Pata("a")
        cascade = _cascada(reloj, a)
        outcome = await evaluate(
            items, cascade, profile, min_interval_seconds=0, sleep=reloj.sleep
        )
        for verdict in outcome.verdicts.values():
            verdict.encaje_perfil = 0.45
        reloj.ahora += GATE_BUDGET_SECONDS - 10
        a.siempre = TransientProviderError("503")

        outcome = await escalate_ambiguous(
            outcome, items, cascade, profile, min_interval_seconds=0, sleep=reloj.sleep
        )
        assert outcome.exhausted is True
        assert sum(reloj.esperas) <= 10
        assert len(outcome.verdicts) == 3, "se conserva el juicio del lote"

    async def test_corta_una_peticion_que_no_termina(
        self, profile: dict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Con el reloj de verdad y una décima de segundo de tope."""

        class Eterna(Pata):
            async def complete(self, **kwargs) -> str:  # type: ignore[override]
                await asyncio.sleep(30)
                return ""

        monkeypatch.setattr("grant_radar.gate.batch.GATE_BUDGET_SECONDS", 0.1)
        cascade = CascadeEnricher([Eterna("eterna")])  # type: ignore[list-item]
        outcome = await asyncio.wait_for(
            evaluate(_items(1), cascade, profile, min_interval_seconds=0), timeout=5
        )
        assert outcome.exhausted is True


class TestLaFaseDePlazosNoEspera:
    async def test_complete_pregunta_una_vez_a_cada_pata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _prohibido(_: float) -> None:
            raise AssertionError("complete() no puede esperar: plazos tiene 120 s")

        monkeypatch.setattr(asyncio, "sleep", _prohibido)
        a = Pata("a", siempre=TransientProviderError("503"))
        b = Pata("b", siempre=RateLimitError("429", retry_after=30))
        with pytest.raises(CascadeExhaustedError):
            await CascadeEnricher([a, b]).complete(system="s", user="u")  # type: ignore[list-item]
        assert (len(a.lotes), len(b.lotes)) == (1, 1)


class TestDelHttpALaExcepcion:
    @pytest.mark.parametrize(
        ("status", "tipo"),
        [
            (500, TransientProviderError), (502, TransientProviderError),
            (503, TransientProviderError), (504, TransientProviderError),
            (413, RequestTooLargeError), (404, ProviderError), (401, ProviderError),
        ],
    )
    async def test_estado(
        self, red: respx.MockRouter, status: int, tipo: type[ProviderError]
    ) -> None:
        red.post(host="x.test").respond(status, text="mal")
        with pytest.raises(ProviderError) as exc:
            await OpenAICompatProvider(
                name="x", base_url="https://x.test", api_key="k", model="m"
            ).complete(system="s", user="u")
        assert type(exc.value) is tipo

    async def test_un_429_por_tamano_es_un_413(self, red: respx.MockRouter) -> None:
        """Groq rechaza así lo que no cabe en sus tokens de salida por minuto. Si
        se leyera como un 429 se repetiría el mismo lote cada 60 s sin fin."""
        red.post(host="x.test").respond(
            429,
            json={"error": {"message": "Request too large for model `m` on output "
                            "tokens per minute (OTPM): Limit 1000, Requested 2624."}},
        )
        with pytest.raises(RequestTooLargeError):
            await OpenAICompatProvider(
                name="x", base_url="https://x.test", api_key="k", model="m"
            ).complete(system="s", user="u")

    @pytest.mark.parametrize(
        ("cabecera", "esperado"), [({"retry-after": "42"}, 42.0), ({}, None)]
    )
    async def test_retry_after(
        self, red: respx.MockRouter, cabecera: dict[str, str], esperado: float | None
    ) -> None:
        red.post(host="x.test").respond(429, headers=cabecera)
        with pytest.raises(RateLimitError) as exc:
            await OpenAICompatProvider(
                name="x", base_url="https://x.test", api_key="k", model="m"
            ).complete(system="s", user="u")
        assert exc.value.retry_after == esperado

    @pytest.mark.parametrize(
        ("fallo", "tipo"),
        [
            (httpx.ConnectError("sin ruta"), TransientProviderError),
            (httpx.RemoteProtocolError("cortado"), TransientProviderError),
            (httpx.ReadTimeout(""), ProviderTimeoutError),
        ],
    )
    async def test_red(
        self, red: respx.MockRouter, fallo: Exception, tipo: type[ProviderError]
    ) -> None:
        red.post(host="generativelanguage.googleapis.com").mock(side_effect=fallo)
        with pytest.raises(ProviderError) as exc:
            await GeminiProvider("k").complete(system="s", user="u")
        assert type(exc.value) is tipo
        assert type(fallo).__name__ in str(exc.value), "«gemini network: » no decía nada"

    @pytest.mark.parametrize(
        "cuerpo",
        [
            {"candidates": [{"finishReason": "MAX_TOKENS", "content": {}}]},
            {"candidates": [{"content": None}]},
            {"promptFeedback": {"blockReason": "OTHER"}},
        ],
    )
    async def test_un_200_de_gemini_sin_texto_no_descarta_la_pata(
        self, red: respx.MockRouter, cuerpo: dict
    ) -> None:
        red.post(host="generativelanguage.googleapis.com").respond(200, json=cuerpo)
        with pytest.raises(TransientProviderError):
            await GeminiProvider("k").complete(system="s", user="u")


    async def test_de_gemma_se_lee_la_respuesta_y_no_el_razonamiento(
        self, red: respx.MockRouter
    ) -> None:
        """Llega en partes aparte y la primera es la que piensa: leyendo solo esa,
        la pata no daba un veredicto ni cuando contestaba."""
        partes = [
            {"text": "*   Entity: Fundación", "thought": True},
            {"text": '{"veredictos": '},
            {"text": "[]}"},
        ]
        red.post(host="generativelanguage.googleapis.com").respond(
            200, json={"candidates": [{"content": {"parts": partes}}]}
        )
        texto = await GeminiProvider("k", model="gemma-4-31b-it").complete(
            system="s", user="u"
        )
        assert texto == '{"veredictos": []}'

    async def test_si_gemma_solo_razona_es_una_respuesta_vacia(
        self, red: respx.MockRouter
    ) -> None:
        red.post(host="generativelanguage.googleapis.com").respond(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": "*   Entity", "thought": True}]},
                    }
                ]
            },
        )
        gemma = GeminiProvider("k", model="gemma-4-31b-it")
        with pytest.raises(TransientProviderError):
            await CascadeEnricher([gemma]).attempt(gemma, system="s", user="u")


class TestGateYaml:
    async def test_las_opciones_de_la_pata_llegan_a_la_peticion(
        self, red: respx.MockRouter
    ) -> None:
        ruta = red.post(host="api.groq.com").respond(
            200, json={"choices": [{"message": {"content": "{}"}}]}
        )
        cascade = build_gate_cascade(
            Settings(groq_api_key="q"),
            config={
                "cascade": [
                    {
                        "provider": "groq", "model": "m", "timeout": 90,
                        "extra_body": {"reasoning_effort": "low"},
                        "reasoning_reserve": 700,
                    }
                ]
            },
        )
        assert cascade is not None
        await cascade.complete(system="s", user="u", max_tokens=1000)

        peticion = ruta.calls.last.request
        cuerpo = json.loads(peticion.content)
        assert cuerpo["reasoning_effort"] == "low"
        assert cuerpo["max_tokens"] == 1700
        assert peticion.extensions["timeout"]["read"] == 90

    async def test_en_las_de_gemini_van_a_generation_config(
        self, red: respx.MockRouter
    ) -> None:
        ruta = red.post(host="generativelanguage.googleapis.com").respond(
            200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}
        )
        pensar = {"thinkingConfig": {"thinkingLevel": "minimal"}}
        cascade = build_gate_cascade(
            Settings(gemini_api_key="g"),
            config={
                "cascade": [{"provider": "gemini", "model": "m", "extra_body": pensar}]
            },
        )
        assert cascade is not None
        await cascade.complete(system="s", user="u", max_tokens=1000)

        generacion = json.loads(ruta.calls.last.request.content)["generationConfig"]
        assert generacion["thinkingConfig"] == {"thinkingLevel": "minimal"}
        assert generacion["maxOutputTokens"] == 1000


class TestLaClaveDeGemini:
    @pytest.fixture
    def logging_intacto(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """`setup_logging` toca estado global; esto lo deja como estaba."""
        monkeypatch.setattr(structlog, "configure", lambda **_: None)
        raiz, httpx_log = logging.getLogger(), logging.getLogger("httpx")
        antes = (raiz.handlers[:], raiz.level, httpx_log.level)
        yield
        for handler in raiz.handlers:
            if handler not in antes[0]:
                handler.close()
        raiz.handlers[:], nivel_raiz, nivel_httpx = antes
        raiz.setLevel(nivel_raiz)
        httpx_log.setLevel(nivel_httpx)

    @pytest.mark.usefixtures("logging_intacto")
    async def test_no_aparece_en_el_log(
        self, red: respx.MockRouter, reloj: Reloj, profile: dict, tmp_path: Path
    ) -> None:
        fichero = tmp_path / "app.log"
        setup_logging("INFO", fichero)
        assert logging.getLogger("httpx").level == logging.WARNING
        # Con httpx hablando otra vez, para que lo que se compruebe sea que la
        # clave no está en la URL, y no solo que nadie la apunta.
        logging.getLogger("httpx").setLevel(logging.INFO)

        flash = Api(reloj, lambda n: _503(n) if n == 1 else httpx.ConnectError("x") if n == 2 else None)
        cascade = _montar(
            red, reloj, flash=flash, groq=Groq(reloj),
            gemma=Api(reloj, _503), local=Api(reloj, _404),
        )
        with structlog.testing.capture_logs() as eventos:
            outcome = await evaluate(_items(20), cascade, profile, sleep=reloj.sleep)

        escrito = fichero.read_text(encoding="utf-8")
        assert ":generateContent" in escrito, "si httpx no escribe, el test no prueba nada"
        assert CLAVE_GEMINI not in escrito
        assert CLAVE_GEMINI not in repr(eventos) + repr(outcome.errors)
        enviada = red.calls[0].request
        assert enviada.headers["x-goog-api-key"] == CLAVE_GEMINI
        assert CLAVE_GEMINI not in str(enviada.url)
