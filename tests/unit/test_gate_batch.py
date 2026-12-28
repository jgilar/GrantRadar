"""Tests del gate en lotes con providers stub (sin red).

Lo que se fija aquí es el contrato de robustez, que es donde falló la fase 1:
un fallo total tiene que ser ruidoso, y nada puede desaparecer en silencio
entre el descubrimiento y el correo.
"""

from __future__ import annotations

import json

import pytest
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.enrichment.base import (
    CascadeExhaustedError,
    ProviderError,
    RateLimitError,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate.batch import (
    escalate_ambiguous,
    evaluate,
    is_ambiguous,
    item_from_opportunity,
)
from grant_radar.gate.prompt import GateItem, extract_verdict_dicts
from grant_radar.gate.schema import (
    NOTIFIABLE_CRITERIA,
    GateVerdict,
    failed_criteria,
    is_notifiable,
    select_hints,
)


@pytest.fixture
def profile() -> dict:
    return {
        "ong": {"name": "Entidad de prueba"},
        "themes": ["discapacidad", "inclusión social"],
        "eligible_entity_types": ["fundación"],
        "territory": {"comunidades_autonomas": ["castilla-la mancha"], "provincias": []},
        "amounts": {"min_eur": 1000, "max_eur": 100000},
    }


def _items(n: int) -> list[GateItem]:
    return [
        GateItem(id=f"fp{i}", titulo=f"Convocatoria {i}", url=f"https://x.es/{i}")
        for i in range(n)
    ]


def _verdict_payload(item_id: str, **overrides) -> dict:
    payload = {
        "id": item_id,
        "tipo_pagina": "convocatoria_abierta",
        "elegible_entidades_sin_animo_lucro": True,
        "territorio_aplica": True,
        "plazo_vigente": True,
        "encaje_perfil": 0.9,
        "titulo_limpio": f"Título limpio {item_id}",
        "deadline_iso": "2026-12-31",
        "resumen_1_linea": "Resumen",
    }
    payload.update(overrides)
    return payload


class StubProvider:
    """Responde a todos los ids que recibe, salvo que se le indique otra cosa."""

    def __init__(
        self,
        name: str = "stub",
        model: str = "stub-1",
        *,
        raise_error: Exception | None = None,
        omit_ids: set[str] | None = None,
        raw_override: str | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.raise_error = raise_error
        self.omit_ids = omit_ids or set()
        self.raw_override = raw_override
        self.calls: list[int] = []

    async def complete(self, *, system: str, user: str, max_tokens: int = 600,
                       json_object: bool = True) -> str:
        if self.raise_error is not None:
            raise self.raise_error
        # El prompt de lote lleva un array; el de escalación, un objeto suelto.
        opener = "[" if "[" in user else "{"
        payload = json.loads(user[user.index(opener) :])
        if isinstance(payload, dict):
            payload = [payload]
        ids = [p["id"] for p in payload]
        self.calls.append(len(ids))
        if self.raw_override is not None:
            return self.raw_override
        verdicts = [_verdict_payload(i) for i in ids if i not in self.omit_ids]
        return json.dumps({"veredictos": verdicts}, ensure_ascii=False)


def _cascade(*providers, batch_sizes=None) -> CascadeEnricher:
    sizes = batch_sizes or {
        CascadeEnricher.label(p): 5 for p in providers
    }
    return CascadeEnricher(list(providers), batch_sizes=sizes, rate_limit_cooldown_seconds=60)


class TestBatching:
    async def test_splits_by_leg_batch_size(self, profile: dict) -> None:
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 5})
        outcome = await evaluate(_items(12), cascade, profile, min_interval_seconds=0)

        assert len(outcome.verdicts) == 12
        assert stub.calls == [5, 5, 2]
        assert outcome.requests == 3
        assert not outcome.exhausted

    async def test_never_one_request_per_item(self, profile: dict) -> None:
        """La regla que motiva todo el diseño: 18 items no son 18 requests."""
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 18})
        outcome = await evaluate(_items(18), cascade, profile, min_interval_seconds=0)
        assert outcome.requests == 1

    async def test_empty_input_costs_nothing(self, profile: dict) -> None:
        stub = StubProvider()
        outcome = await evaluate([], _cascade(stub), profile, min_interval_seconds=0)
        assert outcome.requests == 0
        assert outcome.verdicts == {}


