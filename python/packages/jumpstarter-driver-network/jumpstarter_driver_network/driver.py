import ctypes
import logging
import math
import socket
from abc import ABCMeta, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from os import getenv, getuid
from typing import ClassVar, Literal

import websockets
from anyio import (
    CancelScope,
    EndOfStream,
    connect_tcp,
    connect_unix,
    create_connected_udp_socket,
    create_memory_object_stream,
    current_time,
)
from anyio.abc import ObjectStream, SocketStream
from anyio.streams.stapled import StapledObjectStream

from .streams.websocket import WebsocketClientStream
from jumpstarter.driver import Driver, export, exportstream


def _is_ipv6_address(host: str) -> bool:
    """Check if the given host string is an IPv6 address."""
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return True
    except (OSError, ValueError):
        return False


def _is_ipv4_address(host: str) -> bool:
    """Check if the given host string is an IPv4 address."""
    try:
        socket.inet_pton(socket.AF_INET, host)
        return True
    except (OSError, ValueError):
        return False


def _resolve_hostname(host: str) -> str:
    """Resolve hostname to IP address. Returns the original host if resolution fails."""
    # If it's already an IP address, return as-is
    if _is_ipv4_address(host) or _is_ipv6_address(host):
        return host

    try:
        # Try to resolve the hostname
        # getaddrinfo returns a list of tuples, we want the first IP address
        addr_info = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        if addr_info:
            # Get the first resolved address (ip address)
            resolved_ip = addr_info[0][4][0]
            return str(resolved_ip)
    except (OSError, socket.gaierror):
        # If resolution fails, return the original hostname
        pass

    return host


def _format_address(host: str, port: int) -> str:
    """Format host and port as an address string, handling IPv6 addresses correctly.

    Resolves hostnames to their IP addresses when possible.
    """
    # Resolve hostname to IP address
    resolved_host = _resolve_hostname(host)

    if _is_ipv6_address(resolved_host):
        return f"[{resolved_host}]:{port}"
    else:
        return f"{resolved_host}:{port}"


@dataclass(kw_only=True)
class _BoundedHalfClose(ObjectStream[bytes]):
    """A connection that the client's end of stream half-closes for a limited time.

    Once the client stops sending, the service may stay silent for at most
    timeout seconds before the connection is closed; each chunk it sends restarts
    the clock. A service that waits for the client to close the connection, rather
    than closing its own side, would otherwise keep it open indefinitely. Like a
    client's own close(), closing can lose data still in flight: if the service
    has sent data that is still unread, the close resets the connection.
    """

    stream: SocketStream
    timeout: float
    logger: logging.Logger
    # How long a receive may wait for the service: unlimited until the client finishes.
    _silence_limit: float = field(default=math.inf, init=False)
    # The latest receive's scope, so that send_eof() can bound a receive already waiting.
    _receiving: CancelScope = field(default_factory=CancelScope, init=False)

    async def send(self, item: bytes) -> None:
        await self.stream.send(item)

    async def receive(self) -> bytes:
        self._receiving = CancelScope(deadline=current_time() + self._silence_limit)
        with self._receiving:
            return await self.stream.receive()
        self.logger.debug(
            "Closing the connection: the service sent nothing for %ss after the client finished", self.timeout
        )
        await self.stream.aclose()
        raise EndOfStream

    async def send_eof(self) -> None:
        # Start the clock first: the half-close can fail, for example with ENOTCONN on
        # a macOS Unix socket, and the caller carries on regardless.
        self._silence_limit = self.timeout
        self._receiving.deadline = current_time() + self.timeout
        await self.stream.send_eof()

    async def aclose(self) -> None:
        await self.stream.aclose()


def _check_half_close_timeout(timeout: float) -> None:
    if math.isnan(timeout) or timeout < 0:
        raise ValueError(f"half_close_timeout must be a non-negative number, got {timeout}")


class NetworkInterface(metaclass=ABCMeta):
    driver_type = "network"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_network.client.NetworkClient"

    @abstractmethod
    @asynccontextmanager  # ty: ignore[no-matching-overload]
    async def connect(self): ...


