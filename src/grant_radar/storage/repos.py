"""Repositorios SQLite para opportunities y notifications.

Mantiene la API mínima necesaria para M1. Crece en milestones siguientes.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import aiosqlite

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import (
    DEDUCED_ORIGINS,
    MARGEN_SUELO_DIAS,
    DeadlineOrigin,
    ResolvedDeadline,
)
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.db import connect

# Los orígenes que un automatismo puede retirar o sustituir, en forma de lista
# `IN`. Se genera desde `DEDUCED_ORIGINS` en vez de copiarla a mano porque ya
# gobierna dos consultas —el borrado de `clear_deadline` y la sustitución de
# `update_deadline(replace_deduced=True)`— y una copia que se quede atrás no
# falla a la vista: deja de poder retirarse un plazo malo, o empieza a poderse
# pisar uno confirmado. Los valores son literales nuestros, no entrada externa.
_DEDUCED_ORIGINS_SQL = ", ".join(f"'{origen}'" for origen in sorted(DEDUCED_ORIGINS))


def _row_to_opportunity(row: aiosqlite.Row) -> Opportunity:
    deadline = row["deadline"]
    keys = row.keys()
    return Opportunity(
        id=row["id"],
        fingerprint=row["fingerprint"],
        source=row["source"],
        url=row["url"],
        title=row["title"],
        organism=row["organism"],
        deadline=date.fromisoformat(deadline) if deadline else None,
        amount_eur=row["amount_eur"],
        raw_text=row["raw_text"],
        convocatoria_pdf_path=Path(row["convocatoria_pdf_path"]) if row["convocatoria_pdf_path"] else None,
        detected_at=datetime.fromisoformat(row["detected_at"]),
        matches_ong_profile=bool(row["matches_ong_profile"]),
        profile_match_reason=row["profile_match_reason"] or "",
        is_recurrent=bool(row["is_recurrent"]),
        previous_year_match_id=row["previous_year_match_id"],
        triaging_status=row["triaging_status"],
        # Motivo del descarte — puede no existir en DBs pre-migración 0008.
        triaging_reason=row["triaging_reason"] if "triaging_reason" in keys else None,
        triaging_note=row["triaging_note"] if "triaging_note" in keys else None,
        # Campos M8 — pueden no existir en DBs pre-migración 0004.
        suggested_base_doc_id=row["suggested_base_doc_id"] if "suggested_base_doc_id" in keys else None,
        suggested_base_confidence=row["suggested_base_confidence"] if "suggested_base_confidence" in keys else None,
        selected_base_doc_id=row["selected_base_doc_id"] if "selected_base_doc_id" in keys else None,
        # Procedencia del plazo — puede no existir en DBs pre-migración 0009.
        deadline_origin=(
            row["deadline_origin"]
            if "deadline_origin" in keys and row["deadline_origin"]
            else "desconocido"
        ),
        deadline_confidence=row["deadline_confidence"] if "deadline_confidence" in keys else None,
        deadline_evidence=row["deadline_evidence"] if "deadline_evidence" in keys else None,
        deadline_source_url=row["deadline_source_url"] if "deadline_source_url" in keys else None,
        # Si el plazo es un suelo — puede no existir en DBs pre-migración 0012.
        # El default es el que NO cambia el comportamiento de antes: sin la
        # columna, un plazo es un plazo.
        deadline_base_estimada=bool(
            row["deadline_base_estimada"] if "deadline_base_estimada" in keys else False
        ),
        # Quién dio el alta — puede no existir en DBs pre-migración 0011. El
        # `or` cubre además la fila que la traiga vacía: sin marca expresa de
        # persona, es material del crawler.
        entry_origin=(
            row["entry_origin"]
            if "entry_origin" in keys and row["entry_origin"]
            else "crawler"
        ),
    )


# Pendiente con el plazo pasado, sea cual sea el origen de la fecha: lo contrario
# de lo que `list_open_undecided` da por abierto, para que el panel y el correo
# coincidan. Un suelo aguanta su margen. Lleva dos parámetros: hoy, dos veces.
_EXPIRED: Final = f"""(
    triaging_status = 'pending'
    AND COALESCE(deadline, '') != ''
    AND date(deadline) < date(?)
    AND (
        COALESCE(deadline_base_estimada, 0) = 0
        OR date(deadline, '+{MARGEN_SUELO_DIAS} days') < date(?)
    )
)"""


class OpportunityRepo:
    """Acceso a opportunities. Idempotente por fingerprint."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def upsert(self, opp: Opportunity) -> tuple[int, bool]:
        """Inserta o actualiza una opportunity. Devuelve (id, is_new)."""
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT id FROM opportunities WHERE fingerprint = ?",
                (opp.fingerprint,),
            )
            existing = await cursor.fetchone()
            is_new = existing is None

            if is_new:
                cursor = await conn.execute(
                    """
                    INSERT INTO opportunities (
                        fingerprint, source, url, title, organism, deadline, amount_eur,
                        raw_text, convocatoria_pdf_path, detected_at,
                        matches_ong_profile, profile_match_reason,
                        is_recurrent, previous_year_match_id, triaging_status,
                        deadline_origin, deadline_confidence, deadline_evidence,
                        deadline_source_url, deadline_base_estimada, entry_origin
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        opp.fingerprint,
                        opp.source,
                        opp.url,
                        opp.title,
                        opp.organism,
                        opp.deadline.isoformat() if opp.deadline else None,
                        opp.amount_eur,
                        opp.raw_text,
                        str(opp.convocatoria_pdf_path) if opp.convocatoria_pdf_path else None,
                        opp.detected_at.isoformat(),
                        int(opp.matches_ong_profile),
                        opp.profile_match_reason,
                        int(opp.is_recurrent),
                        opp.previous_year_match_id,
                        opp.triaging_status,
                        opp.deadline_origin,
                        opp.deadline_confidence,
                        opp.deadline_evidence,
                        opp.deadline_source_url,
                        int(opp.deadline_base_estimada),
                        opp.entry_origin,
                    ),
                )
                opp_id = cursor.lastrowid
            else:
                opp_id = existing["id"]
                # No actualizamos campos críticos en re-detect; solo refrescamos raw_text si lo trae.
                if opp.raw_text:
                    await conn.execute(
                        "UPDATE opportunities SET raw_text = ? WHERE id = ?",
                        (opp.raw_text, opp_id),
                    )

            await conn.commit()
            return int(opp_id), is_new  # type: ignore[arg-type]

    async def get_by_fingerprint(self, fingerprint: str) -> Opportunity | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM opportunities WHERE fingerprint = ?",
                (fingerprint,),
            )
            row = await cursor.fetchone()
            return _row_to_opportunity(row) if row else None

    async def list_pending(self, limit: int = 100) -> list[Opportunity]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM opportunities
                WHERE triaging_status = 'pending' AND matches_ong_profile = 1
                ORDER BY detected_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [_row_to_opportunity(r) for r in rows]

    async def fingerprints_seen(self) -> set[str]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute("SELECT fingerprint FROM opportunities")
            rows = await cursor.fetchall()
            return {r["fingerprint"] for r in rows}

    async def list_filtered(
        self,
        *,
        triaging_status: str | None = None,
        only_matching_profile: bool = True,
        expired: bool | None = None,
        today: date | None = None,
        limit: int | None = 200,
    ) -> list[Opportunity]:
        """El listado del panel, por fecha de detección. Los demás órdenes los pone
        `api.listing`.

        `expired` separa las vencidas: `True` solo esas, `False` todas menos
        esas. Necesita `today`."""
        sql = "SELECT * FROM opportunities WHERE 1=1"
        params: list[Any] = []
        if triaging_status:
            sql += " AND triaging_status = ?"
            params.append(triaging_status)
        if only_matching_profile:
            sql += " AND matches_ong_profile = 1"
        if expired is not None:
            assert today is not None
            sql += f" AND {'' if expired else 'NOT '}{_EXPIRED}"
            params += [today.isoformat()] * 2
        sql += " ORDER BY detected_at DESC LIMIT ?"
        params.append(-1 if limit is None else limit)   # -1: sin tope, en SQLite
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
        return [_row_to_opportunity(r) for r in rows]

    async def list_open_undecided(
        self, *, today: date, limit: int = 500
    ) -> list[Opportunity]:
        """Lo que sigue abierto y la usuaria todavía no ha decidido.

        Es la consulta que le faltaba al correo. Hasta ahora el aviso se
        construía solo con lo descubierto en la pasada, así que una convocatoria
        encontrada el lunes y todavía abierta el viernes dejaba de mencionarse
        sin que nadie la retirara, y lo dado de alta a mano —que por definición
        nunca es «nuevo» en una pasada— no salía jamás.

        Cuatro decisiones que parecen detalles y no lo son:

        - **Sin plazo entra.** `deadline IS NULL` no es «no urgente», es «no
          hemos sabido fecharla», que es exactamente el caso que más ojo humano
          necesita. Esconderlas convertiría un fallo nuestro en un descarte
          silencioso.
        - **Solo `pending`.** El silencio no es un descarte: mientras no toque
          el botón del panel sigue saliendo. En cuanto marca «en proceso» o
          «descartada» desaparece de aquí, que es lo que hace que la sección no
          se vuelva ruido de fondo.
        - **Un SUELO no cierra.** Un `deadline` con `deadline_base_estimada` no
          es la fecha de cierre: se contó desde el alta en el registro BDNS, que
          por el art. 20.8 de la Ley 38/2003 va ANTES de la publicación desde la
          que cuenta el plazo de verdad. Es un límite inferior, y tratarlo como
          cierre es dar por perdida una convocatoria que sigue abierta. Aguantan
          `MARGEN_SUELO_DIAS` más —el peor caso medido del desplazamiento, ver
          la medición en `deadline.model`— y pasado eso sí se retiran: un suelo
          no puede mantener nada abierto para siempre.
        - **El perfil de la fase 1 no filtra.** `matches_ong_profile` es el
          criterio de palabras clave que el gate vino a sustituir, y esta
          consulta lo siguió aplicando sin que nadie lo hubiera validado nunca
          contra él. No aportaba un criterio: aportaba una segunda opinión,
          peor, de un componente jubilado. Medido el 19/08/2026 sobre los 208
          pendientes con veredicto de producción, los dos discrepan en ambas
          direcciones — una con perfil 0 y encaje 0,80 («Mujeres que lideran
          Castilla-La Mancha», fomento del empleo), que el filtro escondía
          mientras el gate decía que encajaba, y 24 con perfil 1 y encaje bajo,
          inocuas porque ahí ya decide el gate. Donde hay veredicto manda el
          gate; donde no lo hay manda `entry_origin`, y ninguno de los dos
          necesita que las palabras clave voten otra vez.

          Quitarlo no ensancha el correo, y conviene saber por qué no: sobre
          producción pasó de 112 filas a 250, y las 138 que entraron se caen
          todas más adelante por el mismo sitio —93 sin veredicto y 45
          descartadas por el gate—, así que la sección se quedó en las mismas
          30 entradas. Las 93 no son nuevas: antes el filtro las escondía antes
          de que nadie llegara a contarlas. Ahora las cuenta `notifier.open_set`,
          que las reparte entre las que tiró el pre-filtro —agregadas por motivo
          en el `log.info` de la pasada— y las que de verdad esperan a alguien,
          que son las únicas que levantan un warning.

        La vigencia se compara contra `today` y NO contra `plazo_vigente` del
        veredicto del gate, que es una foto del día en que se evaluó: corregir
        una fecha al alza tiene que revivir la convocatoria, y con el veredicto
        no revivía.

        El filtro de relevancia (tipo de página, elegibilidad, territorio,
        encaje) NO se hace aquí: vive en `notifier.open_set`, que lo aplica con
        `gate.schema.is_relevant` en vez de reescribir la regla en SQL.

        El `ORDER BY` es solo para que el `LIMIT` corte por lo más cercano y no
        al azar. El orden que se lee en el correo lo pone `ordering.group_open`,
        que es donde está la regla de cómo ordena un suelo; repetirla aquí la
        pondría en dos sitios que hay que acertar a la vez.
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM opportunities
                WHERE triaging_status = 'pending'
                  AND (
                        deadline IS NULL
                     OR deadline = ''
                     OR date(deadline) >= date(?)
                     OR (
                           deadline_base_estimada = 1
                       AND date(deadline, '+' || ? || ' days') >= date(?)
                        )
                  )
                ORDER BY
                    -- Las fechadas primero y por cercanía; las sin fecha al
                    -- final, que es donde las coloca su propio bloque.
                    CASE WHEN deadline IS NULL OR deadline = '' THEN 1 ELSE 0 END,
                    deadline,
                    detected_at DESC
                LIMIT ?
                """,
                (today.isoformat(), MARGEN_SUELO_DIAS, today.isoformat(), limit),
            )
            rows = await cursor.fetchall()
        return [_row_to_opportunity(r) for r in rows]

    async def list_all(self, *, limit: int = 500) -> list[Opportunity]:
        """Todas las opportunities, matcheen el perfil o no. Lo usa
        `reevaluate` para reprocesar lo sembrado con el pipeline nuevo."""
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM opportunities ORDER BY detected_at DESC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        return [_row_to_opportunity(r) for r in rows]

    async def count_expired(
        self, *, today: date, only_matching_profile: bool = False
    ) -> int:
        sql = f"SELECT COUNT(*) FROM opportunities WHERE {_EXPIRED}"
        if only_matching_profile:
            sql += " AND matches_ong_profile = 1"
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, (today.isoformat(),) * 2)
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_by_status(self) -> dict[str, int]:
        sql = (
            "SELECT triaging_status, COUNT(*) AS c FROM opportunities "
            "WHERE matches_ong_profile = 1 GROUP BY triaging_status"
        )
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql)
            rows = await cursor.fetchall()
        return {r["triaging_status"]: r["c"] for r in rows}

    async def update_triage_status(
        self,
        opportunity_id: int,
        status: str,
        *,
        reason: str | None = None,
        note: str | None = None,
    ) -> None:
        """Cambia el estado de triaje y el motivo asociado.

        `reason` y `note` se escriben siempre, también cuando llegan a None: así
        restaurar una convocatoria a 'pending' borra el motivo sin código extra, que
        es lo que se espera al deshacer un descarte.

        No llamar directamente desde rutas ni comandos — usar
        `grant_radar.triage.service.apply_triage`, que además deja constancia en
        `triage_decisions`.
        """
        from datetime import UTC
        from datetime import datetime as _dt

        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE opportunities SET triaging_status = ?, triaging_reason = ?, "
                "triaging_note = ?, triaging_decided_at = ? WHERE id = ?",
                (status, reason, note, _dt.now(UTC).isoformat(), opportunity_id),
            )
            await conn.commit()

    async def update_recurrence(
        self,
        opportunity_id: int,
        *,
        is_recurrent: bool,
        previous_year_match_id: int | None,
    ) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE opportunities SET is_recurrent = ?, previous_year_match_id = ? "
                "WHERE id = ?",
                (int(is_recurrent), previous_year_match_id, opportunity_id),
            )
            await conn.commit()

    async def update_deadline(
        self,
        opportunity_id: int,
        *,
        resolved: ResolvedDeadline,
        replace_deduced: bool = False,
    ) -> bool:
        """Escribe el plazo SOLO si gana en precedencia. Devuelve si escribió.

        La guarda va en el SQL y no en Python a propósito: el mismo plazo lo
        pueden tocar un run del orquestador y el botón del panel, y comparar en
        memoria dejaría una ventana en la que una fecha deducida pisa una
        confirmada a mano. El `CASE` replica `ORIGIN_PRECEDENCE`; si allí se
        añade un origen, aquí también — y con los MISMOS números, porque al
        insertar uno en medio se renumeran los de arriba. El `ELSE 0` cubre los
        valores viejos de la columna: nunca levanta, y lo que no reconoce lo
        deja pisar, que es el lado seguro para un origen que ya no existe.

        `replace_deduced` es para la re-derivación (`resolve-deadlines
        --rederive`), y AÑADE una alternativa a la guarda en vez de quitarla:
        sobre un plazo que dedujo el sistema se escribe aunque el entrante
        tenga menos rango, porque ahí lo guardado no es autoridad —es
        precisamente lo que se está desconfiando—. Sin esto la parte de Python
        no basta: la opp 56 llevaba un periodo de justificación como `texto`
        (3) y la cláusula buena vuelve como `derivado` (2), así que `3 <= 2`
        dejaba la fecha falsa en la base.

        Lo que no cambia es a quién protege: `humano` y `registro` quedan fuera
        del `IN` igual que en `clear_deadline`, y siguen defendidos por el
        `CASE` — un automatismo no pisa el alta manual ni el dato del registro
        ni re-derivando.
        """
        if resolved.fecha is None:
            return False
        precedencia = """(CASE deadline_origin
                          WHEN 'humano' THEN 6 WHEN 'registro' THEN 5
                          WHEN 'registro_texto' THEN 4
                          WHEN 'texto' THEN 3 WHEN 'derivado' THEN 2
                          WHEN 'llm' THEN 1 ELSE 0 END) <= ?"""
        # El `f` interpola literales de este módulo, nunca nada que venga de
        # fuera; los valores siguen yendo por parámetros.
        guarda = (
            f"(deadline_origin IN ({_DEDUCED_ORIGINS_SQL}) OR {precedencia})"
            if replace_deduced
            else precedencia
        )
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                f"""
                UPDATE opportunities
                   SET deadline = ?, deadline_origin = ?, deadline_confidence = ?,
                       deadline_evidence = ?, deadline_source_url = ?,
                       deadline_base_estimada = ?, deadline_resolved_at = ?
                 WHERE id = ?
                   AND {guarda}
                """,
                (
                    resolved.fecha.isoformat(),
                    resolved.origen,
                    resolved.confianza,
                    resolved.evidencia or None,
                    resolved.fuente_url,
                    # Va con la fecha, en el mismo UPDATE y sin condición aparte:
                    # es un atributo DE ESTA fecha, no un estado de la fila.
                    # Escribir una fecha nueva dejando la marca anterior mezclaría
                    # dos resoluciones — el suelo de la de ayer sobre la firme de
                    # hoy, o al revés, que es peor.
                    int(resolved.base_estimada),
                    datetime.now(UTC).isoformat(),
                    opportunity_id,
                    resolved.rank,
                ),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def release_human_deadline(self, opportunity_id: int) -> bool:
        """Deshace una fecha puesta o confirmada a mano. Solo desde el panel: es
        la única vía que puede quitar un `humano`, y la pulsa una persona."""
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                UPDATE opportunities
                   SET deadline = NULL, deadline_origin = 'desconocido',
                       deadline_confidence = NULL, deadline_evidence = NULL,
                       deadline_source_url = NULL, deadline_base_estimada = 0,
                       deadline_resolved_at = ?
                 WHERE id = ? AND deadline_origin = 'humano'
                """,
                (datetime.now(UTC).isoformat(), opportunity_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def clear_deadline(self, opportunity_id: int) -> bool:
        """Retira un plazo DEDUCIDO. Devuelve si borró algo.

        Existe porque arreglar el catálogo no bastaba: `better` conserva la fecha
        guardada mientras el candidato nuevo no la supere, y `update_deadline` no
        escribe nunca un NULL, así que una fecha escrita por una versión con un
        fallo se quedaba para siempre — cuatro periodos de ejecución colados como
        plazos sobrevivieron a las guardas que los habrían impedido.

        La condición es la misma que gobierna las sobreescrituras, aplicada al
        caso de quedarse sin fecha: solo se toca lo que dedujo el sistema. Un
        plazo `humano` o `registro` no lo borra ningún automatismo. El `IN` sale
        de `DEDUCED_ORIGINS`; `registro_texto` entra ahí porque la fecha la
        calculamos nosotros (o la copiamos sin abrir las bases), y si no
        estuviera, un plazo malo de esa fuente no habría forma de retirarlo.

        No es destructivo en la práctica: el valor es re-derivable, así que si se
        retira por un fallo pasajero la siguiente resolución lo vuelve a poner.
        Lo que se pierde es un día de fecha en pantalla, que es exactamente el
        estado «sin confirmar» que el proyecto da por bueno.
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                f"""
                UPDATE opportunities
                   SET deadline = NULL, deadline_origin = 'desconocido',
                       deadline_confidence = NULL, deadline_evidence = NULL,
                       deadline_source_url = NULL, deadline_base_estimada = 0,
                       deadline_resolved_at = ?
                 WHERE id = ?
                   AND deadline_origin IN ({_DEDUCED_ORIGINS_SQL})
                """,
                (datetime.now(UTC).isoformat(), opportunity_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def update_suggested_base(
        self,
        opportunity_id: int,
        *,
        base_doc_id: int | None,
        confidence: str,
    ) -> None:
        """Setea la memoria base sugerida automáticamente por el sistema."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE opportunities SET suggested_base_doc_id = ?, "
                "suggested_base_confidence = ? WHERE id = ?",
                (base_doc_id, confidence, opportunity_id),
            )
            await conn.commit()

    async def update_selected_base(
        self,
        opportunity_id: int,
        *,
        base_doc_id: int | None,
    ) -> None:
        """Override manual del usuario desde el dashboard."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE opportunities SET selected_base_doc_id = ? WHERE id = ?",
                (base_doc_id, opportunity_id),
            )
            await conn.commit()

    async def get_by_id(self, opportunity_id: int) -> Opportunity | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM opportunities WHERE id = ?",
                (opportunity_id,),
            )
            row = await cursor.fetchone()
            return _row_to_opportunity(row) if row else None


class StarterDocRepo:
    """Persistencia de starter docs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def insert(self, starter: Any) -> int:
        """Inserta un StarterDoc en SQLite. Acepta el dataclass o un dict
        compatible con su shape."""
        from datetime import UTC
        from datetime import datetime as _dt

        # Soporte tanto para dataclass como para dict.
        get = (lambda k, default=None: getattr(starter, k, default)) if not isinstance(starter, dict) else starter.get
        opp_id = get("opportunity_id")
        mode = get("mode")
        base_doc_id = get("base_document_id")
        docx_path = get("docx_path")
        sections = get("sections_to_modify", []) or []
        refs = get("references_used", []) or []
        diff = get("diff_summary")
        status = get("status", "ready")
        generated_at = get("generated_at") or _dt.now(UTC)

        diff_json: str | None = None
        if diff is not None:
            from dataclasses import asdict, is_dataclass

            if is_dataclass(diff):
                diff_payload = asdict(diff)
            elif isinstance(diff, dict):
                diff_payload = diff
            else:
                diff_payload = {"summary_human": str(diff)}
            # Las dataclasses con `date` no son JSON-serializables por defecto.
            diff_json = json.dumps(diff_payload, ensure_ascii=False, default=str)

        refs_payload: list[dict[str, Any]] = []
        for hit in refs:
            if hasattr(hit, "chunk_id"):
                refs_payload.append(
                    {
                        "chunk_id": hit.chunk_id,
                        "document_id": hit.document_id,
                        "section_label": hit.section_label,
                        "score": hit.bm25_score,
                    }
                )
            elif isinstance(hit, dict):
                refs_payload.append(hit)

        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO starter_docs (
                    opportunity_id, mode, base_document_id, docx_path,
                    sections_to_modify_json, references_used_json,
                    diff_summary_json, status, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opp_id,
                    mode,
                    base_doc_id,
                    str(docx_path),
                    json.dumps(sections, ensure_ascii=False),
                    json.dumps(refs_payload, ensure_ascii=False),
                    diff_json,
                    status,
                    generated_at.isoformat(),
                ),
            )
            await conn.commit()
            return int(cursor.lastrowid)  # type: ignore[arg-type]

    async def list_by_opportunity(self, opportunity_id: int) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM starter_docs WHERE opportunity_id = ? ORDER BY id DESC",
                (opportunity_id,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_by_id(self, starter_id: int) -> dict[str, Any] | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM starter_docs WHERE id = ?",
                (starter_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_status(self, starter_id: int, status: str) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE starter_docs SET status = ? WHERE id = ?",
                (status, starter_id),
            )
            await conn.commit()


class NotificationRepo:
    """Log de notificaciones enviadas."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def record(
        self,
        *,
        opportunity_id: int | None,
        kind: str,
        channel: str,
        payload: dict[str, Any],
        status: str,
        error_message: str | None = None,
    ) -> int:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO notifications (
                    opportunity_id, kind, channel, payload_json, status, error_message, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opportunity_id,
                    kind,
                    channel,
                    json.dumps(payload, ensure_ascii=False),
                    status,
                    error_message,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await conn.commit()
            return int(cursor.lastrowid)  # type: ignore[arg-type]

    async def count_today(self, kind: str | None = None) -> int:
        async with connect(self.db_path) as conn:
            query = "SELECT COUNT(*) AS c FROM notifications WHERE date(sent_at) = date('now')"
            params: tuple[Any, ...] = ()
            if kind:
                query += " AND kind = ?"
                params = (kind,)
            cursor = await conn.execute(query, params)
            row = await cursor.fetchone()
            return int(row["c"]) if row else 0


class DraftRunRepo:
    """Persistencia de runs del drafter (M8). Cada llamada al pipeline LLM crea
    un registro con status running → ok|error y métricas agregadas."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def create(
        self,
        *,
        opp_id: int,
        base_doc_id: int | None,
        base_doc_confidence: str,
        model: str,
        prompt_version: str = "v1",
    ) -> int:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO draft_runs
                (opp_id, base_doc_id, base_doc_confidence, started_at, status,
                 model, prompt_version)
                VALUES (?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    opp_id,
                    base_doc_id,
                    base_doc_confidence,
                    datetime.now(UTC).isoformat(),
                    model,
                    prompt_version,
                ),
            )
            await conn.commit()
            return int(cursor.lastrowid)  # type: ignore[arg-type]

    async def finish(
        self,
        run_id: int,
        *,
        status: str,
        output_path: str | None = None,
        error: str | None = None,
        n_sections_total: int | None = None,
        n_sections_proposed: int | None = None,
        n_sections_kept: int | None = None,
        latency_seconds: float | None = None,
    ) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                UPDATE draft_runs
                SET finished_at = ?, status = ?, output_path = ?, error = ?,
                    n_sections_total = ?, n_sections_proposed = ?,
                    n_sections_kept = ?, latency_seconds = ?
                WHERE id = ?
                """,
                (
                    datetime.now(UTC).isoformat(),
                    status,
                    output_path,
                    error,
                    n_sections_total,
                    n_sections_proposed,
                    n_sections_kept,
                    latency_seconds,
                    run_id,
                ),
            )
            await conn.commit()

    async def get_latest_for_opp(self, opp_id: int) -> dict[str, Any] | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM draft_runs WHERE opp_id = ? "
                "ORDER BY started_at DESC LIMIT 1",
                (opp_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def is_running_for_opp(self, opp_id: int) -> bool:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM draft_runs WHERE opp_id = ? AND status = 'running' "
                "ORDER BY started_at DESC LIMIT 1",
                (opp_id,),
            )
            return (await cursor.fetchone()) is not None


class DraftSectionProposalRepo:
    """Propuestas individuales por sección dentro de un draft_run."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def create(
        self,
        *,
        run_id: int,
        section_label: str,
        action: str,
        reason: str,
        original_chars: int,
        proposed_chars: int,
    ) -> int:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO draft_section_proposals
                (run_id, section_label, action, reason, original_chars, proposed_chars)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, section_label, action, reason, original_chars, proposed_chars),
            )
            await conn.commit()
            return int(cursor.lastrowid)  # type: ignore[arg-type]

    async def list_by_run(self, run_id: int) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM draft_section_proposals WHERE run_id = ? "
                "ORDER BY id ASC",
                (run_id,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def update_outcome(self, proposal_id: int, outcome: str) -> None:
        """Llamado por la reingesta de Memorias-finalizadas (sesión 3)."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE draft_section_proposals "
                "SET outcome = ?, outcome_detected_at = ? WHERE id = ?",
                (outcome, datetime.now(UTC).isoformat(), proposal_id),
            )
            await conn.commit()

    async def update_outcome_with_ratio(
        self,
        proposal_id: int,
        *,
        outcome: str,
        ratio: float,
    ) -> None:
        """Versión enriquecida: guarda outcome categórico + ratio continuo."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE draft_section_proposals "
                "SET outcome = ?, text_similarity_ratio = ?, outcome_detected_at = ? "
                "WHERE id = ?",
                (outcome, ratio, datetime.now(UTC).isoformat(), proposal_id),
            )
            await conn.commit()


