"""Fixtures comunes para tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from grant_radar.config.settings import Settings


@pytest.fixture(autouse=True)
def _settings_ignore_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aísla los tests del `.env` del desarrollador.

    `Settings()` lee `.env` del directorio de trabajo para todo campo que no se
    le pase explícitamente. Con un `.env` real en la raíz del repo, un
    `Settings(api_token="")` de test terminaba heredando
    `GRANT_DASHBOARD_BASE_URL`, y el middleware respondía 503 ("panel publicado
    sin contraseña") en toda la suite de la dashboard. Solo fallaba en la
    máquina del desarrollador: en CI y en el contenedor ese fichero no existe.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def _build_docx(path: Path, headings_and_bodies: list[tuple[str, str]]) -> None:
    """Construye un DOCX programáticamente desde una lista de (heading, body)."""
    from docx import Document  # type: ignore[import-untyped]

    doc = Document()
    for heading, body in headings_and_bodies:
        if heading:
            doc.add_heading(heading, level=1)
        if body:
            for paragraph in body.strip().split("\n\n"):
                doc.add_paragraph(paragraph.strip())
    doc.save(str(path))


@pytest.fixture
def memoria_docx(tmp_path: Path) -> Path:
    """DOCX de memoria de subvención sintético, 2024.

    Estructura típica de una memoria de la ONG con secciones que el sectioner
    debería clasificar correctamente.
    """
    path = tmp_path / "memoria_2024_infancia.docx"
    _build_docx(
        path,
        [
            ("Datos de la entidad", """
La asociación Ejemplo es una entidad sin ánimo de lucro registrada en el Ministerio
del Interior con CIF G99999999. Su domicilio social está en Sevilla, capital
de la comunidad autónoma de Andalucía. Está declarada de utilidad pública
desde 2010 y presenta sus cuentas anuales auditadas externamente.
""".strip()),
            ("Misión y visión", """
Nuestra misión es promover el desarrollo integral de menores en situación
de vulnerabilidad social mediante programas de intervención socioeducativa,
acompañamiento familiar y voluntariado. Trabajamos en el ámbito de la
infancia y adolescencia desde 2005 con un enfoque comunitario y de derechos.
""".strip()),
            ("Justificación del proyecto", """
La pobreza infantil en zonas rurales de Andalucía supera el 28% según
los últimos datos publicados, una cifra que justifica una intervención
estructural sostenida. La presente convocatoria responde directamente a
la necesidad social diagnosticada por nuestro equipo técnico tras 5 años
de intervención en la comarca.
""".strip()),
            ("Objetivos generales y específicos", """
Objetivo general: mejorar la calidad de vida de 200 menores en situación
de vulnerabilidad mediante intervención socioeducativa.

Objetivos específicos:
1. Reducir el absentismo escolar en un 30% en la zona de actuación.
2. Acompañar a 50 familias en procesos de inclusión social.
3. Formar 20 voluntarios en mediación intercultural.
""".strip()),
            ("Metodología y cronograma", """
La metodología combina intervención individualizada con dinámicas grupales,
en sesiones semanales de 2 horas durante 9 meses (octubre a junio). Cada
beneficiario tiene un plan de trabajo personalizado evaluado trimestralmente
por el equipo técnico.
""".strip()),
            ("Presupuesto del proyecto", """
El coste total del proyecto asciende a 45.000 €. La subvención solicitada
es de 35.000 € (78% del total), siendo el resto cofinanciado por la entidad
con fondos propios. Los gastos elegibles incluyen personal técnico (60%),
materiales (15%), gastos generales (10%) y actividades (15%).
""".strip()),
            ("Equipo humano", """
El equipo está formado por 3 educadores sociales con titulación oficial,
1 trabajadora social colegiada, 1 psicóloga y 12 personas voluntarias
formadas en mediación familiar. La coordinación corresponde a la dirección
técnica de la entidad, con 15 años de experiencia en el sector.
""".strip()),
            ("Impacto y beneficiarios", """
Beneficiarios directos: 200 menores entre 6 y 16 años. Beneficiarios
indirectos: sus 80 familias y la comunidad escolar de los 4 centros
educativos de la zona. Los indicadores de impacto incluyen tasa de
absentismo, rendimiento académico y bienestar emocional medido con
escala validada.
""".strip()),
            ("Plan de evaluación", """
La evaluación es continua y participativa. Aplicamos una evaluación
ex-ante, formativa trimestral y ex-post al cierre del proyecto, con
indicadores cuantitativos y cualitativos. La memoria final incluye
auditoría externa de cumplimiento.
""".strip()),
        ],
    )
    return path


@pytest.fixture
def memoria_docx_cooperacion(tmp_path: Path) -> Path:
    """Segundo DOCX, distinta temática (cooperación) y año (2023)."""
    path = tmp_path / "memoria_2023_cooperacion.docx"
    _build_docx(
        path,
        [
            ("Entidad solicitante", "Ejemplo es una asociación con sede en Sevilla."),
            ("Misión", "Promover la cooperación internacional en zonas de conflicto."),
            ("Justificación", """
La población desplazada en la región del Sahel ha aumentado un 40% en
los últimos dos años. La cooperación internacional sostenida es la única
respuesta efectiva a esta crisis humanitaria.
""".strip()),
            ("Presupuesto", "Coste total 80.000 €. Subvención solicitada: 60.000 €."),
            ("Equipo técnico", "Coordinador en terreno, 2 técnicas de proyectos en sede."),
        ],
    )
    return path
