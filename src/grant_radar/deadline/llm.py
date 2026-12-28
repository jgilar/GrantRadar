"""Respaldo LLM para el plazo, cuando el catálogo de regex no ve nada.

**El modelo localiza, no afirma.** Devuelve la cita literal del párrafo donde
está el plazo; la fecha la sigue calculando `deadline.rules` sobre esa cita. El
valor de `fecha_limite` que manda el modelo se descarta SIEMPRE — se pide solo
para forzarle a comprometerse y para poder medir su acierto en los logs.

La consecuencia es la garantía que sostiene todo el módulo: no existe camino
desde la respuesta del modelo hasta `ResolvedDeadline.fecha`, así que una fecha
inventada no puede llegar al correo. Si alguna vez hace falta relajar algo, se
relaja el catálogo de `rules`, nunca esta regla.

Esto no vuelve inútil al modelo: `rules` barre 20.000 caracteres a ciegas y por
eso necesita guardas conservadoras; el modelo acota el barrido al párrafo
correcto, donde ya no hay ambigüedad sobre CUÁL de las fechas del documento es
el plazo. El modelo aporta cobertura; el regex, precisión.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Final

import structlog

from grant_radar.deadline import rules
from grant_radar.deadline.model import (
    MAX_LLM_CONFIDENCE,
    UNKNOWN,
    ResolvedDeadline,
)
from grant_radar.enrichment.base import CascadeExhaustedError
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate.prompt import extract_json_object

log = structlog.get_logger(__name__)

# Un extracto, no el PDF entero: ~700 tokens por item, compatible con los 12K
# TPM de la pata de Groq y con no gastar cuota en las 40 páginas de anexos.
MAX_EXCERPT_CHARS: Final[int] = 2400
EXCERPT_WINDOW: Final[int] = 600
MAX_EXCERPT_ANCHORS: Final[int] = 3
HEAD_FALLBACK_CHARS: Final[int] = 1200

DEADLINE_MAX_TOKENS: Final[int] = 220

# Longitud mínima de la cita. Una de 8 caracteres («el plazo») está anclada en
# el texto y no dice nada: pasaría G1 sin aportar contexto verificable.
MIN_EVIDENCE_CHARS: Final[int] = 40
MAX_EVIDENCE_CHARS: Final[int] = 200

# Ventana de plausibilidad (G4). Un plazo de 2019 o de dentro de tres años es
# un error de lectura, no un plazo.
PAST_LIMIT_DAYS: Final[int] = 365
FUTURE_LIMIT_DAYS: Final[int] = 730

_EXCERPT_ANCHORS_RE = re.compile(
    r"plazo|presentaci[óo]n\s+de\s+(?:las\s+)?solicitudes|fecha\s+l[íi]mite"
    r"|finaliz|[úu]ltimo\s+d[íi]a",
    re.IGNORECASE,
)

_EVIDENCE_KEYWORDS_RE = re.compile(
    r"plazo|solicitud|present|fecha\s+l[íi]mite|finaliz|hasta|[úu]ltimo\s+d[íi]a",
    re.IGNORECASE,
)


def build_excerpt(text: str, *, max_chars: int = MAX_EXCERPT_CHARS) -> str:
    """Recorta el texto a los párrafos donde puede estar el plazo."""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text.strip()

    spans: list[tuple[int, int]] = []
    for match in _EXCERPT_ANCHORS_RE.finditer(text):
        start = max(0, match.start() - EXCERPT_WINDOW // 2)
        end = min(len(text), match.end() + EXCERPT_WINDOW)
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
            continue
        spans.append((start, end))
        if len(spans) >= MAX_EXCERPT_ANCHORS:
            break

    if not spans:
        return text[:HEAD_FALLBACK_CHARS].strip()

    excerpt = " […] ".join(text[start:end] for start, end in spans)
    return excerpt[:max_chars].strip()


SYSTEM_PROMPT: Final[str] = """Eres un extractor de plazos de convocatorias de \
subvención españolas. Recibes un fragmento del texto de unas bases y tienes que \
localizar DÓNDE se dice hasta cuándo se pueden presentar solicitudes.

