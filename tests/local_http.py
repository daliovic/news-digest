"""A local HTTP test server on 127.0.0.1 and the article guard that allows it (tests of the read step).

The production guard (`PUBLIC_WEB`) refuses loopback, so tests that read pages from this server pass
`loopback_guard(server)`: the production rule plus 127.0.0.1 on the server's port. Nothing else is opened.
"""

import ipaddress
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from news_digest.pipeline.articles import Guard, is_public_address

LOOPBACK = ipaddress.ip_address("127.0.0.1")


def names(table: dict[str, list[str]]):
    """An injected resolver: host name to addresses. Unknown names do not resolve."""

    def resolve(host: str, port: int) -> list[str]:
        if host not in table:
            raise OSError(f"unknown name {host}")
        return table[host]

    return resolve


def loopback_guard(server: ThreadingHTTPServer | int, resolve=None) -> Guard:
    """The guard for a test server (or a port) on 127.0.0.1."""
    port = server if isinstance(server, int) else server.server_address[1]
    return Guard(
        ports=frozenset({port}),
        allow=lambda ip: ip == LOOPBACK or is_public_address(ip),
        resolve=resolve or names({}),
    )


def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


@contextmanager
def serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[ThreadingHTTPServer]:
    """Run `handler` on 127.0.0.1 (a free port) for the `with` block. `server.seen` lists the paths asked for."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    server.seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def routes_handler(routes: dict[str, tuple[int, dict[str, str], bytes]]) -> type[BaseHTTPRequestHandler]:
    """A handler that answers GET by path (query included) from `routes`, else 404."""

    class Routes(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.server.seen.append(self.path)
            status, headers, body = routes.get(self.path, (404, {"Content-Type": "text/html"}, b"<p>Not found</p>"))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Routes
