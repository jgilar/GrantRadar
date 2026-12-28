"""La fecha de publicación en el DOCM, respondida del archivo propio.

Es la vía DETERMINISTA y GRATIS de la misma pregunta que `deadline.publication`
resuelve buscando en la web, y por eso va antes que ella: el archivo o tiene la
respuesta o no la tiene, pero nunca la inventa, no gasta cuota y no depende de
que una API conteste. La búsqueda sigue existiendo para el BOE y los boletines
provinciales, que no se archivan.

Desde el hallazgo 8, `crawler.docm` guarda el índice completo de cada boletín
(`storage.repos.DOCMSumarioRepo`), y `grant-radar docm-backfill` lo rellena
hacia atrás. Lo que faltaba para poder usarlo es lo único que hace este módulo:
decidir QUÉ disposición del archivo es la convocatoria que tenemos delante.

## Tres caminos, y el orden importa

1. **La disposición ES del DOCM.** No hay nada que cruzar: la fecha va en la
   ruta de su PDF (`ruta=2026/07/28/pdf/2026_5123.pdf`) y se lee del enlace.

2. **El código BDNS.** El registro no enlaza con el boletín —se comprobó sobre
   el caso de control (BDNS 900123, contra el API el 14/08/2026): `anuncios[]`
   viene vacío, `urlBasesReguladoras` es la cadena «DOCM» y `documentos[]`
   apunta al PDF que aloja el propio registro—, **pero el boletín sí cita al
   registro**: cada extracto termina en «Extracto BDNS (Identif.): 900123.
   [NID 2026/5123]», y eso es una clave exacta. Es el camino bueno, y con él
   «¿qué día se publicó esto?» deja de ser una cuestión de parecido.

3. **El cruce por texto**, solo para lo que no trae código: disposiciones que no
   son extractos de subvención y convocatorias que no vienen del registro.

## Por qué el cruce por texto es tan estrecho

Existe porque el camino 2 no cubre lo que no lleva código, y va tan apretado
porque un cruce flojo devuelve una fecha equivocada, y una fecha equivocada aquí
no se nota: sale en el correo con la misma pinta que una buena.

Medido sobre el archivo real (4.741 disposiciones de 180 días) y las 100
convocatorias BDNS de producción, el solape de título por sí solo NO separa:
«Convocatoria de Ayudas a Proyectos de Cooperación al Desarrollo» de la
Diputación de Ciudad Real puntúa 0,71 contra una convocatoria de cooperativas
agroalimentarias de la Junta que no tiene nada que ver, y «CONVOCATORIA
SUBVENCIONES CONCILIA 2026» puntúa 0,75 contra cualquier cosa porque solo tiene
cuatro palabras que digan algo.

Por eso se piden las tres a la vez (`TITULO_MIN_TOKENS`, `TITULO_MIN_SCORE`,
`ORGANISMO_MIN_SCORE`). En la medición, las candidatas buenas caen entre 0,73 y
1,00 de título CON el organismo entero dentro, y la mejor falsa que tenía el
organismo entero se quedaba en 0,46 de título. El hueco entre las dos poblaciones
es lo que se está cortando, no un número elegido a ojo.

Y las que no llegan se quedan sin fecha, que es el resultado correcto: la mitad
de las convocatorias de esta base son de diputaciones y ayuntamientos, y esas se
publican en el BOP, no en el DOCM. Para ellas la respuesta honesta del archivo
del DOCM es que ahí no están.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final, Protocol

import structlog

from grant_radar.deadline.publication import MAX_AGE_DAYS, PublishedOn
from grant_radar.enrichment.base import date_in_url, domain_of

log = structlog.get_logger(__name__)

# Hosts cuyo enlace lleva la fecha de publicación en la propia ruta. Es la lista
# corta a propósito: `date_in_url` encuentra un `YYYY/MM/DD` en la URL de
# cualquier periódico, y ahí esa fecha no significa lo mismo.
DOCM_HOSTS: Final[frozenset[str]] = frozenset({
    "docm.jccm.es",
    "docm.castillalamancha.es",
})

# Palabras que no distinguen nada: gramática, o presentes en cualquier
# convocatoria del boletín.
_VACIAS: Final[frozenset[str]] = frozenset({
    "de", "del", "la", "las", "el", "los", "y", "en", "para", "por", "que",
    "con", "al", "se", "su", "sus", "un", "una", "unos", "unas", "o",
    "sobre", "como", "mas", "lo", "es", "son", "ha", "han", "the",
})

# Mínimo de palabras con contenido en el título de la convocatoria para
# intentar el cruce. Con menos, el solape mide poco: «CONVOCATORIA SUBVENCIONES
# CONCILIA 2026» son cuatro palabras y tres de ellas salen en medio boletín.
TITULO_MIN_TOKENS: Final[int] = 8

# Cuánto del título de la convocatoria tiene que aparecer en el de la
# disposición. No es simétrico a propósito: el título del DOCM arrastra un
# preámbulo largo («Resolución de …, de la Secretaría General, por la que se
# ordena la publicación …») que no está en el del registro, así que lo que se
# mide es cuánto del título CORTO está contenido en el LARGO.
TITULO_MIN_SCORE: Final[float] = 0.70

# El nombre del organismo convocante tiene que aparecer ENTERO. Es la guarda que
# tira las convocatorias de diputaciones y ayuntamientos, que se publican en el
# BOP y cuyas palabras sueltas («provincial», «Ciudad Real») sí salen en el DOCM.
ORGANISMO_MIN_SCORE: Final[float] = 1.0

# Cuánto puede tardar la publicación desde el alta en el registro. El art. 20.8
# de la Ley 38/2003 obliga a registrar ANTES de publicar, y en lo medido la
# distancia real es de cinco a siete días. Dos meses es holgura de sobra; más
# allá, lo que se ha encontrado es otra edición de la misma convocatoria.
MAX_DIAS_TRAS_EL_ALTA: Final[int] = 60

_NO_PALABRA_RE = re.compile(r"[^\w\s]", re.UNICODE)


class SumarioIndex(Protocol):
    """Lo que hace falta del archivo. Lo implementa `DOCMSumarioRepo`."""

    async def disposiciones(
        self, *, desde: date, hasta: date
    ) -> list[tuple[date, list[dict[str, str]]]]: ...


@dataclass(frozen=True)
class Disposicion:
    """Una entrada del sumario, con el día en que se publicó."""

    fecha: date
    url: str
    titulo: str
    organismo: str
    bdns: str = ""

    @property
    def texto(self) -> str:
        return f"{self.titulo} {self.organismo}"


def _sin_tildes(texto: str) -> str:
    nfkd = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def tokens(texto: str) -> frozenset[str]:
    """Palabras con contenido, normalizadas.

    Sin tildes y en minúsculas porque el registro y el boletín escriben el mismo
    nombre de dos maneras; sin puntuación porque «22/07/2026,» y «C-LM» no
    pueden depender de la coma; y sin palabras de menos de tres letras, que no
    distinguen ninguna convocatoria de ninguna otra.
    """
    limpio = _NO_PALABRA_RE.sub(" ", _sin_tildes(texto).lower())
    return frozenset(t for t in limpio.split() if len(t) > 2 and t not in _VACIAS)


def contencion(buscado: frozenset[str], dentro: frozenset[str]) -> float:
    """Qué parte de `buscado` aparece en `dentro`. 0 si no hay nada que buscar."""
    if not buscado:
        return 0.0
    return len(buscado & dentro) / len(buscado)


def fecha_en_url_docm(url: str | None) -> date | None:
    """La fecha de publicación que el DOCM lleva en la ruta de su PDF.

    Para una disposición del propio boletín no hay nada que deducir ni que
    cruzar: `descargarArchivo.do?ruta=2026/07/28/pdf/2026_5123.pdf` dice que ese
    PDF salió el 28/07/2026, y la ruta la construye el servidor con el boletín
    que ha cargado. Es la misma lectura que hace `crawler.docm.sumario_date`.
    """
    if not url or domain_of(url) not in DOCM_HOSTS:
        return None
    return date_in_url(url)


def _es_plausible(
    fecha: date, *, today: date, alta_bdns: date | None
) -> tuple[bool, str]:
    """Las mismas guardas que `publication.parse_answer` aplica a la búsqueda.

    Se repiten aquí en vez de darse por buenas porque el archivo responde por
    una vía distinta pero alimenta el mismo cálculo: lo que no se aceptaría de
    la búsqueda tampoco puede colarse por aquí.
    """
    if fecha > today:
        return False, "futuro"
    if fecha < today - timedelta(days=MAX_AGE_DAYS):
        return False, "demasiado_antigua"
    if alta_bdns is not None:
        if fecha < alta_bdns:
            return False, "anterior_al_alta"
        if (fecha - alta_bdns).days > MAX_DIAS_TRAS_EL_ALTA:
            return False, "muy_posterior_al_alta"
    return True, ""


class DOCMArchive:
    """Responde «¿qué día se publicó esto?» contra el archivo del DOCM.

    Se construye una vez por pasada y se reutiliza: el índice de 180 días son
    unos pocos miles de disposiciones, y leerlo y parsearlo una vez por
    convocatoria serían 180 aperturas de la base cada vez.
    """

    def __init__(self, index: SumarioIndex, *, ventana_dias: int = MAX_AGE_DAYS) -> None:
        self._index = index
        self._ventana_dias = ventana_dias
        self._cache: list[Disposicion] | None = None
        self._cache_hasta: date | None = None

    async def disposiciones(self, *, today: date) -> list[Disposicion]:
        if self._cache is not None and self._cache_hasta == today:
            return self._cache
        crudas = await self._index.disposiciones(
            desde=today - timedelta(days=self._ventana_dias), hasta=today
        )
        self._cache = [
            Disposicion(
                fecha=fecha,
                url=str(d.get("url") or ""),
                titulo=str(d.get("titulo") or ""),
                organismo=str(d.get("organismo") or ""),
                bdns=str(d.get("bdns") or ""),
            )
            for fecha, disposiciones in crudas
            for d in disposiciones
        ]
        self._cache_hasta = today
        log.info(
            "archive.index.cargado",
            disposiciones=len(self._cache),
            con_codigo_bdns=sum(1 for d in self._cache if d.bdns),
        )
        return self._cache

    async def lookup(
        self,
        *,
        titulo: str,
        today: date,
        organismo: str | None = None,
        url: str | None = None,
        alta_bdns: date | None = None,
        codigo_bdns: str | None = None,
    ) -> PublishedOn | None:
        """La publicación de esta convocatoria en el DOCM, o `None`.

        Los tres caminos del docstring del módulo, en orden de qué tan poco hay
        que suponer en cada uno: el enlace, la clave, y solo entonces el
        parecido entre dos textos.
        """
        directa = fecha_en_url_docm(url)
        if directa is not None:
            vale, motivo = _es_plausible(directa, today=today, alta_bdns=alta_bdns)
            if not vale:
                log.info(
                    "archive.url.implausible",
                    fecha=directa.isoformat(),
                    motivo=motivo,
                    url=(url or "")[:120],
                )
            else:
                return PublishedOn(
                    fecha=directa,
                    url=url or "",
                    diario="DOCM",
                    evidencia="la fecha va en la ruta del PDF del boletín",
                    via="archivo",
                )

        por_codigo = await self._cruce_por_codigo(
            codigo_bdns=codigo_bdns, today=today, alta_bdns=alta_bdns
        )
        if por_codigo is not None:
            return por_codigo

        return await self._cruce_por_texto(
            titulo=titulo,
            organismo=organismo,
            today=today,
            alta_bdns=alta_bdns,
            codigo_bdns=codigo_bdns,
        )

    async def _cruce_por_codigo(
        self, *, codigo_bdns: str | None, today: date, alta_bdns: date | None
    ) -> PublishedOn | None:
        """La disposición que cita ESTE código BDNS. Sin umbrales ni parecidos.

        Si aparece en varios días, la más temprana: la segunda vez que una
        convocatoria sale en el boletín suele ser la ampliación de su propio
        plazo o una corrección de errores, y el plazo cuenta desde la primera.
        Es el mismo criterio de `resolver._diario_publication_date`.

        Las guardas de plausibilidad se aplican igual que en los otros caminos,
        pero aquí no pueden salvar de un cruce equivocado —no lo hay—: lo que
        atrapan es una convocatoria republicada mucho después, en cuyo caso el
        plazo no cuenta desde esa fecha.
        """
        if not codigo_bdns:
            return None
        candidatas = [
            d
            for d in await self.disposiciones(today=today)
            if d.bdns == codigo_bdns
            and _es_plausible(d.fecha, today=today, alta_bdns=alta_bdns)[0]
        ]
        if not candidatas:
            return None
        ganadora = min(candidatas, key=lambda d: d.fecha)
        log.info(
            "archive.codigo.encontrada",
            codigo=codigo_bdns,
            fecha=ganadora.fecha.isoformat(),
            apariciones=len(candidatas),
            url=ganadora.url[:120],
        )
        return PublishedOn(
            fecha=ganadora.fecha,
            url=ganadora.url,
            diario="DOCM",
            evidencia=(
                f"el extracto BDNS {codigo_bdns} consta en el sumario del DOCM "
                f"del {ganadora.fecha.strftime('%d/%m/%Y')}"
            ),
            via="archivo",
        )

    async def _cruce_por_texto(
        self,
        *,
        titulo: str,
        organismo: str | None,
        today: date,
        alta_bdns: date | None,
        codigo_bdns: str | None,
    ) -> PublishedOn | None:
        t_titulo = tokens(titulo)
        t_organismo = tokens(organismo or "")
        if len(t_titulo) < TITULO_MIN_TOKENS or not t_organismo:
            log.info(
                "archive.cruce.sin_material",
                codigo=codigo_bdns,
                tokens_titulo=len(t_titulo),
                tokens_organismo=len(t_organismo),
            )
            return None

        mejores: list[tuple[float, Disposicion]] = []
        for disposicion in await self.disposiciones(today=today):
            vale, _ = _es_plausible(
                disposicion.fecha, today=today, alta_bdns=alta_bdns
            )
            if not vale:
                continue
            t_disposicion = tokens(disposicion.texto)
            if contencion(t_organismo, t_disposicion) < ORGANISMO_MIN_SCORE:
                continue
            score = contencion(t_titulo, t_disposicion)
            if score < TITULO_MIN_SCORE:
                continue
            mejores.append((score, disposicion))

        if not mejores:
            log.info("archive.cruce.sin_candidata", codigo=codigo_bdns)
            return None

        # Gana la puntuación; a igual puntuación, la MÁS TEMPRANA. Es el mismo
        # criterio con el que `resolver._diario_publication_date` elige entre
        # varios anuncios, y por lo mismo: cuando una convocatoria sale dos
        # veces en el boletín, la segunda suele ser la ampliación de su propio
        # plazo, y el plazo cuenta desde la primera.
        tope = max(score for score, _ in mejores)
        ganadora = min(
            (d for score, d in mejores if score >= tope), key=lambda d: d.fecha
        )
        log.info(
            "archive.cruce.encontrada",
            codigo=codigo_bdns,
            fecha=ganadora.fecha.isoformat(),
            score=round(tope, 3),
            candidatas=len(mejores),
            url=ganadora.url[:120],
        )
        return PublishedOn(
            fecha=ganadora.fecha,
            url=ganadora.url,
            diario="DOCM",
            evidencia=f"sumario del DOCM del {ganadora.fecha.strftime('%d/%m/%Y')}",
            via="archivo",
        )


__all__ = [
    "DOCM_HOSTS",
    "MAX_DIAS_TRAS_EL_ALTA",
    "ORGANISMO_MIN_SCORE",
    "TITULO_MIN_SCORE",
    "TITULO_MIN_TOKENS",
    "DOCMArchive",
    "Disposicion",
    "SumarioIndex",
    "contencion",
    "fecha_en_url_docm",
    "tokens",
]