class TestFailureIsLoud:
    async def test_exhausted_cascade_marks_everything_unevaluated(
        self, profile: dict
    ) -> None:
        dead = StubProvider(raise_error=ProviderError("500"))
        cascade = _cascade(dead)
        outcome = await evaluate(_items(6), cascade, profile, min_interval_seconds=0)

        assert outcome.exhausted is True
        assert len(outcome.unevaluated) == 6
        assert outcome.verdicts == {}
        assert outcome.errors

    async def test_cascade_complete_raises_instead_of_degrading(self) -> None:
        """`complete()` NO devuelve vacío: el silencio del sembrado no se repite."""
        dead = StubProvider(raise_error=ProviderError("500"))
        cascade = _cascade(dead)
        with pytest.raises(CascadeExhaustedError):
            await cascade.complete(system="s", user="u")

    async def test_falls_back_to_next_leg_on_rate_limit(self, profile: dict) -> None:
        limited = StubProvider("primaria", "m1", raise_error=RateLimitError("429"))
        healthy = StubProvider("colchon", "m2")
        cascade = _cascade(
            limited,
            healthy,
            batch_sizes={
                CascadeEnricher.label(limited): 10,
                CascadeEnricher.label(healthy): 4,
            },
        )
        outcome = await evaluate(_items(4), cascade, profile, min_interval_seconds=0)

        assert len(outcome.verdicts) == 4
        assert all(v.modelo == "m2" for v in outcome.verdicts.values())

    async def test_unparseable_response_retries_then_gives_up(
        self, profile: dict
    ) -> None:
        garbage = StubProvider(raw_override="lo siento, no puedo ayudarte con eso")
        cascade = _cascade(garbage, batch_sizes={CascadeEnricher.label(garbage): 4})
        outcome = await evaluate(_items(4), cascade, profile, min_interval_seconds=0)

        assert outcome.verdicts == {}
        # Nada se pierde: lo no evaluado se declara.
        assert sorted(outcome.unevaluated) == ["fp0", "fp1", "fp2", "fp3"]

    async def test_missing_ids_are_retried(self, profile: dict) -> None:
        stub = StubProvider(omit_ids={"fp2"})
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 4})
        outcome = await evaluate(_items(4), cascade, profile, min_interval_seconds=0)

        assert len(outcome.verdicts) == 3
        assert outcome.unevaluated == ["fp2"]
        assert outcome.requests > 1, "el id que faltaba se reintenta"


class TestResponseParsing:
    def test_accepts_wrapped_object(self) -> None:
        raw = json.dumps({"veredictos": [_verdict_payload("a")]})
        assert len(extract_verdict_dicts(raw)) == 1

    def test_accepts_bare_array(self) -> None:
        raw = json.dumps([_verdict_payload("a"), _verdict_payload("b")])
        assert len(extract_verdict_dicts(raw)) == 2

    def test_accepts_markdown_fence(self) -> None:
        raw = "```json\n" + json.dumps({"veredictos": [_verdict_payload("a")]}) + "\n```"
        assert len(extract_verdict_dicts(raw)) == 1

    def test_rescues_json_after_reasoning_prose(self) -> None:
        """Gemma ignora el modo JSON y antepone su razonamiento."""
        raw = (
            "Vamos a analizarlo paso a paso. El item parece una noticia...\n"
            + json.dumps({"veredictos": [_verdict_payload("a")]})
        )
        assert len(extract_verdict_dicts(raw)) == 1

    def test_rejects_pure_prose(self) -> None:
        with pytest.raises(ValueError):
            extract_verdict_dicts("no hay ningún JSON por aquí")


