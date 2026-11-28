"""Is a local port free? Shared by `doctor`, `init` and `install-service`."""

import socket
from collections.abc import Callable

OLD_APP_PORT = 8765  # the old app's port (and the example config's): never suggested
SUGGEST_SPAN = 50  # ports looked at after the busy one


def port_free(port: int) -> bool:
    """True when 127.0.0.1:<port> can be bound now, with the same SO_REUSEADDR setting as uvicorn."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def suggest_port(busy: int, is_free: Callable[[int], bool] = port_free, avoid: tuple[int, ...] = ()) -> int | None:
    """A free port after `busy` (never 8765 or one in `avoid`), or None when none of the next ones is free."""
    for port in range(busy + 1, min(busy + 1 + SUGGEST_SPAN, 65536)):
        if port != OLD_APP_PORT and port not in avoid and is_free(port):
            return port
    return None


def busy_hint(key: str, port: int, is_free: Callable[[int], bool] = port_free, avoid: tuple[int, ...] = ()) -> str:
    """A short line that says the port is in use and names a free one to put in config."""
    other = suggest_port(port, is_free, avoid)
    tip = f"; set [server] {key} = {other} in config.toml (it is free now)" if other else ""
    return f"port {port} ([server] {key}) is in use on 127.0.0.1{tip}"
