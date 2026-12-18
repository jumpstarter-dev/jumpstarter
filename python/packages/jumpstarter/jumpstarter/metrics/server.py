"""HTTP GET /metrics server for exporter-local Prometheus scrape."""

from __future__ import annotations

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from threading import Thread

from prometheus_client.openmetrics.exposition import CONTENT_TYPE_LATEST

from .registry import MetricsRegistry, get_registry

ShutdownFunc = Callable[[], None]

# Bound slow/idle scrape clients; backlog caps concurrent accept queue depth.
_METRICS_REQUEST_TIMEOUT_S = 30
_METRICS_REQUEST_QUEUE_SIZE = 16


def _parse_bind_addr(addr: str) -> tuple[str, int]:
    """Parse bind address forms: ':8080', '127.0.0.1:0', '8080', ':0'.

    When the host is omitted, default to loopback. Metrics endpoints are
    typically scraped via localhost/sidecar; use an explicit 0.0.0.0 host
    when remote scrape is required.
    """
    if ":" in addr:
        host, _, port_s = addr.rpartition(":")
        if host == "":
            host = "127.0.0.1"
    else:
        host = "127.0.0.1"
        port_s = addr
    return host, int(port_s)


class _MetricsHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer.server_bind() calls socket.getfqdn(), which stalls ~35s on
        # macOS hosts with unresolvable .local hostnames / local-network privacy.
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def start_metrics_server(
    addr: str, registry: MetricsRegistry | None = None
) -> tuple[str, ShutdownFunc | None]:
    """Start an HTTP server exposing GET /metrics.

    Returns ``(listen_address, shutdown)``. When metrics are disabled
    (addr \"0\" or empty), returns ``(\"\", None)``.

    addr ending with \":0\" binds an ephemeral port; the returned listen address
    is host:port suitable for urllib/http.Get.

    Bind failures (e.g. address already in use) and invalid bind addresses
    (non-numeric port) raise so a missing ``/metrics`` endpoint is fatal and
    visible to administrators. Explicit disable via \"0\" / \"\" remains the only
    quiet off path.

    Call ``shutdown()`` to stop the background server (no-op when None).
    """
    if addr == "" or addr == "0":
        return "", None

    reg = registry if registry is not None else get_registry()

    class Handler(BaseHTTPRequestHandler):
        timeout = _METRICS_REQUEST_TIMEOUT_S

        def do_GET(self):
            if self.path.split("?", 1)[0] != "/metrics":
                self.send_error(404)
                return
            body = reg.generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    host, port = _parse_bind_addr(addr)
    # bind_and_activate=False so request_queue_size is applied before listen().
    server = _MetricsHTTPServer((host, port), Handler, bind_and_activate=False)
    server.request_queue_size = _METRICS_REQUEST_QUEUE_SIZE
    server.timeout = _METRICS_REQUEST_TIMEOUT_S
    server.server_bind()
    server.server_activate()

    thread = Thread(target=server.serve_forever, name="jumpstarter-metrics", daemon=True)
    thread.start()

    def shutdown() -> None:
        server.shutdown()
        server.server_close()

    bound_host, bound_port = server.server_address[:2]
    # Prefer loopback-friendly host for ephemeral binds used in tests.
    if bound_host in ("0.0.0.0", "::", ""):
        bound_host = "127.0.0.1"
    return f"{bound_host}:{bound_port}", shutdown