class TestNotificationRules:
    def _verdict(self, **kw) -> GateVerdict:
        base = dict(
            item_id="x",
            tipo_pagina="convocatoria_abierta",
            elegible_entidades_sin_animo_lucro=True,
            territorio_aplica=True,
            plazo_vigente=True,
            encaje_perfil=0.8,
            titulo_limpio="t",
            deadline_iso=None,
            resumen_1_linea="r",
        )
        base.update(kw)
        return GateVerdict(**base)

    def test_all_four_conditions_required(self) -> None:
        assert is_notifiable(self._verdict())
        assert not is_notifiable(self._verdict(tipo_pagina="noticia"))
        assert not is_notifiable(
            self._verdict(elegible_entidades_sin_animo_lucro=False)
        )
        assert not is_notifiable(self._verdict(territorio_aplica=False))
        assert not is_notifiable(self._verdict(plazo_vigente=False))

    def test_encaje_bajo_no_se_notifica(self) -> None:
        """Los cuatro booleanos los aprueba cualquier convenio bien redactado;
        sin umbral se colaban avisos con encaje 0."""
        assert not is_notifiable(self._verdict(encaje_perfil=0.0))
        assert not is_notifiable(self._verdict(encaje_perfil=0.1))
        assert is_notifiable(self._verdict(encaje_perfil=0.3))

    def test_umbral_configurable(self) -> None:
        flojo = self._verdict(encaje_perfil=0.35)
        assert is_notifiable(flojo, min_encaje=0.3)
        assert not is_notifiable(flojo, min_encaje=0.5)

    def test_hints_are_news_capped_and_sorted(self) -> None:
        verdicts = [
            self._verdict(item_id=f"n{i}", tipo_pagina="noticia", encaje_perfil=i / 10)
            for i in range(8)
        ]
        hints = select_hints(verdicts)
        assert len(hints) == 5
        assert hints[0].encaje_perfil > hints[-1].encaje_perfil

    def test_portals_are_neither_notifiable_nor_hints(self) -> None:
        portal = self._verdict(tipo_pagina="portal")
        assert not is_notifiable(portal)
        assert select_hints([portal]) == []

    def test_criterios_fallidos_nombra_cada_uno(self) -> None:
        assert failed_criteria(self._verdict()) == []
        assert failed_criteria(self._verdict(tipo_pagina="portal")) == ["tipo_pagina"]
        assert failed_criteria(
            self._verdict(elegible_entidades_sin_animo_lucro=False)
        ) == ["elegibilidad"]
        assert failed_criteria(self._verdict(territorio_aplica=False)) == ["territorio"]
        assert failed_criteria(self._verdict(plazo_vigente=False)) == ["plazo_vigente"]
        assert failed_criteria(self._verdict(encaje_perfil=0.0)) == ["encaje"]
        assert set(NOTIFIABLE_CRITERIA) == set(
            failed_criteria(
                self._verdict(
                    tipo_pagina="otro",
                    elegible_entidades_sin_animo_lucro=False,
                    territorio_aplica=False,
                    plazo_vigente=False,
                    encaje_perfil=0.0,
                )
            )
        )

    def test_criterios_fallidos_no_puede_divergir_de_is_notifiable(self) -> None:
        """`failed_criteria` se usa para auditar por qué NO se notificó algo.
        Si las dos reglas se separan, la auditoría culpa al criterio equivocado,
        así que se barren las 48 combinaciones y se exige que coincidan."""
        for tipo in ("convocatoria_abierta", "noticia", "portal"):
            for elegible in (True, False):
                for territorio in (True, False):
                    for plazo in (True, False):
                        for encaje in (0.0, 0.29, 0.3, 0.9):
                            v = self._verdict(
                                tipo_pagina=tipo,
                                elegible_entidades_sin_animo_lucro=elegible,
                                territorio_aplica=territorio,
                                plazo_vigente=plazo,
                                encaje_perfil=encaje,
                            )
                            assert is_notifiable(v) == (not failed_criteria(v))