Tu respuesta principal es `evidencia`: la cita LITERAL y CONTIGUA del fragmento \
donde se indica ese plazo, copiada carácter a carácter, de 40 a 200 caracteres. \
No la reescribas, no la resumas y no la juntes de trozos separados.

No confundas el plazo de presentación con otras fechas del documento:
- la fecha de la resolución o de su publicación en el boletín NO es el plazo;
- el periodo de ejecución del proyecto o de justificación del gasto TAMPOCO.

Si el fragmento no dice hasta cuándo se presentan solicitudes, responde \
`{"modo": "ninguna", "evidencia": "", "fecha_limite": null, "plazo_relativo": null}`. \
No inventes: quedarse sin fecha es correcto y preferible a acertar por azar.

FORMATO DE SALIDA
Devuelve SOLO un objeto JSON, sin markdown ni comentarios:
{"modo": "explicita | relativa | ninguna",
 "evidencia": "<cita literal del fragmento>",
 "fecha_limite": "YYYY-MM-DD o null",
 "plazo_relativo": {"cantidad": 15, "unidad": "dias_habiles | dias_naturales | meses"} o null}"""


def build_user_prompt(
    *, titulo: str, excerpt: str, fecha_base: date | None
) -> str:
    lines = [f"Convocatoria: {titulo}"]
    if fecha_base is not None:
        lines.append(f"Fecha de publicación conocida: {fecha_base.isoformat()}")
    lines.append("Fragmento de las bases:")
    lines.append(excerpt)
    return "\n".join(lines)


def _as_dict(payload: dict[str, Any] | list[Any]) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return payload
    for entry in payload:
        if isinstance(entry, dict):
            return entry
    return None


def _evidence_is_anchored(evidencia: str, excerpt: str) -> bool:
    """G1: la cita tiene que existir tal cual en el fragmento que se mandó.

    Se compara normalizado porque los modelos reescriben espacios y tildes al
    copiar; en crudo se rechazaría todo, incluida una cita honesta.
    """
    if len(evidencia) < MIN_EVIDENCE_CHARS:
        return False
    if not _EVIDENCE_KEYWORDS_RE.search(evidencia):
        return False
    return rules.normalize(evidencia) in rules.normalize(excerpt)


def _declared_relative(payload: dict[str, Any]) -> tuple[int, str] | None:
    relative = payload.get("plazo_relativo")
    if not isinstance(relative, dict):
        return None
    try:
        cantidad = int(relative.get("cantidad"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    unidad = str(relative.get("unidad") or "").strip().lower()
    if unidad not in ("dias_habiles", "dias_naturales", "meses"):
        return None
    return cantidad, unidad


def parse_response(
    raw: str,
    *,
    excerpt: str,
    base: date | None,
    today: date,
    base_estimada: bool = False,
    base_label: str = "la detección",
    base_display: date | None = None,
) -> ResolvedDeadline:
    """Convierte la respuesta del modelo en un plazo, o en nada.

    Aplica las seis guardas en orden. Cualquier fallo devuelve `UNKNOWN`: no
    hay confianza degradada ni «casi», porque un «casi» acabaría ordenando el
    correo por una fecha que nadie ha verificado.
    """
    try:
        payload = _as_dict(extract_json_object(raw))
    except ValueError:
        log.warning("deadline.llm.sin_json", raw=(raw or "")[:200])
        return UNKNOWN
    if payload is None:
        return UNKNOWN

    modo = str(payload.get("modo") or "").strip().lower()
    evidencia = str(payload.get("evidencia") or "").strip()
    if modo == "ninguna" or not evidencia:
        return UNKNOWN

    # G1 — anclaje literal en el fragmento enviado.
    if not _evidence_is_anchored(evidencia, excerpt):
        log.info("deadline.llm.evidencia_no_anclada", evidencia=evidencia[:120])
        return UNKNOWN

    # G2 — re-derivación determinista sobre la cita. La fecha del modelo ni se
    # mira: si `rules` no ve un plazo aquí, el modelo señaló el sitio
    # equivocado. Las guardas negativas del catálogo se heredan gratis.
    rederived = rules.extract_deadline_from_text(
        evidencia,
        today=today,
        base_date=base,
        # Con base estimada la fecha sale con la penalización de `rules`
        # (`_ESTIMATED_BASE_FACTOR`, 0.6). Es el mecanismo que permite aceptar
        # un plazo relativo sin conocer la publicación exacta en vez de tirarlo:
        # baja la confianza, el origen sigue siendo `llm` —el rango más bajo—, y
        # el correo lo enseña como «sin confirmar» junto a su cita.
        base_is_estimated=base_estimada,
        # La base viaja con su etiqueta y su fecha visible: `base` es el ancla
        # (día 0) y con `fechaInicioSolicitud` ese ancla es una víspera que no
        # se publica en ninguna parte. Lo que se enseña tiene que ser la fecha
        # que la fuente publicó de verdad.
        base_label=base_label,
        base_display=base_display,
        window=len(evidencia) + 1,
    )
    if not rederived.is_known or rederived.fecha is None:
        log.info("deadline.llm.evidencia_no_parseable", evidencia=evidencia[:120])
        return UNKNOWN

    # G3 — si el modelo declaró un plazo relativo, tiene que coincidir con lo
    # que `rules` lee en la propia cita. Si no cuadra, ha malinterpretado su
    # propio texto y tampoco se puede fiar uno de dónde lo ha localizado.
    declared = _declared_relative(payload)
    if declared is not None and rederived.origen == "derivado":
        cantidad, unidad = declared
        terms = rules.find_relative_terms(evidencia, window=len(evidencia) + 1)
        if not any(t.cantidad == cantidad and t.unidad == unidad for t in terms):
            log.info(
                "deadline.llm.relativo_no_verificado",
                declarado=f"{cantidad} {unidad}",
                evidencia=evidencia[:120],
            )
            return UNKNOWN

    fecha = rederived.fecha

    # G4 — ventana de plausibilidad.
    if not (
        today - timedelta(days=PAST_LIMIT_DAYS)
        <= fecha
        <= today + timedelta(days=FUTURE_LIMIT_DAYS)
    ):
        log.info("deadline.llm.fecha_implausible", fecha=fecha.isoformat())
        return UNKNOWN

    # G5 — coherencia con la apertura. Un plazo que cierra antes de abrirse es
    # un error de parseo, no un plazo.
    if base is not None and fecha < base:
        log.info(
            "deadline.llm.anterior_a_la_base",
            fecha=fecha.isoformat(),
            base=base.isoformat(),
        )
        return UNKNOWN

    # G6 — techo de confianza. Aunque lo pase todo, el origen sigue siendo el
    # más bajo de la escala: cualquier registro o fecha leída del texto lo pisa,
    # no viaja al gate, y el correo lo enseña como «sin confirmar» con la cita.
    return ResolvedDeadline(
        fecha=fecha,
        origen="llm",
        confianza=min(rederived.confianza, MAX_LLM_CONFIDENCE),
        evidencia=evidencia[:MAX_EVIDENCE_CHARS],
        # La re-derivación de G2 es la que sabe si la fecha salió de un plazo
        # relativo contado desde la base o de una fecha escrita en la cita, y
        # con ella si esa base era firme o estimada. Las dos se copian de ahí:
        # aquí no se sabe, y darlas por buenas sería inventárselas.
        calculada=rederived.calculada,
        base_estimada=rederived.base_estimada,
    )


async def ask_deadline(
    cascade: CascadeEnricher,
    *,
    titulo: str,
    texto: str,
    fecha_base: date | None,
    today: date,
    base_estimada: bool = False,
    base_label: str = "la detección",
    base_display: date | None = None,
) -> ResolvedDeadline:
    """Una llamada de la cascada gratuita. Nunca levanta.

    El plazo es un dato de conveniencia: si el modelo no está disponible, la
    convocatoria se sigue notificando sin fecha (en su bloque «sin confirmar»).
    Tumbar el run por esto sería desproporcionado.

    `fecha_base` puede ser estimada, y entonces `base_estimada` lo dice. Pasarla
    igualmente es lo que hace útil a esta vía: sin base, la re-derivación de G2
    devuelve `UNKNOWN` para CUALQUIER plazo relativo, que es justo la familia
    mayoritaria en lo autonómico («quince días hábiles a contar desde el día
    siguiente al de la publicación en el DOCM») y la razón por la que existe
    este módulo.
    """
    excerpt = build_excerpt(texto)
    if not excerpt:
        return UNKNOWN

    try:
        raw, provider = await cascade.complete(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(
                titulo=titulo, excerpt=excerpt, fecha_base=fecha_base
            ),
            max_tokens=DEADLINE_MAX_TOKENS,
        )
    except CascadeExhaustedError as exc:
        log.warning("deadline.llm.cascada_agotada", error=str(exc))
        return UNKNOWN

    resolved = parse_response(
        raw,
        excerpt=excerpt,
        base=fecha_base,
        today=today,
        base_estimada=base_estimada,
        base_label=base_label,
        base_display=base_display,
    )
    log.info(
        "deadline.llm.done",
        modelo=getattr(provider, "model", None),
        resuelto=resolved.is_known,
        fecha=resolved.fecha.isoformat() if resolved.fecha else None,
    )
    return resolved


# --- La casilla de plazo del registro, cuando las reglas no la entienden ----

REGISTRY_SYSTEM_PROMPT: Final[str] = """Lees la casilla de plazo del registro \
español de subvenciones (BDNS). La rellena una persona a mano y trae erratas y \
formas raras. Di qué plazo expresa para PRESENTAR SOLICITUDES.

