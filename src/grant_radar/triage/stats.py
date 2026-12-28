"""Agregación de las decisiones de triaje contra lo que predijo el gate.

Sin BD, sin Typer y sin rich a propósito: la parte que puede equivocarse es la
aritmética, y así se prueba con listas en memoria. El proyecto no trae numpy ni
pandas, de modo que todo es Python estándar.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from grant_radar.triage.reasons import DISCARD_REASONS, reason_by_slug

#: Tramos de encaje. Cinco cubos anchos y no deciles porque aquí se manejan
#: decenas de decisiones: partir más solo produce celdas de 0 y 1.
BUCKET_EDGES: tuple[tuple[float, float], ...] = (
    (0.0, 0.2),
    (0.2, 0.4),
    (0.4, 0.6),
    (0.6, 0.8),
    (0.8, 1.01),  # el borde alto incluye el 1.0
)

#: Por debajo de esto no se publica AUC. Un AUC sobre tres casos no es una medida,
#: es una anécdota con decimales, y presentarlo invita a tomar decisiones con él.
MIN_MUESTRAS_AUC = 5

ACCEPTED_STATUSES = ("preparing", "presented")


@dataclass(frozen=True)
class TriageRecord:
    """Una convocatoria con su decisión y el encaje que le dio el gate."""

    opportunity_id: int
    title: str
    status: str
    reason: str | None = None
    encaje: float | None = None
    decided_at: datetime | None = None
    #: False cuando el encaje es el vigente y no el congelado al decidir (decisiones
    #: anteriores al registro). Se cuenta aparte para no venderlo como ground truth.
    es_snapshot: bool = True

    @property
    def aceptada(self) -> bool:
        return self.status in ACCEPTED_STATUSES

    @property
    def descartada(self) -> bool:
        return self.status == "ignored"


@dataclass(frozen=True)
class BucketRow:
    etiqueta: str
    aceptadas: int
    descartadas: int
    sin_decidir: int

    @property
    def decididas(self) -> int:
        return self.aceptadas + self.descartadas

    @property
    def tasa_aceptacion(self) -> float | None:
        """None si no hay ninguna decisión en el tramo: 0% y «nada que medir» son
        cosas distintas y pintarlas igual induce a error."""
        if self.decididas == 0:
            return None
        return self.aceptadas / self.decididas


@dataclass(frozen=True)
class ReasonRow:
    slug: str
    etiqueta: str
    pista: str
    total: int
    en_encaje_alto: int
    encaje_mediana: float | None

    @property
    def proporcion_alto(self) -> float | None:
        if self.total == 0:
            return None
        return self.en_encaje_alto / self.total


@dataclass(frozen=True)
class TriageStats:
    total: int
    aceptadas: int
    descartadas: int
    sin_decidir: int
    sin_veredicto: int
    sin_motivo: int
    sin_snapshot: int
    buckets: list[BucketRow] = field(default_factory=list)
    auc: float | None = None
    mediana_aceptadas: float | None = None
    mediana_descartadas: float | None = None
    reasons: list[ReasonRow] = field(default_factory=list)
    descartes_encaje_alto: list[TriageRecord] = field(default_factory=list)
    min_encaje: float = 0.3


def median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def discrimination_auc(
    aceptadas: list[float], descartadas: list[float]
) -> float | None:
    """Probabilidad de que una aceptada al azar tenga más encaje que una descartada.

    Es el AUC calculado por rangos (Mann-Whitney), con los empates contando media.
    0.5 significa que el `encaje_perfil` no separa nada las decisiones de la usuaria;
    1.0, que las separa perfectamente. Se elige esta y no la diferencia de medias
    porque no supone nada sobre la forma de la distribución y aguanta bien con pocas
    muestras — que es exactamente el caso aquí.

    Devuelve None si algún grupo no llega a `MIN_MUESTRAS_AUC`.
    """
    n_pos, n_neg = len(aceptadas), len(descartadas)
    if n_pos < MIN_MUESTRAS_AUC or n_neg < MIN_MUESTRAS_AUC:
        return None

    todos = sorted([(v, 1) for v in aceptadas] + [(v, 0) for v in descartadas])
    # Rangos promediados dentro de cada grupo de empates.
    ranks: list[float] = [0.0] * len(todos)
    i = 0
    while i < len(todos):
        j = i
        while j + 1 < len(todos) and todos[j + 1][0] == todos[i][0]:
            j += 1
        rango_medio = (i + j) / 2 + 1  # rangos en base 1
        for k in range(i, j + 1):
            ranks[k] = rango_medio
        i = j + 1

    suma_rangos_pos = sum(r for r, (_, grupo) in zip(ranks, todos, strict=True) if grupo == 1)
    u = suma_rangos_pos - n_pos * (n_pos + 1) / 2
    return u / (n_pos * n_neg)


def bucket_label(low: float, high: float) -> str:
    top = min(high, 1.0)
    return f"{low:.0%}-{top:.0%}"


def _bucket_index(encaje: float) -> int:
    for idx, (low, high) in enumerate(BUCKET_EDGES):
        if low <= encaje < high:
            return idx
    return len(BUCKET_EDGES) - 1


def compute_stats(
    records: list[TriageRecord], *, min_encaje: float = 0.3, limit: int = 10
) -> TriageStats:
    """Cruza decisiones contra encaje. Ver el docstring del comando `triage-stats`
    para lo que estas cifras NO dicen."""
    con_encaje = [r for r in records if r.encaje is not None]

    buckets: list[BucketRow] = []
    for idx, (low, high) in enumerate(BUCKET_EDGES):
        en_tramo = [r for r in con_encaje if _bucket_index(r.encaje or 0.0) == idx]
        buckets.append(
            BucketRow(
                etiqueta=bucket_label(low, high),
                aceptadas=sum(1 for r in en_tramo if r.aceptada),
                descartadas=sum(1 for r in en_tramo if r.descartada),
                sin_decidir=sum(1 for r in en_tramo if r.status == "pending"),
            )
        )

    encaje_aceptadas = [r.encaje for r in con_encaje if r.aceptada and r.encaje is not None]
    encaje_descartadas = [
        r.encaje for r in con_encaje if r.descartada and r.encaje is not None
    ]

    descartadas = [r for r in records if r.descartada]
    reasons: list[ReasonRow] = []
    for reason in DISCARD_REASONS:
        propias = [r for r in descartadas if r.reason == reason.slug]
        if not propias:
            continue
        encajes = [r.encaje for r in propias if r.encaje is not None]
        reasons.append(
            ReasonRow(
                slug=reason.slug,
                etiqueta=reason.etiqueta,
                pista=reason.pista,
                total=len(propias),
                en_encaje_alto=sum(
                    1 for r in propias if r.encaje is not None and r.encaje >= min_encaje
                ),
                encaje_mediana=median(encajes),
            )
        )
    # Lo accionable primero: el motivo que más se repite con encaje alto es el que
    # señala qué tocar en el perfil o en el prompt.
    reasons.sort(key=lambda r: (r.en_encaje_alto, r.total), reverse=True)

    altos = [
        r for r in descartadas if r.encaje is not None and r.encaje >= min_encaje
    ]
    altos.sort(key=lambda r: r.encaje or 0.0, reverse=True)

    return TriageStats(
        total=len(records),
        aceptadas=sum(1 for r in records if r.aceptada),
        descartadas=len(descartadas),
        sin_decidir=sum(1 for r in records if r.status == "pending"),
        sin_veredicto=sum(1 for r in records if r.encaje is None),
        sin_motivo=sum(1 for r in descartadas if r.reason is None),
        # Solo entre las decididas: una pendiente no tiene snapshot porque no hay
        # decisión que congelar, y contarla aquí haría sonar una alarma falsa.
        sin_snapshot=sum(
            1 for r in records if r.status != "pending" and not r.es_snapshot
        ),
        buckets=buckets,
        auc=discrimination_auc(encaje_aceptadas, encaje_descartadas),
        mediana_aceptadas=median(encaje_aceptadas),
        mediana_descartadas=median(encaje_descartadas),
        reasons=reasons,
        descartes_encaje_alto=altos[:limit],
        min_encaje=min_encaje,
    )


def records_from_rows(rows: list[dict]) -> list[TriageRecord]:
    """Convierte las filas de `TriageDecisionRepo.list_for_stats` en records.

    Prefiere el encaje congelado al vigente. Cuando solo hay el vigente (decisiones
    anteriores a la migración 0008) marca `es_snapshot=False`: sigue siendo la mejor
    estimación disponible, pero mide el gate de hoy contra una decisión de antes y
    eso tiene que poder decirse en la salida.
    """
    records: list[TriageRecord] = []
    for row in rows:
        snapshot_encaje = row.get("snapshot_encaje")
        encaje = snapshot_encaje if snapshot_encaje is not None else row.get("current_encaje")
        decided_raw = row.get("snapshot_decided_at") or row.get("current_decided_at")
        records.append(
            TriageRecord(
                opportunity_id=int(row["opportunity_id"]),
                title=row.get("title") or "",
                status=row["status"],
                # `current_reason` es el motivo vigente; el del snapshot puede ser de
                # una decisión que luego se deshizo.
                reason=row.get("current_reason") or row.get("snapshot_reason"),
                encaje=float(encaje) if encaje is not None else None,
                decided_at=datetime.fromisoformat(decided_raw) if decided_raw else None,
                es_snapshot=snapshot_encaje is not None,
            )
        )
    return records


def reason_label(slug: str | None) -> str:
    reason = reason_by_slug(slug)
    if reason is not None:
        return reason.etiqueta
    return "sin motivo" if slug is None else slug