class TestEscalation:
    def _verdict(self, **kw) -> GateVerdict:
        base = dict(
            item_id="fp0",
            tipo_pagina="convocatoria_abierta",
            elegible_entidades_sin_animo_lucro=True,
            territorio_aplica=True,
            plazo_vigente=True,
            encaje_perfil=0.9,
            titulo_limpio="t",
            deadline_iso=None,
            resumen_1_linea="r",
        )
        base.update(kw)
        return GateVerdict(**base)

    def test_borderline_fit_is_ambiguous(self) -> None:
        assert is_ambiguous(self._verdict(encaje_perfil=0.45))
        assert not is_ambiguous(self._verdict(encaje_perfil=0.95))
        assert not is_ambiguous(self._verdict(encaje_perfil=0.1))

    def test_eligibility_is_the_subtle_call(self) -> None:
        assert is_ambiguous(self._verdict(elegible_entidades_sin_animo_lucro=False))

    def test_non_convocatorias_are_not_escalated(self) -> None:
        assert not is_ambiguous(self._verdict(tipo_pagina="noticia", encaje_perfil=0.45))

    async def test_escalation_overwrites_the_batch_verdict(self, profile: dict) -> None:
        items = _items(1)
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 5})

        outcome = await evaluate(items, cascade, profile, min_interval_seconds=0)
        outcome.verdicts["fp0"] = self._verdict(encaje_perfil=0.45)
        before = outcome.requests

        outcome = await escalate_ambiguous(
            outcome, items, cascade, profile, min_interval_seconds=0
        )
        assert outcome.requests == before + 1
        assert outcome.verdicts["fp0"].encaje_perfil == 0.9

    async def test_escalation_failure_keeps_the_batch_verdict(
        self, profile: dict
    ) -> None:
        """Degradar al juicio grueso es aceptable; perder el item no lo sería."""
        items = _items(1)
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 5})
        outcome = await evaluate(items, cascade, profile, min_interval_seconds=0)
        outcome.verdicts["fp0"] = self._verdict(encaje_perfil=0.45)

        dead = StubProvider(raise_error=ProviderError("500"))
        broken = _cascade(dead)
        outcome = await escalate_ambiguous(
            outcome, items, broken, profile, min_interval_seconds=0
        )
        assert outcome.verdicts["fp0"].encaje_perfil == 0.45


class TestEscalationTruncation:
    """El run de transición al search diario.

    Pasar el search a diario reparte el volumen y hace que el tope de 20 deje
    de morder — esa es la ventaja del cambio, porque la escalación es donde se
    juzgan los ambiguos y ahí vive el falso negativo caro. Pero el PRIMER run
    después del cambio se encuentra el volumen acumulado y SÍ trunca. Lo que se
    fija aquí es que esa transición degrada de forma legible: nada se pierde y
    el recorte se oye.
    """

    def _ambiguo(self, item_id: str) -> GateVerdict:
        return GateVerdict(
            item_id=item_id,
            tipo_pagina="convocatoria_abierta",
            elegible_entidades_sin_animo_lucro=True,
            territorio_aplica=True,
            plazo_vigente=True,
            encaje_perfil=0.45,          # dentro de AMBIGUOUS_FIT_RANGE
            titulo_limpio="t",
            deadline_iso=None,
            resumen_1_linea="r",
        )

    async def test_el_recorte_no_es_mudo_ni_pierde_items(self, profile: dict) -> None:
        items = _items(25)
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 18})
        outcome = await evaluate(items, cascade, profile, min_interval_seconds=0)
        for item in items:
            outcome.verdicts[item.id] = self._ambiguo(item.id)

        with structlog.testing.capture_logs() as logs:
            outcome = await escalate_ambiguous(
                outcome, items, cascade, profile,
                max_items=20, min_interval_seconds=0,
            )

        truncado = [e for e in logs if e["event"] == "gate.escalate.truncado"]
        assert len(truncado) == 1, "el recorte por presupuesto tiene que verse"
        assert truncado[0]["log_level"] == "warning"
        assert truncado[0] | {
            "ambiguos": 25, "escalados": 20, "sin_escalar": 5, "tope": 20
        } == truncado[0]

        # Los 5 que no se escalan conservan el veredicto grueso del lote: se
        # quedan sin juicio fino, no fuera del sistema.
        assert len(outcome.verdicts) == 25

    async def test_sin_truncar_no_avisa(self, profile: dict) -> None:
        """El volumen de un run diario (~59 candidatos, ~9 ambiguos) cabe en el
        tope. Si esto empezara a avisar todos los días, es que el reparto no
        está funcionando."""
        items = _items(9)
        stub = StubProvider()
        cascade = _cascade(stub, batch_sizes={CascadeEnricher.label(stub): 18})
        outcome = await evaluate(items, cascade, profile, min_interval_seconds=0)
        for item in items:
            outcome.verdicts[item.id] = self._ambiguo(item.id)

        with structlog.testing.capture_logs() as logs:
            await escalate_ambiguous(
                outcome, items, cascade, profile,
                max_items=20, min_interval_seconds=0,
            )

        assert not [e for e in logs if e["event"] == "gate.escalate.truncado"]


