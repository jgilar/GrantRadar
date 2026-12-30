"""Prompt del gate: un system compacto + un lote de items en JSON.

Dos restricciones mandan sobre el diseño:

- **Nunca per-item.** La pata primaria tiene 500 RPD; 100 títulos débiles serían
  100 requests. Se evalúa siempre en lotes de 6-18 según la pata.
- **System corto.** La pata de Groq tiene 8K TPM y el system se repite en cada
  lote, así que el perfil ONG entra resumido (~350 tokens), no con sus 165
  keywords en bruto.

La respuesta se pide envuelta en `{"veredictos": [...]}` en vez de como array
suelto: el modo JSON de las APIs OpenAI-compatible (`response_format:
json_object`) exige un objeto en la raíz.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

from grant_radar.gate.schema import VERDICT_JSON_SCHEMA

MAX_THEMES_IN_PROMPT = 60
MAX_SNIPPET_CHARS = 400


@dataclass
class GateItem:
    """Un item a evaluar. Los campos del registro (los cuatro últimos) solo los
    rellena BDNS; el resto de fuentes los deja vacíos."""

    id: str
    titulo: str
    url: str
    snippet: str = ""
    fuente: str = ""
    organismo: str | None = None
    plazo: str | None = None
    tipo_convocatoria: str | None = None
    tipos_beneficiarios: list[str] | None = None
    finalidad: str | None = None

    def to_payload(self) -> dict[str, Any]:
        data = asdict(self)
        data["snippet"] = (data.get("snippet") or "")[:MAX_SNIPPET_CHARS]
        return {k: v for k, v in data.items() if v not in (None, "", [])}


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _dedupe_themes(themes: list[str], limit: int = MAX_THEMES_IN_PROMPT) -> list[str]:
    """Colapsa variantes morfológicas ("cooperación"/"cooperante") quedándose con
    la primera de cada raíz. El perfil tiene 165 keywords pensadas para un match
    literal; al LLM le sobra con los conceptos."""
    seen: set[str] = set()
    out: list[str] = []
    for theme in themes:
        root = _norm(theme)[:6]
        if not root or root in seen:
            continue
        seen.add(root)
        out.append(theme)
        if len(out) >= limit:
            break
    return out


def summarize_profile(profile: dict[str, Any]) -> str:
    """Resumen semántico del perfil ONG para el system prompt.

    Describe a la entidad sin nombrarla. Esto sale hacia proveedores externos, y
    para juzgar el encaje basta con qué es, dónde actúa y a qué se dedica.
    """
    territory = profile.get("territory", {}) or {}
    amounts = profile.get("amounts", {}) or {}

    ccaa = ", ".join(territory.get("comunidades_autonomas", [])[:1]) or "Castilla-La Mancha"
    provincias = ", ".join(territory.get("provincias", []) or [])
    scopes = ", ".join(territory.get("scopes", []) or [])
    themes = _dedupe_themes(profile.get("themes", []) or [])
    entity_types = ", ".join(profile.get("eligible_entity_types", []) or [])
    excludes = ", ".join((profile.get("exclude_keywords", []) or [])[:12])

    lines = [
        f"Naturaleza jurídica: {entity_types or 'fundación sin ánimo de lucro'}.",
        f"Ámbito de actuación: {ccaa} (provincias: {provincias}). "
        f"También concurre a convocatorias de ámbito {scopes or 'nacional'}.",
        f"Áreas de trabajo: {', '.join(themes)}.",
        f"Importes habituales: entre {amounts.get('min_eur', 0):,} € y "
        f"{amounts.get('max_eur', 0):,} €.".replace(",", "."),
    ]
    if excludes:
        lines.append(f"NO le interesan convocatorias de: {excludes}.")
    return "\n".join(lines)


SYSTEM_TEMPLATE = """Eres el filtro de un sistema que avisa a una entidad social \
de convocatorias de subvenciones a las que puede presentarse. Tu trabajo es \
clasificar items descubiertos en la web y en registros oficiales.

PERFIL DE LA ENTIDAD
{profile}

CRITERIOS
- `tipo_pagina`: qué es la página realmente.
  * `convocatoria_abierta`: bases o convocatoria concreta a la que se puede \
presentar una solicitud.
  * `noticia`: prensa, nota de prensa o post que HABLA de una ayuda pero no es \
