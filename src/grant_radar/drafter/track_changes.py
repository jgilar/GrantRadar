"""Generación de DOCX con Track Changes nativos de Word (revisiones).

Word representa Track Changes como elementos OOXML:
  <w:ins w:id="1" w:author="..." w:date="...">
     <w:r><w:t>texto insertado</w:t></w:r>
  </w:ins>
  <w:del w:id="2" w:author="..." w:date="...">
     <w:r><w:delText>texto borrado</w:delText></w:r>
  </w:del>

`python-docx` no expone API directa para esto, así que manipulamos lxml
directamente sobre el `_element` de cada párrafo.

Estrategia para nuestro caso:
- Por cada SectionEdit con action="replace" y `replacement_pairs=[(OLD, NEW), ...]`:
  - Buscar en los párrafos del DOCX el primer `<w:p>` cuyo texto contenga OLD.
  - Marcar ese párrafo entero como deletion (envolver runs en `<w:del>` y
    convertir `<w:t>` → `<w:delText>`).
  - Insertar inmediatamente después un nuevo párrafo con NEW dentro de `<w:ins>`.

Robustez:
- Si OLD no se encuentra, se loggea y se omite la pareja (no se rompe).
- Comparaciones con normalización de whitespace + lowercase para tolerar
  diferencias triviales.
- El DOCX resultante se puede reabrir con `python-docx` para validación.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from docx import Document
from lxml import etree

if TYPE_CHECKING:
    from grant_radar.drafter.section_editor import SectionEdit

log = structlog.get_logger(__name__)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
NSMAP = {"w": W_NS}

DEFAULT_AUTHOR = "GrantRadar-bot"


def _normalize(text: str) -> str:
    """Normaliza whitespace y case para comparación robusta."""
    return re.sub(r"\s+", " ", text).strip().lower()


def _paragraph_text(p_element) -> str:
    """Extrae el texto plano de un <w:p>, concatenando todos los <w:t>."""
    parts = []
    for t in p_element.iter(f"{W}t"):
        parts.append(t.text or "")
    return "".join(parts)


def _find_paragraph_with(p_elements: list, needle: str):
    """Devuelve el primer párrafo cuyo texto normalizado contiene el needle
    normalizado, o None si no encuentra ninguno."""
    needle_norm = _normalize(needle)
    if not needle_norm:
        return None
    for p in p_elements:
        if needle_norm in _normalize(_paragraph_text(p)):
            return p
    return None


def _wrap_paragraph_as_deletion(
    p_element, *, rev_id: int, author: str, date_iso: str
) -> None:
    """Mutate p_element: envuelve todos sus runs en `<w:del>` y convierte
    `<w:t>` → `<w:delText>` para que Word los renderice tachados."""
    runs = list(p_element.findall(f"{W}r"))
    if not runs:
        return

    # Reemplaza w:t -> w:delText dentro de cada run
    for r in runs:
        for t in r.findall(f"{W}t"):
            del_t = etree.SubElement(r, f"{W}delText")
            del_t.text = t.text
            # Preserva el atributo xml:space="preserve" si existía
            xml_space = t.get(
                "{http://www.w3.org/XML/1998/namespace}space"
            )
            if xml_space:
                del_t.set(
                    "{http://www.w3.org/XML/1998/namespace}space", xml_space
                )
            r.remove(t)

    # Crea <w:del> y mueve los runs dentro
    del_elem = etree.SubElement(p_element, f"{W}del")
    del_elem.set(f"{W}id", str(rev_id))
    del_elem.set(f"{W}author", author)
    del_elem.set(f"{W}date", date_iso)
    for r in runs:
        p_element.remove(r)
        del_elem.append(r)
    # Mueve el <w:del> al inicio del párrafo (después de <w:pPr> si existe)
    p_pr = p_element.find(f"{W}pPr")
    if p_pr is not None:
        p_pr.addnext(del_elem)
    else:
        # ya está al final; lo movemos al principio
        p_element.remove(del_elem)
        p_element.insert(0, del_elem)


def _build_inserted_paragraph(
    template_p_element,
    text: str,
    *,
    rev_id: int,
    author: str,
    date_iso: str,
):
    """Construye un nuevo `<w:p>` con `text` envuelto en `<w:ins>`.

    Usa el `<w:pPr>` del párrafo plantilla (si tiene) para preservar el estilo.
    """
    new_p = etree.SubElement(
        etree.Element(f"{W}body", nsmap=NSMAP),  # parent dummy
        f"{W}p",
    )
    # Copiamos pPr del original para conservar estilo (Heading X, Normal, etc.)
    p_pr_orig = template_p_element.find(f"{W}pPr") if template_p_element is not None else None
    if p_pr_orig is not None:
        new_p.append(deepcopy(p_pr_orig))

    ins = etree.SubElement(new_p, f"{W}ins")
    ins.set(f"{W}id", str(rev_id))
    ins.set(f"{W}author", author)
    ins.set(f"{W}date", date_iso)

    run = etree.SubElement(ins, f"{W}r")
    t = etree.SubElement(run, f"{W}t")
    t.text = text
    t.set(
        "{http://www.w3.org/XML/1998/namespace}space",
        "preserve",
    )
    return new_p


def apply_track_changes(
    base_docx_path: Path,
    edits: list[SectionEdit],
    output_path: Path,
    *,
    author: str = DEFAULT_AUTHOR,
) -> dict[str, int]:
    """Aplica los `edits` como Track Changes sobre el DOCX base, guarda el
    resultado en `output_path`. Devuelve un dict con métricas:
      {"applied": n, "skipped_no_match": n, "kept": n}
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document(str(base_docx_path))

    body = doc.element.body
    all_paragraphs = list(body.findall(f"{W}p"))

    rev_id = 1
    date_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    metrics = {"applied": 0, "skipped_no_match": 0, "kept": 0}

    for edit in edits:
        if edit.action == "keep":
            metrics["kept"] += 1
            continue
        if edit.action != "replace" or not edit.replacement_pairs:
            continue

        for old_text, new_text in edit.replacement_pairs:
            target_p = _find_paragraph_with(all_paragraphs, old_text)
            if target_p is None:
                metrics["skipped_no_match"] += 1
                log.info(
                    "drafter.track_changes.skip_no_match",
                    section_label=edit.section_label,
                    old_text_excerpt=old_text[:80],
                )
                continue

            # 1) Inserta el nuevo párrafo justo después (antes de marcar el viejo
            #    como deletion para no perder la referencia).
            new_p = _build_inserted_paragraph(
                target_p,
                new_text,
                rev_id=rev_id,
                author=author,
                date_iso=date_iso,
            )
            target_p.addnext(new_p)
            rev_id += 1

            # 2) Marca el original como deletion
            _wrap_paragraph_as_deletion(
                target_p, rev_id=rev_id, author=author, date_iso=date_iso
            )
            rev_id += 1

            metrics["applied"] += 1

            # Refresca lista de párrafos por si las mutaciones reordenaron índices
            all_paragraphs = list(body.findall(f"{W}p"))

    doc.save(str(output_path))
    log.info(
        "drafter.track_changes.done",
        output_path=str(output_path),
        **metrics,
    )
    return metrics