@dataclass(kw_only=True)
class TcpNetwork(NetworkInterface, Driver):
    '''
    TcpNetwork is a driver for connecting to TCP sockets

    >>> addr = getfixture("tcp_echo_server") # start a tcp echo server
    >>> config = f"""
    ... type: jumpstarter_driver_network.driver.TcpNetwork
    ... config:
    ...   host: {addr[0]} # 127.0.0.1
    ...   port: {addr[1]} # random port
    ... """
    >>> with run(config) as tcp:
    ...     with tcp.stream() as conn:
    ...         conn.send(b"hello")
    ...         assert conn.receive() == b"hello"
    '''

    host: str
    port: int
    enable_address: bool = True
    half_close_timeout: float = 60

    def __post_init__(self):
        super().__post_init__()
        _check_half_close_timeout(self.half_close_timeout)

    @exportstream
    @asynccontextmanager
    async def connect(self):
        self.logger.debug("Connecting TCP host=%s port=%d", self.host, self.port)
        async with await connect_tcp(remote_host=self.host, remote_port=self.port) as stream:
            yield _BoundedHalfClose(stream=stream, timeout=self.half_close_timeout, logger=self.logger)

    @export
    async def address(self):
        if self.enable_address:
            return "tcp://" + _format_address(self.host, self.port)
        else:
            raise ValueError("enable_address mode is not true in the exporter configuration")

@dataclass(kw_only=True)
class UdpNetwork(NetworkInterface, Driver):
    '''
    UdpNetwork is a driver for connecting to UDP sockets

    >>> config = f"""
    ... type: jumpstarter_driver_network.driver.UdpNetwork
    ... config:
    ...   host: 127.0.0.1
    ...   port: 41336
    ... """
    >>> with run(config) as udp:
    ...     pass
    '''

    host: str
    port: int
    enable_address: bool = True

    @exportstream
    @asynccontextmanager
    async def connect(self):
        self.logger.debug("Connecting UDP host=%s port=%d", self.host, self.port)
        async with await create_connected_udp_socket(remote_host=self.host, remote_port=self.port) as stream:
            yield stream

    @export
    async def address(self):
        if self.enable_address:
            return "udp://" + _format_address(self.host, self.port)
        else:
            raise ValueError("enable_address mode is not true in the exporter configuration")


@dataclass(kw_only=True)
class UnixNetwork(NetworkInterface, Driver):
    '''
    UnixNetwork is a driver for connecting to Unix domain sockets

    >>> config = f"""
    ... type: jumpstarter_driver_network.driver.UnixNetwork
    ... config:
    ...   path: /tmp/example.sock
    ... """
    >>> with run(config) as unix:
    ...     pass
    '''

    path: str
    half_close_timeout: float = 60

    def __post_init__(self):
        super().__post_init__()
        _check_half_close_timeout(self.half_close_timeout)

    @exportstream
    @asynccontextmanager
    async def connect(self):
        self.logger.debug("Connecting UDS path=%s", self.path)
        async with await connect_unix(path=self.path) as stream:
            yield _BoundedHalfClose(stream=stream, timeout=self.half_close_timeout, logger=self.logger)


@dataclass(kw_only=True)
class VsockNetwork(NetworkInterface, Driver):
    cid: int
    port: int
    half_close_timeout: float = 60

    AF_VSOCK: ClassVar[int] = 40

    # https://man7.org/linux/man-pages/man7/vsock.7.html
    class sockaddr_vm(ctypes.Structure):
        _fields_ = [
            ("svm_family", ctypes.c_ushort),
            ("svm_reserved1", ctypes.c_ushort),
            ("svm_port", ctypes.c_uint),
            ("svm_cid", ctypes.c_uint),
            ("svm_zero", ctypes.c_uint),
        ]

    def __post_init__(self):
        super().__post_init__()
        _check_half_close_timeout(self.half_close_timeout)

    @exportstream
    @asynccontextmanager
    async def connect(self):
        self.logger.debug("Connecting Vsock cid=%d port=%d", self.cid, self.port)
        with socket.socket(self.AF_VSOCK, socket.SOCK_STREAM) as sock:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)

            addr = self.sockaddr_vm(self.AF_VSOCK, 0, self.port, self.cid, 0)

            if libc.connect(sock.fileno(), ctypes.byref(addr), ctypes.sizeof(addr)) < 0:
                raise OSError(ctypes.get_errno(), "vsock connect() failed")

            async with await SocketStream.from_socket(sock) as stream:
                yield _BoundedHalfClose(stream=stream, timeout=self.half_close_timeout, logger=self.logger)


