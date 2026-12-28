"""Tipos base de la cascada de enrichment."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Protocol
from urllib.parse import unquote, urlsplit

import httpx


class RateLimitError(RuntimeError):
    """Provider devolvió 429 o equivalente. La cascada salta al siguiente.

    `retry_after` son los segundos que pide el proveedor en la cabecera
    `retry-after`, o `None` si no la manda (Gemini no lo hace).
    """

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderError(RuntimeError):
    """Error genérico del provider (credencial, modelo retirado, JSON
    malformado, etc.). Repetir la misma petición no lo arregla; los que sí
    merecen otro trato tienen su propia subclase."""


class TransientProviderError(ProviderError):
    """Fallo pasajero: un 5xx, un corte de red o una respuesta vacía. La misma
    petición, un poco después, suele funcionar."""


class ProviderTimeoutError(ProviderError):
    """La pata no contestó dentro de su `timeout`.

    Va aparte de los pasajeros por lo que cuesta repetir: cada intento gasta
    otro `timeout` entero, y el gate tiene un tope de tiempo que repartir."""


class RequestTooLargeError(ProviderError):
    """La petición no cabe en un límite del proveedor. Hay que partirla."""


class CascadeExhaustedError(RuntimeError):
    """TODAS las patas de la cascada han fallado.

    A diferencia de `enrich()`, que degradaba a un resultado vacío, las
    llamadas del gate propagan este error: un fallo total es visible o no es.
    """


def raise_for_status(name: str, resp: httpx.Response) -> None:
    """Traduce el estado HTTP a la excepción que entiende la cascada."""
    status = resp.status_code
    if status < 400:
        return
    # 300 caracteres y no 100: Groq pone CUÁL de sus límites ha saltado (por
    # minuto, por día, tokens o peticiones) pasado el carácter 100.
    detail = f"{name} {status}: {resp.text[:300]}"
    # Groq contesta 429 y no 413 cuando UNA petición no cabe en sus tokens de
    # salida por minuto («Request too large… OTPM», medido el 27/12/2026). Y sin
    # `retry-after`, porque esperar no la hace más pequeña.
    if status == 413 or (status == 429 and "request too large" in resp.text.lower()):
        raise RequestTooLargeError(detail)
    if status == 429:
        raise RateLimitError(detail, retry_after=_retry_after(resp))
    if status >= 500:
        raise TransientProviderError(detail)
    raise ProviderError(detail)


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers["retry-after"]))
    except (KeyError, ValueError):
        return None


def network_error(name: str, exc: httpx.HTTPError) -> ProviderError:
    """El fallo de red como excepción de la cascada, con el tipo a la vista.

    `str()` de un timeout de httpx es la cadena vacía: el log de producción
    decía «gemini network: » y nada más, y un timeout de 60 s se leía como un
    corte de red.
    """
    detail = f"{name} network: {type(exc).__name__} {exc}".rstrip()
    if isinstance(exc, httpx.TimeoutException):
        return ProviderTimeoutError(detail)
    return TransientProviderError(detail)


@dataclass
class EnrichmentResult:
    """Resultado normalizado de un enrichment LLM."""
    clean_title: str | None = None
    organism: str | None = None
    deadline: str | None = None         # ISO YYYY-MM-DD o None
    raw_response: str | None = None     # Para debug; no se persiste


class Provider(Protocol):
    """Interfaz uniforme para los proveedores de la cascada."""

    name: str
    model: str

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        json_object: bool = True,
    ) -> str:
        """Llamada de texto genérica: devuelve la respuesta cruda del modelo.

        Es la primitiva sobre la que se construyen tanto `enrich()` como el
        gate en lotes. `json_object=True` pide al provider que fuerce salida
        JSON cuando su API lo soporta.

        Levanta `RateLimitError` en 429 (la cascada salta al siguiente).
        Levanta `ProviderError` en cualquier otro fallo, con la subclase que
        toque cuando el fallo tiene remedio (ver `raise_for_status`).
        """
        ...

    async def enrich(
        self,
        *,
        title: str,
        url: str,
        snippet: str,
        body_excerpt: str = "",
    ) -> EnrichmentResult:
        """Extrae metadatos de un item suelto. Se conserva para usos puntuales;
        el pipeline de descubrimiento usa el gate en lotes."""
        ...


# --- Búsqueda web con citas ----------------------------------------------

def domain_of(value: str) -> str:
    """Dominio en minúsculas y sin `www.`, venga como host o como URL entera."""
    raw = (value or "").strip().lower()
    if "//" in raw:
        raw = urlsplit(raw).netloc
    raw = raw.split("/")[0].split("?")[0].strip()
    return raw.removeprefix("www.")


_URL_DATE_RE = re.compile(r"(?<!\d)(20\d{2})/(\d{1,2})/(\d{1,2})(?![\d])")


def date_in_url(url: str) -> date | None:
    """La fecha que los boletines llevan en la propia ruta del enlace.

    Los diarios oficiales publican por fecha y lo dicen en la URL: el PDF del
    DOCM del 28/07/2026 vive en `…?ruta=2026%2F07%2F28%2Fpdf%2F2026_5123.pdf`.
    Sacarla de ahí es leer el enlace, no interpretar nada, y por eso vale como
    contraste de lo que diga un modelo sobre ese mismo enlace.

    Se decodifica primero porque la ruta viaja escapada dentro del query string,
    que es justo donde está en el caso que importa.
    """
    match = _URL_DATE_RE.search(unquote(url or ""))
    if match is None:
        return None
    year, month, day = (int(g) for g in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


@dataclass(frozen=True)
class Citation:
    """Una página que la búsqueda dice haber consultado de verdad."""

    domain: str
    uri: str


@dataclass(frozen=True)
class SearchAnswer:
    """Respuesta de una búsqueda con citas: lo que dijo y de dónde lo sacó.

    `citations` es lo que separa esto de un `complete()` normal. Sin al menos
    una, lo que haya respondido el modelo no lo respalda ninguna página y no se
    puede tratar como dato: es exactamente la diferencia entre localizar y
    recordar.

    `queries` son las consultas que el modelo llegó a lanzar. No se usan para
    decidir nada; están para poder auditar en el log si de verdad reformuló la
    búsqueda, que es lo único que justifica usar búsqueda-como-herramienta en
    vez de una consulta fija.
    """

    text: str
    citations: tuple[Citation, ...] = ()
    queries: tuple[str, ...] = ()

    @property
    def grounded(self) -> bool:
        return bool(self.citations)

    def cites(self, url: str) -> bool:
        """¿La URL declarada cae en un dominio que se citó?

        Se compara por DOMINIO y no por URL exacta a propósito: las citas del
        grounding llegan como enlaces de redirección del propio buscador, así
        que el dominio es lo único comparable que sobrevive al viaje.
        """
        target = domain_of(url)
        if not target:
            return False
        return any(
            target == cita.domain
            or target.endswith("." + cita.domain)
            or cita.domain.endswith("." + target)
            for cita in self.citations
            if cita.domain
        )


class WebSearch(Protocol):
    """Buscador que ejecuta el propio modelo y devuelve la respuesta citada."""

    model: str

    async def search(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 600,
        seed_query: str | None = None,
    ) -> SearchAnswer:
        """Levanta `RateLimitError` en 429 y `ProviderError` en el resto.

        `seed_query` es la primera consulta, la que pone quien llama porque sabe
        de su dominio más que el modelo. Se lanza ANTES de la primera pregunta,
        así que el modelo empieza con resultados delante y su trabajo es el que
        sí es suyo: mirar si está lo que se busca y, si no, reformular.
        """
        ...