class DraftTelemetryRepo:
    """Persiste textos completos (input + output LLM + finalized) por propuesta.

    Solo se usa cuando settings.drafter_telemetry=True. Cuando off, las inserts
    se omiten y la tabla queda vacía. Las /metrics y /admin/drafter-stats no
    leen de aquí — solo de los agregados de draft_section_proposals.

    El uso real es offline: SQLite directo desde el server para extraer
    triples (input, output, finalized) y alimentar DSPy o few-shot.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def insert(
        self,
        *,
        proposal_id: int,
        original_section_text: str,
        convo_diff_snapshot: str | None,
        user_prompt: str | None,
        system_prompt_version: str,
        raw_llm_output: str | None,
        proposed_text: str | None,
        model: str,
        eval_count: int | None,
        prompt_eval_count: int | None,
        latency_seconds: float | None,
    ) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO draft_telemetry
                (proposal_id, original_section_text, convo_diff_snapshot,
                 user_prompt, system_prompt_version, raw_llm_output, proposed_text,
                 model, eval_count, prompt_eval_count, latency_seconds, captured_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    original_section_text,
                    convo_diff_snapshot,
                    user_prompt,
                    system_prompt_version,
                    raw_llm_output,
                    proposed_text,
                    model,
                    eval_count,
                    prompt_eval_count,
                    latency_seconds,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await conn.commit()

    async def update_finalized(
        self,
        proposal_id: int,
        finalized_section_text: str,
    ) -> None:
        """Llamado desde analyze_outcomes — añade el ground truth."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE draft_telemetry SET finalized_section_text = ? "
                "WHERE proposal_id = ?",
                (finalized_section_text, proposal_id),
            )
            await conn.commit()

    async def get(self, proposal_id: int) -> dict[str, Any] | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM draft_telemetry WHERE proposal_id = ?",
                (proposal_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None


class GateVerdictRepo:
    """Veredictos del gate único. Un veredicto por opportunity: el último gana,
    de forma que `reevaluate` puede re-correr sobre lo ya sembrado."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def upsert(self, opportunity_id: int, verdict: GateVerdict) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO gate_verdicts (
                    opportunity_id, tipo_pagina, elegible, territorio_aplica,
                    plazo_vigente, encaje_perfil, titulo_limpio, deadline_iso,
                    resumen_1_linea, origen, modelo, evaluated_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(opportunity_id) DO UPDATE SET
                    tipo_pagina = excluded.tipo_pagina,
                    elegible = excluded.elegible,
                    territorio_aplica = excluded.territorio_aplica,
                    plazo_vigente = excluded.plazo_vigente,
                    encaje_perfil = excluded.encaje_perfil,
                    titulo_limpio = excluded.titulo_limpio,
                    deadline_iso = excluded.deadline_iso,
                    resumen_1_linea = excluded.resumen_1_linea,
                    origen = excluded.origen,
                    modelo = excluded.modelo,
                    evaluated_at = excluded.evaluated_at,
                    raw_json = excluded.raw_json
                """,
                (
                    opportunity_id,
                    verdict.tipo_pagina,
                    int(verdict.elegible_entidades_sin_animo_lucro),
                    int(verdict.territorio_aplica),
                    int(verdict.plazo_vigente),
                    float(verdict.encaje_perfil),
                    verdict.titulo_limpio,
                    verdict.deadline_iso,
                    verdict.resumen_1_linea,
                    verdict.origen,
                    verdict.modelo,
                    datetime.now(UTC).isoformat(),
                    verdict.to_json(),
                ),
            )
            await conn.commit()

    async def get(self, opportunity_id: int) -> GateVerdict | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM gate_verdicts WHERE opportunity_id = ?",
                (opportunity_id,),
            )
            row = await cursor.fetchone()
        return _row_to_verdict(row) if row else None

    async def get_many(self, opportunity_ids: Sequence[int]) -> dict[int, GateVerdict]:
        """Veredictos de varias opportunities de una tacada.

        Existe para que el panel filtre llamando a `is_notifiable` en vez de
        reescribir la regla en SQL. Aquí vivía un `count_notifiable` que
        repetía los cuatro booleanos a mano y se quedó sin el umbral de encaje
        el día que este entró: la regla debe estar en un solo sitio.
        """
        ids = [int(i) for i in opportunity_ids]
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                f"SELECT * FROM gate_verdicts WHERE opportunity_id IN ({placeholders})",
                tuple(ids),
            )
            rows = await cursor.fetchall()
        return {int(r["opportunity_id"]): _row_to_verdict(r) for r in rows}


