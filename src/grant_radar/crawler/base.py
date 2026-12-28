"""Tipos base del módulo crawler."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from grant_radar.deadline.model import DeadlineOrigin

# Quién dio de alta la convocatoria. Son dos y no más: lo que importa es si al
# otro lado hubo una persona, no por qué canal llegó (eso ya lo dice `source`).
#
# No se deriva de `source` ni de `deadline_origin` a propósito. `source` es
# texto libre que rellena cada crawler, así que una convención como
# `source == "manual"` no la garantiza nada; y `deadline_origin == "humano"`
# habla del PLAZO, no del alta — una convocatoria metida a mano sin fecha no lo
# lleva, y una fecha corregida a mano en el panel lo lleva sin que nadie haya
# dado de alta nada.
EntryOrigin = Literal["crawler", "humano"]


@dataclass
class Opportunity:
    """Convocatoria detectada (no necesariamente filtrada todavía)."""

    fingerprint: str
    source: str
    url: str
    title: str
    detected_at: datetime
    organism: str | None = None
    deadline: date | None = None
    amount_eur: int | None = None
    raw_text: str = ""
    convocatoria_pdf_path: Path | None = None
    matches_ong_profile: bool = False
    profile_match_reason: str = ""
    is_recurrent: bool = False
    # Resultado del classifier (no persistido — se calcula en cada run y viaja
    # a la notificación): "recurrent" | "reactivated" | "analogous" | "new".
    classification_kind: str = "new"
    tracker_name: str | None = None
    previous_year_match_id: int | None = None
    triaging_status: str = "pending"
    # Por qué la descartó la usuaria. Slug de triage.reasons; None si no está
    # descartada o si se descartó antes de que existiera el registro de motivos.
    triaging_reason: str | None = None
    triaging_note: str | None = None
    # Campos estructurados que solo traen las fuentes de registro (BDNS):
    # tipo_convocatoria, tipos_beneficiarios, finalidad, bases_url... Viajan al
    # gate como contexto y NO se persisten (el registro es la fuente de verdad).
    registry: dict[str, Any] = field(default_factory=dict)
    suggested_base_doc_id: int | None = None
    suggested_base_confidence: str | None = None  # "high"|"medium"|"low"|"none"
    selected_base_doc_id: int | None = None
    # Procedencia del plazo. Un `deadline` no nulo dejó de implicar "consta en
    # el registro" en cuanto se empezaron a deducir fechas del texto de las
    # bases: sin esta marca, el correo y el panel no pueden distinguir un dato
    # oficial de un cálculo nuestro, y una fecha deducida presentada como firme
    # es peor que no tener fecha. Ver `deadline.model.ORIGIN_PRECEDENCE`.
    deadline_origin: DeadlineOrigin = "desconocido"
    deadline_confidence: float | None = None
    deadline_evidence: str | None = None
    deadline_source_url: str | None = None
    # ¿`deadline` se contó desde un ancla ESTIMADA? Entonces no es la fecha de
    # cierre sino un SUELO: la convocatoria cierra COMO PRONTO ese día. Es
    # columna propia (migración 0012) y no una lectura del origen ni de la
    # confianza, porque ninguno de los dos puede responderlo —`registro_texto`
    # llega de las dos formas y la confianza es un número del que habría que
    # deducir el hecho hacia atrás. Ver `deadline.model.ResolvedDeadline.es_suelo`.
    deadline_base_estimada: bool = False
    # Quién la dio de alta. El valor por defecto es el seguro: todo lo que
    # construye un crawler es material del crawler, y solo el camino de alta a
    # mano (`cli.add_opportunity`) pone "humano". Lo usa
    # `notifier.open_set` para separar «aprobada por una persona» de «todavía
    # sin evaluar», que son las dos formas de no tener veredicto del gate.
    entry_origin: EntryOrigin = "crawler"
    id: int | None = None  # asignado al persistir

    @property
    def effective_base_doc_id(self) -> int | None:
        """Override manual si existe, si no la sugerida del sistema."""
        return self.selected_base_doc_id or self.suggested_base_doc_id

    @classmethod
    def now(cls, **kwargs: object) -> Opportunity:
        kwargs.setdefault("detected_at", datetime.now(UTC))
        return cls(**kwargs)  # type: ignore[arg-type]


class Crawler(Protocol):
    """Interfaz que implementan BOE, Tavily, RSS, etc."""

    name: str

    async def discover(self) -> list[Opportunity]: ...
