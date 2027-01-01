"""El bloqueo de red de `conftest.py` funciona, y se nota cuando salta."""

from __future__ import annotations

import socket

import httpx
import pytest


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
