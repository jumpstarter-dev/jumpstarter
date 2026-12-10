import contextlib
import errno
import math
import os
import socket
import subprocess
import sys
import time
from shutil import which
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, patch

import pytest
from anyio import EndOfStream, fail_after
from anyio.from_thread import start_blocking_portal
from click.testing import CliRunner

from .adapters import TcpPortforwardAdapter, UnixPortforwardAdapter
from .driver import DbusNetwork, TcpNetwork, UdpNetwork, UnixNetwork, VsockNetwork, WebsocketNetwork
from jumpstarter.common import TemporarySocket, TemporaryUnixListener
from jumpstarter.common.utils import serve
from jumpstarter.config.exporter import ExporterConfigV1Alpha1DriverInstance


async def echo_handler(stream):
    async with stream:
        while True:
            with contextlib.suppress(Exception):
                await stream.send(await stream.receive())


def test_tcp_network_portforward(tcp_echo_server):
    with (
        serve(TcpNetwork(host=tcp_echo_server[0], port=tcp_echo_server[1])) as client,
        TcpPortforwardAdapter(client=client) as addr,
    ):
        stream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stream.connect(addr)
        stream.send(b"hello")
        assert stream.recv(5) == b"hello"


@contextlib.contextmanager
def _client_finished(kind: Literal["tcp", "unix"], **config):
    """Forward a client to a DUT service, send a request and end the client's stream.

    Yields the client's socket and the service's side of the connection, once the
    service has read the request and the end of stream.
    """
    with contextlib.ExitStack() as stack:
        if kind == "tcp":
            server = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            driver = TcpNetwork(host="127.0.0.1", port=server.getsockname()[1], **config)
        else:
            path = str(stack.enter_context(TemporarySocket()))
            server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            server.bind(path)
            server.listen()
            driver = UnixNetwork(path=path, **config)
        client = stack.enter_context(serve(driver))
        addr = stack.enter_context(TcpPortforwardAdapter(client=client))
        local = stack.enter_context(socket.create_connection(addr, timeout=5))
        local.sendall(b"request")
        local.shutdown(socket.SHUT_WR)
        server.settimeout(5)
        conn = stack.enter_context(server.accept()[0])
        conn.settimeout(5)
        assert _recv_until_eof(conn) == b"request"
        yield local, conn


def _recv_until_eof(conn: socket.socket) -> bytes:
    received = b""
    while chunk := conn.recv(4096):
        received += chunk
    return received


def _refuses_writes(conn: socket.socket, timeout: float = 5) -> bool:
    """Whether the peer of conn refuses data within timeout, as a closed socket does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn.send(b"late")
        except OSError as e:
            # macOS can report EPROTOTYPE while the peer's socket is being torn down.
            if e.errno in (errno.EPIPE, errno.ECONNRESET, errno.EPROTOTYPE):
                return True
            raise
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("kind", ["tcp", "unix"])
def test_network_half_closes_on_client_eof(kind):
    """By default the client's end of stream half-closes the DUT connection, so the service can still reply."""
    with _client_finished(kind) as (local, conn):
        conn.sendall(b"reply")
        assert local.recv(16) == b"reply"


@pytest.mark.parametrize("kind", ["tcp", "unix"])
def test_network_closes_on_client_eof_with_zero_half_close_timeout(kind):
    """With half_close_timeout 0, the client's end of stream closes the DUT connection."""
    with _client_finished(kind, half_close_timeout=0) as (local, conn):
        # Like a client that closed its socket, the exporter refuses what the service sends next.
        assert _refuses_writes(conn), "the exporter kept the DUT connection open"
        assert local.recv(16) == b""


def test_network_closes_silent_half_closed_connection():
    """A service that keeps sending keeps a half-closed connection open; silence closes it."""
    with _client_finished("tcp", half_close_timeout=2) as (local, conn):
        # Longer in total than the timeout, but never silent for that long.
        for _ in range(25):
            conn.sendall(b"x")
            time.sleep(0.1)
        assert _recv_until_eof(local) == b"x" * 25
        assert _refuses_writes(conn), "the exporter kept the silent DUT connection open"