- `cantidad` y `unidad`: las que están escritas. «días» sin más es `dias_habiles`.
- `desde_publicacion`: true solo si se cuenta desde la publicación (o desde el \
día siguiente). Si se cuenta desde otra cosa, o no se dice, false.
- Si no hay un plazo así («hasta agotar el crédito», «sin plazo», una fecha \
suelta, el plazo para justificar), `cantidad` es null.

Devuelve SOLO un objeto JSON:
{"cantidad": 15, "unidad": "dias_habiles | dias_naturales | meses", "desde_publicacion": true}"""


async def read_registry_term(
    cascade: CascadeEnricher, *, inicio: str, fin: str
) -> str | None:
    """El plazo del registro, reescrito como lo entienden las reglas. O nada.

    El modelo pone la lectura y el texto pone el dato: la duración tiene que estar
    escrita en la casilla, con su unidad. La cuenta la sigue haciendo `rules`.
    """
    amounts = rules.find_amounts(fin)
    if not amounts:
        return None
    try:
        raw, _ = await cascade.complete(
            system=REGISTRY_SYSTEM_PROMPT,
            user=f"Inicio del plazo: {inicio or '(vacío)'}\nFin del plazo: {fin}",
            max_tokens=DEADLINE_MAX_TOKENS,
        )
        payload = _as_dict(extract_json_object(raw))
    except (CascadeExhaustedError, ValueError) as exc:
        log.warning("deadline.llm.registro_sin_respuesta", error=str(exc)[:200])
        return None
    if payload is None or payload.get("desde_publicacion") is not True:
        return None
    declared = _declared_relative({"plazo_relativo": payload})
    for cantidad, unidad, escrita in amounts:
        if declared == (cantidad, unidad):
            return f"{cantidad} {escrita} desde el día siguiente a la publicación"
    log.info("deadline.llm.registro_no_verificado", declarado=declared, fin=fin[:120])
    return None


__all__ = [
    "DEADLINE_MAX_TOKENS",
    "MAX_EXCERPT_CHARS",
    "MIN_EVIDENCE_CHARS",
    "SYSTEM_PROMPT",
    "ask_deadline",
    "build_excerpt",
    "build_user_prompt",
    "parse_response",
    "read_registry_term",
]