la convocatoria. Aunque describa una ayuda relevante, NO es una convocatoria.
  * `portal`: home, buscador, listado, directorio de recursos o índice.
  * `servicio`: página que describe un programa o servicio, no una ayuda.
  * `otro`: cualquier otra cosa (vídeos, formularios sueltos, documentos ajenos).
- `elegible_entidades_sin_animo_lucro`: ¿pueden solicitarla fundaciones y ONG? \
Si va dirigida solo a personas físicas, a empresas, a administraciones públicas \
o a personal de un colectivo concreto (funcionarios, mutualistas), es `false`.
- `territorio_aplica`: `true` si es de ámbito estatal, europeo o de \
Castilla-La Mancha (o de sus provincias y municipios). Las convocatorias de OTRA \
comunidad autónoma son `false`. El territorio lo determina el ámbito de la ayuda \
y quién convoca, NO el sitio donde esté publicado el documento: una convocatoria \
estatal o de una fundación privada de alcance nacional sigue siéndolo aunque las \
bases estén colgadas de la web de una entidad de otra región.
- `plazo_vigente`: `true` salvo que el texto indique que el plazo ya cerró o que \
la convocatoria es de un ejercicio pasado. Si no hay información de plazo, `true`.
- `encaje_perfil`: 0.0 a 1.0 según cuánto encaja con las áreas de trabajo.
- `titulo_limpio`: el título real de la convocatoria. Corrige títulos genéricos \
("disposicion", "descargarArchivo.do", nombres de fichero) usando el resto de \
datos del item. Sin prefijos tipo "[PDF]" ni el nombre del sitio.
- `deadline_iso`: fecha límite de presentación si aparece, si no `null`.
- `resumen_1_linea`: qué es y a quién va dirigida, en una línea.

REGLAS
- Una subvención NOMINATIVA o de CONCESIÓN DIRECTA se concede a un beneficiario \
ya designado: normalmente no hay nada que solicitar, así que `tipo_pagina` no es \
`convocatoria_abierta` salvo que el texto indique lo contrario.
- Ante la duda entre `convocatoria_abierta` y otra categoría, elige la otra: un \
falso positivo llega al correo de una persona real.
- No inventes datos que no estén en el item.

FORMATO DE SALIDA
Devuelve SOLO un objeto JSON, sin markdown ni comentarios, con esta forma:
{{"veredictos": [{schema}]}}
Un elemento por cada item de entrada, con el MISMO `id`, en el mismo orden. \
No omitas ninguno."""


def build_system_prompt(profile: dict[str, Any]) -> str:
    return SYSTEM_TEMPLATE.format(
        profile=summarize_profile(profile),
        schema=VERDICT_JSON_SCHEMA,
    )


def build_user_prompt(items: list[GateItem]) -> str:
    payload = [item.to_payload() for item in items]
    return (
        f"Evalúa estos {len(items)} items y devuelve {len(items)} veredictos:\n"
        + json.dumps(payload, ensure_ascii=False, indent=None)
    )


def max_tokens_for(batch: list[GateItem]) -> int:
    """Presupuesto de salida por lote.

    Medido con lotes reales: un veredicto ocupa ~200-250 tokens porque
    `titulo_limpio` y `resumen_1_linea` son texto en español sobre títulos
    oficiales largos. Con 150/veredicto los lotes de 18 se truncaban a media
    respuesta y el lote entero se perdía.
    """
    return 400 + 300 * len(batch)


# --- Prompt de escalación: un item, juicio a fondo ------------------------
#
# No es el prompt de lote con N=1. El barrido optimiza recorrer muchos items
# baratos; aquí lo que se necesita es lo contrario: una sola decisión difícil,
# con sitio para razonar antes de responder y sin recortar el snippet.

ITEM_SYSTEM_TEMPLATE = """Eres el revisor de segunda instancia de un sistema \
que avisa a una entidad social de convocatorias de subvenciones. Recibes UN \
item que el primer filtro no supo clasificar con seguridad. Decide tú.

PERFIL DE LA ENTIDAD
{profile}

CÓMO DECIDIR
Razona en `justificacion` (2-3 frases) ANTES de rellenar el resto, apoyándote \
solo en los datos del item. Presta especial atención a las dos preguntas que \
suelen fallar:

