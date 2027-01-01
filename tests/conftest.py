"""Fixtures comunes para tests."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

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


_LOCAL = {"localhost", "127.0.0.1", "::1"}
_UNIX = getattr(socket, "AF_UNIX", None)  # en Windows no existe
_PROXIES = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)


@pytest.fixture(autouse=True)
def sin_red(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    """Ningún test sale a internet.

    Un test que abre una conexión real mide a un tercero, tarda y se rompe cuando
    ese tercero se cae. Aquí la conexión se corta y, además, el test falla al
    terminar. Lo segundo hace falta porque casi todo el pipeline se traga los
    errores de red a propósito: sin ello, el test pasaría igual y nadie se
    enteraría de que ha intentado salir.

    Quedan fuera los marcados `llm`, que existen para hablar con los modelos
    reales, y las direcciones de la propia máquina. Como esas no se bloquean, se
    quitan los proxies del entorno: uno local recibiría la petición y la sacaría
    él.

    A un servicio de la propia máquina solo llega el test que escriba su
    dirección a mano: el código no trae ninguna. El modelo local se busca por
    defecto en `ollama`, un nombre de la red de Docker, y eso sí se corta.
    """
    intentos: list[str] = []
    if request.node.get_closest_marker("llm"):
        yield intentos
        return

    for variable in _PROXIES:
        monkeypatch.delenv(variable, raising=False)

    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def _host(destino: Any) -> str | None:
        host = destino[0] if isinstance(destino, tuple) else destino
        return host.decode("ascii", "replace") if isinstance(host, bytes) else host

    def _es_local(destino: Any) -> bool:
        host = _host(destino)
        return host is None or host in _LOCAL

    def _es_ip(host: str | None) -> bool:
        try:
            ipaddress.ip_address(host or "")
        except ValueError:
            return False
        return True

    def _connect(self: socket.socket, address: Any) -> None:
        if self.family == _UNIX or _es_local(address):
            return connect(self, address)
        intentos.append(f"conexión a {address!r}")
        raise OSError("red bloqueada en los tests")

    def _connect_ex(self: socket.socket, address: Any) -> int:
        if self.family == _UNIX or _es_local(address):
            return connect_ex(self, address)
        intentos.append(f"conexión a {address!r}")
        raise OSError("red bloqueada en los tests")

    def _getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        # Una IP escrita tal cual no consulta a nadie: la corta `connect`.
        if _es_local(host) or _es_ip(_host(host)):
            return getaddrinfo(host, *args, **kwargs)
        intentos.append(f"resolución de {_host(host)!r}")
        raise socket.gaierror(socket.EAI_NONAME, "red bloqueada en los tests")

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    yield intentos
    if intentos:
        pytest.fail(
            "el test ha intentado salir a la red ("
            + "; ".join(intentos)
            + "). Simula la respuesta con respx.",
            pytrace=False,
        )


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
