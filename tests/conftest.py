import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _host(address) -> str | None:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return None


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test may reach the network (recorded responses only).

    Loopback stays open, so tests can use a local test server on 127.0.0.1.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def refuse(host):
        raise AssertionError(f"a test tried to open a network connection to {host!r}")

    def connect(self, address):
        if _host(address) not in LOOPBACK_HOSTS:
            refuse(_host(address))
        return real_connect(self, address)

    def connect_ex(self, address):
        if _host(address) not in LOOPBACK_HOSTS:
            refuse(_host(address))
        return real_connect_ex(self, address)

    def create_connection(address, *args, **kwargs):
        if _host(address) not in LOOPBACK_HOSTS:
            refuse(_host(address))
        return real_create_connection(address, *args, **kwargs)

    def getaddrinfo(host, *args, **kwargs):
        if host not in LOOPBACK_HOSTS:
            refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