def _row_to_verdict(row: aiosqlite.Row) -> GateVerdict:
    return GateVerdict(
        item_id=str(row["opportunity_id"]),
        tipo_pagina=row["tipo_pagina"],
        elegible_entidades_sin_animo_lucro=bool(row["elegible"]),
        territorio_aplica=bool(row["territorio_aplica"]),
        plazo_vigente=bool(row["plazo_vigente"]),
        encaje_perfil=float(row["encaje_perfil"]),
        titulo_limpio=row["titulo_limpio"] or "",
        deadline_iso=row["deadline_iso"],
        resumen_1_linea=row["resumen_1_linea"] or "",
        origen=row["origen"] or "llm",
        modelo=row["modelo"],
    )


class TriageDecisionRepo:
    """Registro append-only de las decisiones de triaje.

    Cada fila congela el veredicto del gate tal y como estaba al decidir. Ese
    snapshot es el motivo de existir de la tabla: `gate_verdicts` se sobreescribe
    por UPSERT en cada `reevaluate`, así que cruzar decisiones contra el veredicto
    vigente mide el gate de hoy contra decisiones de ayer, y el día que se cambia el
    prompt para mejorarlo se pierde la medida de si mejoró.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def record(
        self,
        *,
        opportunity_id: int,
        status: str,
        reason: str | None = None,
        note: str | None = None,
        verdict: GateVerdict | None = None,
    ) -> None:
        """Añade una decisión. Nunca actualiza: el historial es el dato."""
        async with connect(self.db_path) as conn:
            # `evaluated_at` no viaja en GateVerdict (lo pone el upsert), así que se
            # lee aquí. Sirve para saber si el veredicto ya estaba rancio cuando ella
            # decidió, que es distinto de cuándo se decidió.
            gate_evaluated_at: str | None = None
            if verdict is not None:
                cursor = await conn.execute(
                    "SELECT evaluated_at FROM gate_verdicts WHERE opportunity_id = ?",
                    (opportunity_id,),
                )
                row = await cursor.fetchone()
                gate_evaluated_at = row["evaluated_at"] if row else None

            await conn.execute(
                """
                INSERT INTO triage_decisions (
                    opportunity_id, status, reason, note, decided_at,
                    gate_encaje_perfil, gate_tipo_pagina, gate_elegible,
                    gate_territorio_aplica, gate_plazo_vigente, gate_modelo,
                    gate_evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opportunity_id,
                    status,
                    reason,
                    note,
                    datetime.now(UTC).isoformat(),
                    float(verdict.encaje_perfil) if verdict else None,
                    verdict.tipo_pagina if verdict else None,
                    int(verdict.elegible_entidades_sin_animo_lucro) if verdict else None,
                    int(verdict.territorio_aplica) if verdict else None,
                    int(verdict.plazo_vigente) if verdict else None,
                    verdict.modelo if verdict else None,
                    gate_evaluated_at,
                ),
            )
            await conn.commit()

    async def list_by_opportunity(self, opportunity_id: int) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM triage_decisions WHERE opportunity_id = ? "
                "ORDER BY id ASC",
                (opportunity_id,),
            )
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def list_for_stats(
        self, *, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Una fila por convocatoria, con su última decisión y el encaje del gate.

        Devuelve el encaje congelado y el vigente por separado para que la capa de
        estadísticas pueda preferir el primero y avisar cuando solo hay el segundo.

        Se dejan fuera las que siguen pendientes y nunca casaron con el perfil: la
        usuaria no llegó a verlas, así que contarlas como «sin decidir» solo
        engordaría el denominador con ruido.
        """
        sql = """
            SELECT
                o.id                  AS opportunity_id,
                o.title               AS title,
                o.triaging_status     AS status,
                o.triaging_reason     AS current_reason,
                o.triaging_decided_at AS current_decided_at,
                d.reason              AS snapshot_reason,
                d.decided_at          AS snapshot_decided_at,
                d.gate_encaje_perfil  AS snapshot_encaje,
                v.encaje_perfil       AS current_encaje
            FROM opportunities o
            LEFT JOIN triage_decisions d
                   ON d.id = (
                       SELECT MAX(t.id) FROM triage_decisions t
                       WHERE t.opportunity_id = o.id
                   )
            LEFT JOIN gate_verdicts v ON v.opportunity_id = o.id
            WHERE (o.triaging_status != 'pending' OR o.matches_ong_profile = 1)
        """
        params: list[Any] = []
        if since is not None:
            # Las pendientes no tienen fecha de decisión, así que un --since las
            # excluye por definición. Es lo correcto: se está acotando una ventana
            # de decisiones, no de convocatorias.
            sql += (
                " AND COALESCE(d.decided_at, o.triaging_decided_at) IS NOT NULL"
                " AND COALESCE(d.decided_at, o.triaging_decided_at) >= ?"
            )
            params.append(since.isoformat())
        sql += " ORDER BY o.id ASC"

        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]


class DeadlineFeedbackRepo:
    """Juicios de la usuaria sobre el plazo que le mostramos.

    Es la única forma de saber si el catálogo de regex y el respaldo LLM
    aciertan. Sin esta tabla, ajustar sus guardas se haría a ojo — que es
    exactamente cómo se llegó a mandar 24 avisos sin fecha.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def record(
        self,
        opportunity_id: int,
        *,
        veredicto: str,
        deadline_juzgado: date | None,
        origen_juzgado: DeadlineOrigin,
        confianza_juzgada: float | None,
        fecha_real: date | None = None,
    ) -> None:
        """Registra un juicio con la foto de lo que la persona tenía delante.

        `deadline_juzgado` y `origen_juzgado` son los que se le mostraron, NO
        los resultantes: si se guardara el resultado, un «sí, correcto» quedaría
        contabilizado como acierto del origen `humano` que él mismo acaba de
        crear, y la precisión de cada fuente saldría siempre del 100%.
        """
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO deadline_feedback (
                    opportunity_id, veredicto, deadline_juzgado, origen_juzgado,
                    confianza_juzgada, fecha_real, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opportunity_id,
                    veredicto,
                    deadline_juzgado.isoformat() if deadline_juzgado else None,
                    origen_juzgado,
                    confianza_juzgada,
                    fecha_real.isoformat() if fecha_real else None,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await conn.commit()

    async def forget(self, opportunity_id: int) -> None:
        """Olvida los juicios de una convocatoria: fueron una equivocación, y
        contados falsearían el acierto de cada fuente."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                "DELETE FROM deadline_feedback WHERE opportunity_id = ?",
                (opportunity_id,),
            )
            await conn.commit()

    async def precision_by_origin(self) -> list[dict[str, Any]]:
        """Acierto por procedencia. La consulta que justifica el botón."""
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT origen_juzgado,
                       COUNT(*) AS juicios,
                       SUM(CASE WHEN veredicto = 'correcto' THEN 1 ELSE 0 END) AS aciertos
                  FROM deadline_feedback
                 GROUP BY origen_juzgado
                 ORDER BY juicios DESC
                """
            )
            rows = await cursor.fetchall()
        return [
            {
                "origen": row["origen_juzgado"],
                "juicios": row["juicios"],
                "aciertos": row["aciertos"],
                "acierto": (row["aciertos"] / row["juicios"]) if row["juicios"] else 0.0,
            }
            for row in rows
        ]

    async def list_for_opportunity(self, opportunity_id: int) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM deadline_feedback WHERE opportunity_id = ? "
                "ORDER BY id DESC",
                (opportunity_id,),
            )
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]


