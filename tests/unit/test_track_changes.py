"""Tests del módulo track_changes (M8): manipulación OOXML para Word revisions."""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from lxml import etree

from grant_radar.drafter.section_editor import SectionEdit
from grant_radar.drafter.track_changes import (
    NSMAP,
    W,
    apply_track_changes,
)


def _build_test_docx(path: Path) -> None:
    """Construye un DOCX trivial con secciones identificables para los tests."""
    doc = Document()
    doc.add_heading("Datos de la entidad", level=1)
    doc.add_paragraph("La asociación Ejemplo es una entidad sin ánimo de lucro.")
    doc.add_heading("Presupuesto", level=1)
    doc.add_paragraph("El proyecto tiene un presupuesto de 100.000 euros.")
    doc.add_paragraph("Las partidas son: personal, material y dietas.")
    doc.add_heading("Objetivos", level=1)
    doc.add_paragraph("Atender a 200 menores en situación de vulnerabilidad.")
    doc.save(str(path))


@pytest.fixture
def base_docx(tmp_path: Path) -> Path:
    p = tmp_path / "base.docx"
    _build_test_docx(p)
    return p


def test_keep_only_makes_no_changes(base_docx: Path, tmp_path: Path) -> None:
    """Si todas las edits son 'keep', el output es funcionalmente igual al input."""
    output = tmp_path / "out.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="keep",
            original_text="...",
        ),
    ]
    metrics = apply_track_changes(base_docx, edits, output)
    assert metrics["applied"] == 0
    assert metrics["kept"] == 1

    # Output sigue siendo un DOCX válido y reabrible
    out = Document(str(output))
    paragraphs = [p.text for p in out.paragraphs]
    assert "El proyecto tiene un presupuesto de 100.000 euros." in paragraphs


def test_replace_inserts_ins_and_del(base_docx: Path, tmp_path: Path) -> None:
    """Una pareja OLD/NEW genera tanto <w:ins> como <w:del> con autor correcto."""
    output = tmp_path / "out.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="replace",
            original_text="El proyecto tiene un presupuesto de 100.000 euros.",
            proposed_text="[OLD]El proyecto tiene un presupuesto de 100.000 euros.[/OLD][NEW]El proyecto tiene un presupuesto de 150.000 euros.[/NEW]",
            replacement_pairs=[
                (
                    "El proyecto tiene un presupuesto de 100.000 euros.",
                    "El proyecto tiene un presupuesto de 150.000 euros.",
                )
            ],
        ),
    ]
    metrics = apply_track_changes(
        base_docx, edits, output, author="TestBot"
    )
    assert metrics["applied"] == 1
    assert metrics["skipped_no_match"] == 0

    # Reabre y comprueba elementos OOXML
    out = Document(str(output))
    body = out.element.body
    ins_elements = body.findall(f".//{W}ins", NSMAP)
    del_elements = body.findall(f".//{W}del", NSMAP)
    assert len(ins_elements) >= 1
    assert len(del_elements) >= 1

    # El <w:ins> debe tener el autor correcto
    assert ins_elements[0].get(f"{W}author") == "TestBot"
    assert del_elements[0].get(f"{W}author") == "TestBot"

    # El texto NEW debe estar dentro de un <w:t> dentro del <w:ins>
    inserted_texts = [t.text for t in ins_elements[0].iter(f"{W}t")]
    assert "150.000 euros" in "".join(inserted_texts)

    # El texto OLD debe estar dentro de un <w:delText> dentro del <w:del>
    deleted_texts = [t.text for t in del_elements[0].iter(f"{W}delText")]
    assert "100.000 euros" in "".join(deleted_texts)


def test_skip_when_old_not_found(base_docx: Path, tmp_path: Path) -> None:
    """Si el OLD no aparece en el DOCX base, se skipea sin romper."""
    output = tmp_path / "out.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="replace",
            original_text="texto",
            proposed_text="...",
            replacement_pairs=[("texto-fantasma-no-existe", "nuevo texto")],
        ),
    ]
    metrics = apply_track_changes(base_docx, edits, output)
    assert metrics["applied"] == 0
    assert metrics["skipped_no_match"] == 1

    # El output sigue siendo válido y abre normal
    Document(str(output))


def test_output_is_valid_docx(base_docx: Path, tmp_path: Path) -> None:
    """Aún con varios cambios, el resultado debe ser un DOCX legible."""
    output = tmp_path / "out.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[
                ("100.000 euros", "150.000 euros"),
                ("personal, material y dietas", "personal y formación"),
            ],
        ),
        SectionEdit(
            section_label="objetivos",
            section_title="Objetivos",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[("200 menores", "300 menores")],
        ),
    ]
    metrics = apply_track_changes(base_docx, edits, output)
    assert metrics["applied"] == 3

    out = Document(str(output))
    # Verifica que el XML es parseable y no rompe python-docx
    body = out.element.body
    ins_count = len(body.findall(f".//{W}ins", NSMAP))
    del_count = len(body.findall(f".//{W}del", NSMAP))
    assert ins_count == 3
    assert del_count == 3


def test_revision_ids_are_unique(base_docx: Path, tmp_path: Path) -> None:
    """Cada <w:ins> y <w:del> debe tener su propio w:id (único en el doc)."""
    output = tmp_path / "out.docx"
    edits = [
        SectionEdit(
            section_label="presupuesto",
            section_title="Presupuesto",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[("100.000 euros", "150.000 euros")],
        ),
        SectionEdit(
            section_label="objetivos",
            section_title="Objetivos",
            action="replace",
            original_text="x",
            proposed_text="x",
            replacement_pairs=[("200 menores", "300 menores")],
        ),
    ]
    apply_track_changes(base_docx, edits, output)
    out = Document(str(output))
    body = out.element.body
    all_ids: list[str] = []
    for elem in body.iter():
        tag = etree.QName(elem.tag).localname
        if tag in ("ins", "del"):
            rev_id = elem.get(f"{W}id")
            if rev_id is not None:
                all_ids.append(rev_id)
    assert len(all_ids) == len(set(all_ids))
