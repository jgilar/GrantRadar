"""Diff de texto entre dos convocatorias (año N-1 vs año N).

No es un diff visual de PDF — comparamos el texto extraído. Devuelve:
- Conjunto de bloques ADDED / REMOVED / UNCHANGED.
- Heurísticas estructuradas que extraen cambios "interesantes" (importe, plazo,
  requisitos enumerados, líneas elegibles).

El consumidor (`change_summary.py`) las traduce a un resumen humano.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Literal

DiffOpKind = Literal["equal", "added", "removed", "replaced"]


@dataclass
class DiffOp:
    kind: DiffOpKind
    old_text: str
    new_text: str


@dataclass
class TextDiffResult:
    ops: list[DiffOp] = field(default_factory=list)
    n_added_blocks: int = 0
    n_removed_blocks: int = 0
    n_replaced_blocks: int = 0


def _split_blocks(text: str) -> list[str]:
    """Separa el texto en bloques por dobles saltos de línea o saltos largos.

    Cada bloque es un párrafo o frase larga; queremos diff a granularidad de
    "bloque" (no carácter ni palabra) para que las diferencias sean legibles.
    """
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            if current:
                blocks.append(" ".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append(" ".join(current))
    # Filtra bloques muy cortos (artefactos de extracción de PDF).
    return [b for b in blocks if len(b) >= 20]


def diff_texts(old_text: str, new_text: str) -> TextDiffResult:
    """Diff a nivel de bloque entre dos textos. SequenceMatcher.get_opcodes() es
    suficientemente preciso para nuestro tamaño y frecuencia de uso.
    """
    old_blocks = _split_blocks(old_text)
    new_blocks = _split_blocks(new_text)

    matcher = SequenceMatcher(a=old_blocks, b=new_blocks, autojunk=False)
    result = TextDiffResult()
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_chunk = "\n".join(old_blocks[i1:i2])
        new_chunk = "\n".join(new_blocks[j1:j2])
        if tag == "equal":
            result.ops.append(DiffOp(kind="equal", old_text=old_chunk, new_text=new_chunk))
        elif tag == "insert":
            result.ops.append(DiffOp(kind="added", old_text="", new_text=new_chunk))
            result.n_added_blocks += 1
        elif tag == "delete":
            result.ops.append(DiffOp(kind="removed", old_text=old_chunk, new_text=""))
            result.n_removed_blocks += 1
        elif tag == "replace":
            result.ops.append(DiffOp(kind="replaced", old_text=old_chunk, new_text=new_chunk))
            result.n_replaced_blocks += 1
    return result


def added_blocks(diff: TextDiffResult) -> list[str]:
    return [op.new_text for op in diff.ops if op.kind == "added"]


def removed_blocks(diff: TextDiffResult) -> list[str]:
    return [op.old_text for op in diff.ops if op.kind == "removed"]