class TestTruncationSalvage:
    """Con modelos free el corte por maxOutputTokens ocurre. Un lote de 18 que
    se corta en el 15 no puede perderse entero: cuesta otra request de una
    cuota escasa."""

    def test_recovers_complete_objects_from_truncated_array(self) -> None:
        completos = [_verdict_payload(f"fp{i}") for i in range(3)]
        truncado = (
            '{"veredictos": ['
            + ", ".join(json.dumps(v, ensure_ascii=False) for v in completos)
            + ', {"id": "fp3", "tipo_pagina": "convocatoria_ab'
        )
        rescatados = extract_verdict_dicts(truncado)
        assert [r["id"] for r in rescatados] == ["fp0", "fp1", "fp2"]

    def test_salvage_ignores_braces_inside_strings(self) -> None:
        v = _verdict_payload("fp0", resumen_1_linea='Ayudas del tipo {"especial"} 2026')
        truncado = '{"veredictos": [' + json.dumps(v, ensure_ascii=False) + ', {"id": "fp1"'
        rescatados = extract_verdict_dicts(truncado)
        assert len(rescatados) == 1
        assert rescatados[0]["resumen_1_linea"] == 'Ayudas del tipo {"especial"} 2026'

    def test_still_raises_when_nothing_is_salvageable(self) -> None:
        with pytest.raises(ValueError):
            extract_verdict_dicts('{"veredictos": [{"tipo_pagina": "conv')

    def test_budget_scales_with_batch_size(self) -> None:
        from grant_radar.gate.prompt import max_tokens_for

        assert max_tokens_for(_items(18)) >= 18 * 250


class TestPlazoQueViajaAlGate:
    """Qué plazos ve el gate y cuáles no.

    La regla del prompt es «sin información de plazo, `plazo_vigente: true`»,
    así que darle una fecha solo puede hacer que CIERRE convocatorias. Cerrarlas
    con una fecha que hemos calculado nosotros es la forma más silenciosa de
    perder una viva, y por eso `derivado` y `llm` se quedan fuera.
    """

    @staticmethod
    def _opp(origen: str, confianza: float | None) -> Opportunity:
        from datetime import UTC, date, datetime

        return Opportunity(
            fingerprint="fp1",
            source="bdns",
            url="https://example.org/c/1",
            title="Ayudas",
            detected_at=datetime(2026, 8, 10, tzinfo=UTC),
            deadline=date(2026, 9, 30),
            deadline_origin=origen,  # type: ignore[arg-type]
            deadline_confidence=confianza,
        )

    @pytest.mark.parametrize("origen", ["humano", "registro", "texto"])
    def test_los_fiables_viajan(self, origen: str) -> None:
        item = item_from_opportunity(self._opp(origen, 0.95))
        assert item.plazo == "2026-09-30"

    @pytest.mark.parametrize("origen", ["derivado", "llm"])
    def test_los_deducidos_no_viajan(self, origen: str) -> None:
        assert item_from_opportunity(self._opp(origen, 0.95)).plazo is None

    def test_la_confianza_baja_tampoco_viaja(self) -> None:
        assert item_from_opportunity(self._opp("texto", 0.5)).plazo is None

    def test_sin_plazo_no_inventa(self) -> None:
        opp = self._opp("registro", 1.0)
        opp.deadline = None
        assert item_from_opportunity(opp).plazo is None
