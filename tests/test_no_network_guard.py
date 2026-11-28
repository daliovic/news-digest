import socket

import pytest


def test_guard_refuses_outside_hosts():
    with pytest.raises(AssertionError, match="network connection"):
        socket.create_connection(("example.com", 443), timeout=1)
    with pytest.raises(AssertionError, match="network connection"):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(AssertionError, match="network connection"):
        socket.socket().connect(("93.184.215.14", 80))