class WatcherStateRepo:
    """Estado de cada watcher de financiador privado.

    Guarda el hash de la última versión vista y, sobre todo, **la URL que de
    verdad funciona** (`resolved_url`): la del YAML es solo la semilla, porque
    las convocatorias cambian de dirección entre ediciones.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def get_hash(self, key: str) -> str | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT content_hash FROM watcher_state WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
        return row["content_hash"] if row else None

    async def get(self, key: str) -> dict[str, Any] | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM watcher_state WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def record(
        self,
        key: str,
        *,
        url: str,
        content_hash: str | None,
        changed: bool,
        http_status: int | None = None,
        error: str | None = None,
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        failed = error is not None
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO watcher_state (
                    key, url, content_hash, last_checked_at, last_changed_at,
                    http_status, error, consecutive_failures
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    url = excluded.url,
                    content_hash = coalesce(excluded.content_hash, watcher_state.content_hash),
                    last_checked_at = excluded.last_checked_at,
                    last_changed_at = CASE WHEN ? THEN excluded.last_checked_at
                                           ELSE watcher_state.last_changed_at END,
                    http_status = excluded.http_status,
                    error = excluded.error,
                    consecutive_failures = CASE WHEN ?
                        THEN watcher_state.consecutive_failures + 1 ELSE 0 END
                """,
                (
                    key,
                    url,
                    content_hash,
                    now_iso,
                    now_iso if changed else None,
                    http_status,
                    error,
                    int(failed),
                    int(changed),
                    int(failed),
                ),
            )
            await conn.commit()

    async def set_resolved_url(self, key: str, url: str) -> None:
        """Fija la URL efectiva tras un re-descubrimiento y limpia el hash: la
        página es otra, así que su hash anterior ya no significa nada."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                UPDATE watcher_state
                SET resolved_url = ?, content_hash = NULL,
                    consecutive_failures = 0,
                    last_rediscovery_at = ?
                WHERE key = ?
                """,
                (url, datetime.now(UTC).isoformat(), key),
            )
            await conn.commit()

    async def mark_rediscovery_attempt(self, key: str) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE watcher_state SET last_rediscovery_at = ? WHERE key = ?",
                (datetime.now(UTC).isoformat(), key),
            )
            await conn.commit()

    async def list_all(self) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute("SELECT * FROM watcher_state ORDER BY key")
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]