1. ¿Es la convocatoria misma o algo que habla de ella? Una noticia, una nota de \
prensa, un listado de ayudas o la home de una fundación NO son convocatorias, \
por muy relevante que sea la ayuda que mencionen. Solo es \
`convocatoria_abierta` si de esta página sale una solicitud.
2. ¿Puede pedirla ESTA entidad? Una fundación sin ánimo de lucro queda fuera si \
la ayuda va dirigida a personas físicas, a empresas, a administraciones \
públicas, a otras entidades por su forma jurídica, o a los miembros de un \
colectivo concreto (funcionarios, mutualistas, colegiados, estudiantes).

Ten también en cuenta:
- Ámbito: vale lo estatal, lo europeo y lo de Castilla-La Mancha y sus \
provincias y municipios. Otra comunidad autónoma es `territorio_aplica: false`. \
Ojo: el territorio lo fija el alcance de la ayuda y quién convoca, NO el dominio \
donde esté publicada. Unas bases de una fundación o empresa de alcance nacional \
republicadas por una entidad regional siguen siendo de ámbito nacional.
- Una subvención nominativa o de concesión directa ya tiene beneficiario \
designado: no hay solicitud que presentar.
- Si el plazo cerró o la convocatoria es de un ejercicio pasado, \
`plazo_vigente: false`. Sin información de plazo, `true`.
- `encaje_perfil` de 0.0 a 1.0 según lo cerca que esté de las áreas de trabajo.
- Ante la duda, NO la marques como convocatoria abierta: un falso positivo \
acaba en el correo de una persona real.

FORMATO DE SALIDA
Devuelve SOLO un objeto JSON, sin markdown ni comentarios:
{{"justificacion": "<tu razonamiento>", {schema_body}}}"""


def build_item_system_prompt(profile: dict[str, Any]) -> str:
    # El esquema compartido sin las llaves exteriores: aquí va anidado tras
    # `justificacion`, para que el modelo razone antes de decidir.
    schema_body = VERDICT_JSON_SCHEMA.strip().removeprefix("{").removesuffix("}").strip()
    return ITEM_SYSTEM_TEMPLATE.format(
        profile=summarize_profile(profile),
        schema_body=schema_body,
    )


def build_item_user_prompt(item: GateItem) -> str:
    payload = item.to_payload()
    # En la escalación no se recorta el snippet: es el dato que suele decidir.
    if item.snippet:
        payload["snippet"] = item.snippet[:2000]
    return "Item a revisar:\n" + json.dumps(payload, ensure_ascii=False)


ITEM_MAX_TOKENS = 700


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json_object(raw: str) -> dict[str, Any] | list[Any]:
    """Extrae el JSON de la respuesta, tolerando vallas markdown y prosa.

    Acepta tanto `{"veredictos": [...]}` como un array suelto: los modelos
    pequeños ignoran la envoltura con frecuencia.
    """
    text = (raw or "").strip()
    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Fallback: el primer objeto o array bien formado del texto.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue

    raise ValueError(f"respuesta sin JSON utilizable: {text[:200]}")


def salvage_objects(text: str) -> list[dict[str, Any]]:
    """Rescata los objetos JSON COMPLETOS de una respuesta truncada.

    Con modelos free el corte por `maxOutputTokens` pasa; sin esto, un lote de
    18 que se corta en el item 15 se pierde entero y hay que reintentarlo,
    gastando otra request de una cuota escasa. Escanea llaves balanceadas
    ignorando las que van dentro de strings.
    """
    objects: list[dict[str, Any]] = []
    starts: list[int] = []          # pila: los veredictos van ANIDADOS en el envoltorio
    in_string = False
    escaped = False

    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            starts.append(index)
        elif char == "}" and starts:
            start = starts.pop()
            try:
                obj = json.loads(text[start : index + 1])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objects.append(obj)

    # El envoltorio ({"veredictos": [...]}) no lleva `id`, así que se descarta
    # solo. Si la respuesta estaba completa, el parser normal ya la habría cogido.
    return [o for o in objects if "id" in o or "item_id" in o]


def extract_verdict_dicts(raw: str) -> list[dict[str, Any]]:
    """Normaliza la respuesta a una lista de dicts de veredicto."""
    try:
        data = extract_json_object(raw)
    except ValueError:
        salvaged = salvage_objects(raw or "")
        if salvaged:
            return salvaged
        raise
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("veredictos", "verdicts", "items", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                items = value
                break
        else:
            # Un único veredicto devuelto sin envolver.
            items = [data] if "id" in data else []
    else:
        items = []

    return [i for i in items if isinstance(i, dict)]