@pytest.mark.parametrize("timeout", [-1, math.nan])
@pytest.mark.parametrize(
    "network",
    [
        lambda **c: TcpNetwork(host="127.0.0.1", port=1, **c),
        lambda **c: UnixNetwork(path="/nonexistent", **c),
        lambda **c: VsockNetwork(cid=3, port=1024, **c),
    ],
    ids=["tcp", "unix", "vsock"],
)
def test_network_rejects_invalid_half_close_timeout(network, timeout):
    with pytest.raises(ValueError, match="half_close_timeout must be a non-negative number"):
        network(half_close_timeout=timeout)


def test_network_config_accepts_inf_half_close_timeout():
    """The exporter config takes .inf, which the README documents as never closing a half-closed connection."""
    driver = ExporterConfigV1Alpha1DriverInstance.from_str(
        "type: jumpstarter_driver_network.driver.TcpNetwork\n"
        "config:\n"
        "  host: 127.0.0.1\n"
        "  port: 1\n"
        "  half_close_timeout: .inf\n"
    ).instantiate()
    assert isinstance(driver, TcpNetwork)
    assert driver.half_close_timeout == math.inf


def test_network_bounds_half_close_when_half_closing_fails(monkeypatch):
    """A half-close that fails still starts the clock, as when macOS refuses one on a Unix socket."""

    async def refuse_half_close(self):
        raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN))

    monkeypatch.setattr("anyio._backends._asyncio.UNIXSocketStream.send_eof", refuse_half_close)
    # No FIN reaches the service, so it sees the end of the request only when the exporter closes.
    with _client_finished("unix", half_close_timeout=0) as (local, conn):
        assert _refuses_writes(conn), "the exporter kept the DUT connection open"
        assert local.recv(16) == b""


def test_unix_network_portforward():
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(TemporaryUnixListener(echo_handler)) as inner,
        serve(UnixNetwork(path=inner)) as client,UnixPortforwardAdapter(client=client) as addr
    ):
        stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream.connect(str(addr))
        stream.send(b"hello")
        assert stream.recv(5) == b"hello"


def test_udp_network():
    with serve(
        UdpNetwork(
            host="127.0.0.1",
            port=8001,
        )
    ) as client, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 8001))

        with client.stream() as stream:
            stream.send(b"hello")
            assert s.recv(5) == b"hello"


def test_unix_network():
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(TemporaryUnixListener(echo_handler)) as path,serve(
        UnixNetwork(
            path=path,
        )
    ) as client, client.stream() as stream
    ):
        stream.send(b"hello")
        assert stream.receive() == b"hello"