class DOCMSumarioRepo:
    """Archivo del índice diario del DOCM. Ver `0010_docm_sumario.sql`.

    Guarda el boletín según llega. Aunque `cambiarBoletin.do` permita
    reconstruir hacia atrás, lo ya recogido sobrevive a que JCCM cambie la URL
    o el HTML — y responde gratis a «¿qué día se publicó esto?», que es lo que
    `deadline` resuelve hoy con una búsqueda LLM.
    """

    # Cuánto se retiene. La ventana en la que una fecha de publicación puede
    # cambiar un plazo es `publication.MAX_AGE_DAYS` (180 días): más allá, ningún
    # plazo contado desde ella sigue abierto. 400 da margen de sobra sobre eso y
    # además cubre un ciclo anual completo, que es lo que necesita el
    # clasificador de recurrencias para comparar una convocatoria con su edición
    # del año anterior. El coste no es el criterio: son ~250 boletines al año a
    # ~6 KB, del orden de 1,5 MB/año.
    RETENTION_DAYS = 400

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def save(
        self,
        *,
        fecha: date,
        numero: str | None,
        url: str,
        entries: list[dict[str, str]],
    ) -> None:
        """Archiva (o reemplaza) el sumario de un día y purga lo caducado."""
        async with connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO docm_sumario (
                    fecha, numero, url, n_disposiciones, disposiciones, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fecha) DO UPDATE SET
                    numero = excluded.numero,
                    url = excluded.url,
                    n_disposiciones = excluded.n_disposiciones,
                    disposiciones = excluded.disposiciones,
                    fetched_at = excluded.fetched_at
                """,
                (
                    fecha.isoformat(),
                    numero,
                    url,
                    len(entries),
                    json.dumps(entries, ensure_ascii=False),
                    datetime.now(UTC).isoformat(),
                ),
            )
            await conn.execute(
                "DELETE FROM docm_sumario WHERE fecha < ?",
                ((fecha - timedelta(days=self.RETENTION_DAYS)).isoformat(),),
            )
            await conn.commit()

    async def get(self, fecha: date) -> dict[str, Any] | None:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM docm_sumario WHERE fecha = ?", (fecha.isoformat(),)
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        data = dict(row)
        data["disposiciones"] = json.loads(data["disposiciones"])
        return data

    async def fechas_archivadas(self) -> list[date]:
        """Los días que constan, en orden. Sirve para ver el agujero que queda."""
        async with connect(self.db_path) as conn:
            cursor = await conn.execute("SELECT fecha FROM docm_sumario ORDER BY fecha")
            rows = await cursor.fetchall()
        return [date.fromisoformat(r["fecha"]) for r in rows]

    async def disposiciones(
        self, *, desde: date, hasta: date
    ) -> list[tuple[date, list[dict[str, str]]]]:
        """El índice completo de un tramo, día a día y en orden.

        Lo consume `deadline.archive` para cruzar una convocatoria del registro
        contra el sumario en el que se publicó. Va por tramo y no por día porque
        el cruce no sabe de antemano qué día busca — es justo lo que averigua—, y
        va en una sola consulta porque si no serían 180 aperturas de la base por
        convocatoria.
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT fecha, disposiciones FROM docm_sumario "
                "WHERE fecha BETWEEN ? AND ? ORDER BY fecha",
                (desde.isoformat(), hasta.isoformat()),
            )
            rows = await cursor.fetchall()
        return [
            (date.fromisoformat(r["fecha"]), json.loads(r["disposiciones"]))
            for r in rows
        ]

    async def find_publication_date(self, disposicion_url: str) -> date | None:
        """En qué día del archivo aparece esa disposición.

        La respuesta determinista a la pregunta que `deadline/publication.py`
        resuelve hoy con una búsqueda LLM, para lo que esté archivado.
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT fecha FROM docm_sumario WHERE disposiciones LIKE ? "
                "ORDER BY fecha LIMIT 1",
                (f"%{disposicion_url}%",),
            )
            row = await cursor.fetchone()
        return date.fromisoformat(row["fecha"]) if row else None
