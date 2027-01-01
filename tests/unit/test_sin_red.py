"""El bloqueo de red de `conftest.py` funciona, y se nota cuando salta."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator

import httpx
import pytest

from grant_radar.config.settings import Settings
from grant_radar.llm.ollama_client import OllamaClient

VARIABLES_DE_PROXY = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)


@pytest.fixture(scope="module")
def proxy_local() -> Iterator[socket.socket]:
    """Un proxy de mentira en la propia máquina, anunciado en el entorno.

    Es de módulo para que esté puesto ANTES de que `sin_red` prepare cada test,
    que es como lo encontraría quien tenga un proxy configurado en su equipo.
    """
    escucha = socket.socket()
    escucha.bind(("127.0.0.1", 0))
    escucha.listen(1)
    escucha.setblocking(False)
    url = f"http://127.0.0.1:{escucha.getsockname()[1]}"
    antes = {v: os.environ.get(v) for v in VARIABLES_DE_PROXY}
    os.environ.update(dict.fromkeys(VARIABLES_DE_PROXY, url))
    yield escucha
    for variable, valor in antes.items():
        if valor is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = valor
    escucha.close()


def test_una_conexion_a_internet_se_corta_y_queda_anotada(sin_red: list[str]) -> None:
    # 192.0.2.1 es una dirección reservada para documentación: no es de nadie.
    with pytest.raises(OSError, match="red bloqueada"):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    assert sin_red == ["conexión a ('192.0.2.1', 443)"]
    sin_red.clear()  # anotado a propósito: que no cuente como fallo de este test


async def test_un_cliente_http_real_tampoco_sale(sin_red: list[str]) -> None:
    async with httpx.AsyncClient(timeout=1.0) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://example.org/")
    assert sin_red == ["resolución de 'example.org'"]
    sin_red.clear()


def test_la_propia_maquina_no_se_bloquea(sin_red: list[str]) -> None:
    servidor = socket.socket()
    servidor.bind(("127.0.0.1", 0))
    servidor.listen(1)
    try:
        cliente = socket.create_connection(servidor.getsockname(), timeout=1)
        cliente.close()
    finally:
        servidor.close()
    assert sin_red == []


async def test_un_proxy_del_entorno_no_sirve_de_salida(
    proxy_local: socket.socket, sin_red: list[str]
) -> None:
    """La propia máquina no se bloquea, así que un proxy local sería una puerta
    de salida: el cliente le mandaría la petición y él la sacaría a internet."""
    assert not [v for v in VARIABLES_DE_PROXY if v in os.environ]

    async with httpx.AsyncClient(timeout=1.0) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://example.org/")

    with pytest.raises(BlockingIOError):
        proxy_local.accept()  # al proxy no le ha llamado nadie
    assert sin_red == ["resolución de 'example.org'"]
    sin_red.clear()


async def test_olvidar_simular_el_modelo_local_tambien_se_nota(
    sin_red: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """La propia máquina no se bloquea, así que lo que la protege es que el
    código no la llama: el modelo local se busca por defecto en `ollama`, un
    nombre de la red de Docker. Si ese valor pasara a ser `localhost`, un test
    sin simular hablaría con el modelo que hubiera arrancado en el equipo."""
    monkeypatch.delenv("GRANT_OLLAMA_URL", raising=False)

    for cliente in (OllamaClient(), OllamaClient(base_url=Settings().ollama_url)):
        assert await cliente.health() is False  # se traga el error de red

    assert sin_red == ["resolución de 'ollama'"] * 2
    sin_red.clear()