@pytest.mark.skipif(which("iperf3") is None, reason="iperf3 not available")
def test_tcp_network_performance():
    with serve(
        TcpNetwork(
            host="127.0.0.1",
            port=5201,
        )
    ) as client:
        server = subprocess.Popen(
            ["iperf3", "-s"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        with TcpPortforwardAdapter(client=client) as addr:
            subprocess.run(
                [
                    "iperf3",
                    "-c",
                    addr[0],
                    "-p",
                    str(addr[1]),
                    "-t",
                    "1",
                    "--bidir",
                ],
                stdout=sys.stdout,
                stderr=sys.stderr,
                check=False,
            )

        server.terminate()


def test_tcp_network_direct():
    with serve(TcpNetwork(host="127.0.0.1", port=5201, enable_address=True)) as client:
        # The address method now returns the resolved IP with scheme
        addr = client.address()
        assert addr in ["tcp://127.0.0.1:5201", "tcp://localhost:5201"]


def test_udp_network_direct():
    with serve(UdpNetwork(host="127.0.0.1", port=5201, enable_address=True)) as client:
        # The address method now returns the resolved IP with scheme
        addr = client.address()
        assert addr in ["udp://127.0.0.1:5201", "udp://localhost:5201"]

def test_tcp_network_direct_disabled():
    with serve(TcpNetwork(host="127.0.0.1", port=5201, enable_address=False)) as client, pytest.raises(ValueError):
        client.address()

def test_udp_network_direct_disabled():
    with serve(UdpNetwork(host="127.0.0.1", port=5201, enable_address=False)) as client, pytest.raises(ValueError):
        client.address()


@pytest.mark.skipif(
    os.getenv("DBUS_SYSTEM_BUS_ADDRESS") is None and not os.path.exists("/run/dbus/system_bus_socket"),
    reason="dbus system bus not available",
)
@pytest.mark.skipif(which("busctl") is None, reason="busctl not available")
def test_dbus_network_system(monkeypatch):
    with serve(DbusNetwork(kind="system")) as client:
        assert client.kind == "system"
        oldvar = os.getenv("DBUS_SYSTEM_BUS_ADDRESS")
        with client:
            assert oldvar != os.getenv("DBUS_SYSTEM_BUS_ADDRESS")
            subprocess.run(
                ["busctl", "list", "--system", "--no-pager"],
                check=True,
                capture_output=True,
            )
        assert oldvar == os.getenv("DBUS_SYSTEM_BUS_ADDRESS")


@pytest.mark.skipif(
    os.getenv("DBUS_SESSION_BUS_ADDRESS") is None and not os.path.exists(f"/run/user/{os.getuid()}/bus"),
    reason="dbus session bus not available",
)
@pytest.mark.skipif(which("busctl") is None, reason="busctl not available")
def test_dbus_network_session(monkeypatch):
    with serve(DbusNetwork(kind="session")) as client:
        assert client.kind == "session"
        oldvar = os.getenv("DBUS_SESSION_BUS_ADDRESS")
        with client:
            assert oldvar != os.getenv("DBUS_SESSION_BUS_ADDRESS")
            subprocess.run(
                ["busctl", "list", "--user", "--no-pager"],
                check=True,
                capture_output=True,
            )
        assert oldvar == os.getenv("DBUS_SESSION_BUS_ADDRESS")


@pytest.mark.anyio
async def test_websocket_network_connect():
    ws = AsyncMock()
    ws.__aenter__.return_value = ws

    with patch("websockets.connect", return_value=ws) as m:
        client =  WebsocketNetwork(url="ws://localhost/something")
        async with client.connect():
            m.assert_called_once_with("ws://localhost/something")


# IPv6 and hostname resolution tests
def test_tcp_network_ipv6_direct():
    """Test TCP network with IPv6 address."""
    with serve(TcpNetwork(host="::1", port=8080, enable_address=True)) as client:
        addr = client.address()
        assert addr == "tcp://[::1]:8080"


def test_udp_network_ipv6_direct():
    """Test UDP network with IPv6 address."""
    with serve(UdpNetwork(host="::1", port=8080, enable_address=True)) as client:
        addr = client.address()
        assert addr == "udp://[::1]:8080"


def test_tcp_network_hostname_resolution():
    """Test TCP network with hostname resolution."""
    with serve(TcpNetwork(host="localhost", port=8080, enable_address=True)) as client:
        addr = client.address()
        # Should resolve to either IPv4 or IPv6 localhost
        assert addr in ["tcp://127.0.0.1:8080", "tcp://[::1]:8080"]


def test_udp_network_hostname_resolution():
    """Test UDP network with hostname resolution."""
    with serve(UdpNetwork(host="localhost", port=8080, enable_address=True)) as client:
        addr = client.address()
        # Should resolve to either IPv4 or IPv6 localhost
        assert addr in ["udp://127.0.0.1:8080", "udp://[::1]:8080"]


def test_tcp_network_complex_ipv6():
    """Test TCP network with complex IPv6 address."""
    with serve(TcpNetwork(host="2001:db8::1", port=443, enable_address=True)) as client:
        addr = client.address()
        assert addr == "tcp://[2001:db8::1]:443"


def test_udp_network_complex_ipv6():
    """Test UDP network with complex IPv6 address."""
    with serve(UdpNetwork(host="2001:db8::1", port=443, enable_address=True)) as client:
        addr = client.address()
        assert addr == "udp://[2001:db8::1]:443"


# Test the helper functions directly
def test_format_address_function():
    """Test the _format_address helper function directly."""
    from .driver import _format_address

    # Test IPv4
    assert _format_address("127.0.0.1", 8080) == "127.0.0.1:8080"

    # Test IPv6
    assert _format_address("::1", 8080) == "[::1]:8080"
    assert _format_address("2001:db8::1", 8080) == "[2001:db8::1]:8080"

    # Test hostname (should resolve)
    localhost_result = _format_address("localhost", 8080)
    assert localhost_result in ["127.0.0.1:8080", "[::1]:8080"]


def test_is_ipv6_address_function():
    """Test the _is_ipv6_address helper function directly."""
    from .driver import _is_ipv6_address

    # Valid IPv6 addresses
    assert _is_ipv6_address("::1")
    assert _is_ipv6_address("2001:db8::1")
    assert _is_ipv6_address("::")

    # Invalid IPv6 addresses
    assert not _is_ipv6_address("127.0.0.1")
    assert not _is_ipv6_address("localhost")
    assert not _is_ipv6_address("example.com")


def test_resolve_hostname_function():
    """Test the _resolve_hostname helper function directly."""
    from .driver import _resolve_hostname

    # IP addresses should remain unchanged
    assert _resolve_hostname("127.0.0.1") == "127.0.0.1"
    assert _resolve_hostname("::1") == "::1"
    assert _resolve_hostname("2001:db8::1") == "2001:db8::1"

    # Hostnames should resolve
    localhost_result = _resolve_hostname("localhost")
    assert localhost_result in ["127.0.0.1", "::1"]


# Test client parsing functions
def test_parse_address_function():
    """Test the _parse_address helper function directly."""
    from .client import _parse_address

    # Test IPv4
    host, port = _parse_address("127.0.0.1:8080")
    assert host == "127.0.0.1"
    assert port == "8080"

    # Test IPv6
    host, port = _parse_address("[::1]:8080")
    assert host == "::1"
    assert port == "8080"

    # Test hostname
    host, port = _parse_address("localhost:8080")
    assert host == "localhost"
    assert port == "8080"

    # Test with scheme
    host, port = _parse_address("tcp://127.0.0.1:8080")
    assert host == "127.0.0.1"
    assert port == "8080"


def test_strip_scheme_function():
    """Test the _strip_scheme helper function directly."""
    from .client import _strip_scheme

    # Test TCP scheme
    assert _strip_scheme("tcp://127.0.0.1:8080") == "127.0.0.1:8080"

    # Test UDP scheme
    assert _strip_scheme("udp://[::1]:8080") == "[::1]:8080"

    # Test without scheme
    assert _strip_scheme("127.0.0.1:8080") == "127.0.0.1:8080"
    assert _strip_scheme("[::1]:8080") == "[::1]:8080"

    # Test complex IPv6
    assert _strip_scheme("tcp://[2001:db8::1]:443") == "[2001:db8::1]:443"


# CLI tests
def test_tcp_network_cli_address_command():
    """Test TCP network CLI address command."""
    with serve(TcpNetwork(host="127.0.0.1", port=8080, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1:8080", "localhost:8080"]

        # Test --host option
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1", "localhost"]

        # Test --port option
        result = runner.invoke(cli, ["address", "--port"])
        assert result.exit_code == 0
        assert result.output.strip() == "8080"


def test_udp_network_cli_address_command():
    """Test UDP network CLI address command."""
    with serve(UdpNetwork(host="127.0.0.1", port=8080, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1:8080", "localhost:8080"]

        # Test --host option
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1", "localhost"]

        # Test --port option
        result = runner.invoke(cli, ["address", "--port"])
        assert result.exit_code == 0
        assert result.output.strip() == "8080"


def test_tcp_network_cli_ipv6_address_command():
    """Test TCP network CLI with IPv6 address."""
    with serve(TcpNetwork(host="::1", port=8080, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() == "[::1]:8080"

        # Test --host option
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() == "::1"

        # Test --port option
        result = runner.invoke(cli, ["address", "--port"])
        assert result.exit_code == 0
        assert result.output.strip() == "8080"


def test_udp_network_cli_ipv6_address_command():
    """Test UDP network CLI with IPv6 address."""
    with serve(UdpNetwork(host="::1", port=8080, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() == "[::1]:8080"

        # Test --host option
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() == "::1"

        # Test --port option
        result = runner.invoke(cli, ["address", "--port"])
        assert result.exit_code == 0
        assert result.output.strip() == "8080"


def test_tcp_network_cli_complex_ipv6_address_command():
    """Test TCP network CLI with complex IPv6 address."""
    with serve(TcpNetwork(host="2001:db8::1", port=443, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() == "[2001:db8::1]:443"

        # Test --host option
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() == "2001:db8::1"

        # Test --port option
        result = runner.invoke(cli, ["address", "--port"])
        assert result.exit_code == 0
        assert result.output.strip() == "443"


def test_tcp_network_cli_hostname_resolution():
    """Test TCP network CLI with hostname resolution."""
    with serve(TcpNetwork(host="localhost", port=8080, enable_address=True)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test full address output (should resolve hostname)
        result = runner.invoke(cli, ["address"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1:8080", "[::1]:8080"]

        # Test --host option (should resolve hostname)
        result = runner.invoke(cli, ["address", "--host"])
        assert result.exit_code == 0
        assert result.output.strip() in ["127.0.0.1", "::1"]


def test_tcp_network_cli_address_disabled():
    """Test TCP network CLI when address is disabled."""
    with serve(TcpNetwork(host="127.0.0.1", port=8080, enable_address=False)) as client:
        cli = client.cli()
        runner = CliRunner()

        # Test address command should fail
        result = runner.invoke(cli, ["address"])
        assert result.exit_code != 0
        assert "enable_address mode is not true" in result.output


@pytest.fixture
def vsock_peer(monkeypatch):
    """The far end of the socket a VsockNetwork connects, with the vsock syscalls stubbed out."""
    ours, theirs = socket.socketpair()
    monkeypatch.setattr(
        "jumpstarter_driver_network.driver.socket",
        SimpleNamespace(socket=lambda family, type: ours, SOCK_STREAM=socket.SOCK_STREAM),
    )
    monkeypatch.setattr("ctypes.CDLL", lambda *args, **kwargs: SimpleNamespace(connect=lambda *args: 0))
    with theirs:
        yield theirs


@pytest.mark.anyio
async def test_vsock_connect_streams_over_the_connected_socket(vsock_peer):
    async with VsockNetwork(cid=3, port=1024).connect() as stream:
        vsock_peer.sendall(b"ping")
        assert await stream.receive() == b"ping"
        await stream.send(b"pong")
        assert vsock_peer.recv(4) == b"pong"

    assert vsock_peer.recv(1) == b""


@pytest.mark.anyio
async def test_vsock_closes_on_client_eof_with_zero_half_close_timeout(vsock_peer):
    async with VsockNetwork(cid=3, port=1024, half_close_timeout=0).connect() as stream:
        await stream.send_eof()
        with fail_after(5), pytest.raises(EndOfStream):
            await stream.receive()
        assert _refuses_writes(vsock_peer), "the driver kept the vsock connection open"