@dataclass(kw_only=True)
class DbusNetwork(NetworkInterface, Driver):
    kind: Literal["system", "session"]

    scheme: str | None = field(init=False, default=None)
    args: dict[str, str | int] = field(init=False, default_factory=dict)

    KIND_LABEL: ClassVar[str] = "jumpstarter.dev/dbusnetwork/kind"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_network.client.DbusNetworkClient"

    def extra_labels(self):
        return {self.KIND_LABEL: self.kind}

    def __post_init__(self):  # noqa: C901
        if hasattr(super(), "__post_init__"):
            super().__post_init__()

        match self.kind:
            case "system":
                bus = getenv("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket")
            case "session":
                bus = getenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{getuid()}/bus")
            case _:
                raise ValueError(f"invalid bus type: {self.kind}")

        self.scheme, sep, rem = bus.partition(":")
        if not sep:
            raise ValueError(f"invalid bus addr: {bus}")

        for part in rem.split(","):
            key, sep, value = part.partition("=")
            if not sep:
                raise ValueError(f"invalid bus addr: {bus}, missing separator in arguments")
            self.args[key] = value

        match self.scheme:
            case "unix":
                if "path" not in self.args:
                    raise ValueError(f"invalid bus addr: {bus}, missing path argument")
            case "tcp":
                if "host" not in self.args:
                    raise ValueError(f"invalid bus addr: {bus}, missing host argument")
                if "port" not in self.args:
                    raise ValueError(f"invalid bus addr: {bus}, missing port argument")

                try:
                    port = int(self.args["port"])
                except ValueError as e:
                    raise ValueError(f"invalid bus addr: {bus}, invalid port argument") from e
                self.args["port"] = port
            case _:
                raise ValueError(f"invalid bus scheme: {self.scheme}")

    @exportstream
    @asynccontextmanager
    async def connect(self):
        match self.scheme:
            case "unix":
                self.logger.debug("Connecting UDS path=%s", self.args["path"])
                async with await connect_unix(path=str(self.args["path"])) as stream:
                    yield stream
            case "tcp":
                self.logger.debug("Connecting TCP host=%s port=%d", self.args["host"], self.args["port"])
                async with await connect_tcp(
                    remote_host=str(self.args["host"]), remote_port=int(self.args["port"])
                ) as stream:
                    yield stream


class EchoNetwork(NetworkInterface, Driver):
    '''
    EchoNetwork is a mock driver implementing the NetworkInterface

    >>> config = """
    ... type: jumpstarter_driver_network.driver.EchoNetwork
    ... """
    >>> with run(config) as echo:
    ...     with echo.stream() as conn:
    ...         conn.send(b"hello")
    ...         assert conn.receive() == b"hello"
    '''

    @exportstream
    @asynccontextmanager
    async def connect(self):
        tx, rx = create_memory_object_stream[bytes](32)
        self.logger.debug("Connecting Echo")
        async with StapledObjectStream(tx, rx) as stream:
            yield stream


@dataclass(kw_only=True)
class WebsocketNetwork(NetworkInterface, Driver):
    '''
    Handles websocket connections from a given url.
    '''
    url: str
    enable_address: bool = True

    @exportstream
    @asynccontextmanager
    async def connect(self):
        '''
        Create a websocket connection to `self.url` and streams its output.
        '''
        self.logger.info("Connecting to %s", self.url)

        async with websockets.connect(self.url) as websocket, WebsocketClientStream(conn=websocket) as stream:
            yield stream

        self.logger.info("Disconnected from %s", self.url)

    @export
    async def address(self):
        if self.enable_address:
            return self.url
        else:
            raise ValueError("enable_address mode is not true in the exporter configuration")
