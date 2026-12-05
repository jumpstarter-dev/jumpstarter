import logging
import math
import pathlib
import socket
from collections import deque
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import cast

from anyio import (
    TASK_STATUS_IGNORED,
    Event,
    create_memory_object_stream,
    create_task_group,
    create_udp_socket,
    move_on_after,
    wait_readable,
    wait_writable,
)
from anyio.abc import SocketAttribute, TaskGroup, TaskStatus, UDPSocket
from anyio.lowlevel import checkpoint
from opendal import AsyncFile, AsyncOperator
from opendal.exceptions import NotFound

# RFC 7440 allows windows of up to 65535 blocks; a client asking for more gets this many,
# as a window stays in memory until the client acknowledges it.
MAX_WINDOW_SIZE = 64
# How much of a file a transfer reads at a time.
READ_SIZE = 1024 * 1024
# The largest packet a transfer expects back: ACKs, and ERROR packets with a message of up to 512 bytes.
MAX_REPLY_SIZE = 516


class Opcode(IntEnum):
    RRQ = 1
    WRQ = 2
    DATA = 3
    ACK = 4
    ERROR = 5
    OACK = 6


class TftpErrorCode(IntEnum):
    NOT_DEFINED = 0
    FILE_NOT_FOUND = 1
    ACCESS_VIOLATION = 2
    DISK_FULL = 3
    ILLEGAL_OPERATION = 4
    UNKNOWN_TID = 5
    FILE_EXISTS = 6
    NO_SUCH_USER = 7


class DatagramSender:
    """Sends datagrams for synchronous callers, as asyncio's transport.sendto did.

    anyio sockets take one send at a time, so sends queue here and run() sends
    them in order; a send that fails is logged, as a datagram that got lost.
    """

    def __init__(self, sock: UDPSocket, logger: logging.Logger):
        self._sock = sock
        self._logger = logger
        self._queue, self._pending = create_memory_object_stream[tuple[bytes, tuple[str, int]]](math.inf)

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self._queue.send_nowait((data, addr))

    async def run(self) -> None:
        async for data, addr in self._pending:
            try:
                await self._sock.sendto(data, *addr)
            except Exception:
                self._logger.exception(f"Failed to send a datagram to {addr}")


class TftpServer:
    """
    TFTP Server that handles read requests (RRQ).
    """

    def __init__(
        self,
        host: str,
        port: int,
        operator: AsyncOperator,
        block_size: int = 512,
        timeout: float = 5.0,
        retries: int = 3,
        logger: logging.Logger | None = None,
    ):
        self.host = host
        self.port = port
        self.operator = operator
        self.block_size = block_size
        self.timeout = timeout
        self.retries = retries
        self.shutdown_event = Event()
        self.sock: UDPSocket | None = None
        self.protocol: TftpServerProtocol | None = None

        if logger is not None:
            self.logger = logger.getChild(self.__class__.__name__)
        else:
            self.logger = logging.getLogger(self.__class__.__name__)

        self.ready_event = Event()

    @property
    def address(self) -> tuple[str, int] | None:
        """Get the server's bound address and port."""
        if self.sock:
            return self.sock.extra(SocketAttribute.raw_socket).getsockname()
        return None

    async def start(self, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED):
        self.logger.info(f"Starting TFTP server on {self.host}:{self.port}")
        async with await create_udp_socket(local_host=self.host, local_port=self.port) as sock:
            self.sock = sock
            try:
                async with create_task_group() as tg:
                    self.protocol = TftpServerProtocol(self, sock, tg)
                    tg.start_soon(self.protocol.receive)
                    self.ready_event.set()
                    task_status.started()
                    await self.shutdown_event.wait()
                    self.logger.info("TFTP server shutting down")
                    tg.cancel_scope.cancel()
            finally:
                self.sock = None
                self.logger.info("TFTP server cleanup completed")

    async def shutdown(self):
        self.logger.info("Shutdown signal received for TFTP server")
        self.shutdown_event.set()


class TftpServerProtocol:
    """
    Protocol for handling incoming TFTP requests.
    """

    def __init__(self, server: TftpServer, sock: UDPSocket, tg: TaskGroup):
        self.server = server
        self.sock = sock
        self.tg = tg
        self.logger = server.logger.getChild(self.__class__.__name__)
        self.transport = DatagramSender(sock, self.logger)
        tg.start_soon(self.transport.run)

    async def receive(self):
        async for data, addr in self.sock:
            self.datagram_received(data, addr)

    def datagram_received(self, data: bytes, addr: tuple[str, int]):
        self.logger.debug(f"Received datagram from {addr}")
        if len(data) < 4:
            self.logger.warning(f"Received malformed packet from {addr}")
            self._send_error(addr, TftpErrorCode.ILLEGAL_OPERATION, "Malformed packet")
            return

        if self.server.shutdown_event.is_set():
            self.logger.debug(f"Ignoring packet from {addr} - server is shutting down")
            return

        try:
            opcode = Opcode(int.from_bytes(data[0:2], "big"))
        except ValueError:
            self.logger.error(f"Unknown opcode from {addr}")
            self._send_error(addr, TftpErrorCode.ILLEGAL_OPERATION, "Unknown opcode")
            return

        self.logger.debug(f"Received opcode {opcode.name} from {addr}")

        if opcode == Opcode.RRQ:
            self.tg.start_soon(self._handle_read_request, data, addr)
        elif opcode == Opcode.ERROR:
            self.logger.debug(f"Ignoring ERROR from {addr}")
        else:
            self.logger.warning(f"Unsupported opcode {opcode} from {addr}")
            self._send_error(addr, TftpErrorCode.ILLEGAL_OPERATION, "Unsupported operation")

    async def _handle_read_request(self, data: bytes, addr: tuple[str, int]):
        try:
            filename, mode, options = self._parse_request(data)
            self.logger.info(f"RRQ from {addr}: '{filename}' in mode '{mode}' with options {options}")

            if not self._validate_mode(mode, addr):
                return

            resolved_path = await self._resolve_and_validate_path(filename, addr)
            if not resolved_path:
                return

            transfer_options = self._negotiate_options(options)
            self.logger.info(f"Negotiated options: {transfer_options.acknowledged}")
            await self._start_transfer(resolved_path, addr, transfer_options)
        except Exception as e:  # noqa: BLE001
            self.logger.error(f"Error handling RRQ from {addr}: {e}")
            self._send_error(addr, TftpErrorCode.NOT_DEFINED, "Server error")

    def _send_oack(self, addr: tuple[str, int], options: dict):
        """Send Option Acknowledgment (OACK) packet."""
        oack_data = Opcode.OACK.to_bytes(2, "big")
        for opt_name, opt_value in options.items():
            oack_data += f"{opt_name}\0{opt_value!s}\0".encode()

        if self.transport:
            self.transport.sendto(oack_data, addr)
            self.logger.debug(f"Sent OACK to {addr} with options {options}")

    def _send_error(self, addr: tuple[str, int], error_code: TftpErrorCode, message: str):
        error_packet = (
            Opcode.ERROR.to_bytes(2, "big") + error_code.to_bytes(2, "big") + message.encode("utf-8") + b"\x00"
        )
        if self.transport:
            self.transport.sendto(error_packet, addr)
            self.logger.debug(f"Sent ERROR {error_code.name} to {addr}: {message}")

    def _parse_request(self, data: bytes) -> tuple[str, str, dict]:
        parts = data[2:].split(b"\x00")
        if len(parts) < 2:
            raise ValueError("Invalid RRQ format")

        filename = parts[0].decode("utf-8")
        if len(filename) > 255:  # RFC 1350 doesn't specify a limit
            raise ValueError("Filename too long")
        if not all(c.isprintable() and c not in '<>:"/\\|?*' for c in filename):
            raise ValueError("Invalid characters in filename")
        if "\x00" in filename:
            raise ValueError("Null byte in filename")
        mode = parts[1].decode("utf-8").lower()
        options = self._parse_options(parts[2:])

        return filename, mode, options

    def _parse_options(self, option_parts: list) -> dict:
        options = {}
        i = 0
        while i < len(option_parts) - 1:
            try:
                opt_name = option_parts[i].decode("utf-8").lower()
                opt_value = option_parts[i + 1].decode("utf-8")
                options[opt_name] = opt_value
                i += 2
            except Exception:  # pragma: no cover  # noqa: BLE001
                break
        return options

    def _validate_mode(self, mode: str, addr: tuple[str, int]) -> bool:
        if mode not in ("netascii", "octet"):
            self.logger.warning(f"Unsupported transfer mode '{mode}' from {addr}")
            self._send_error(addr, TftpErrorCode.ILLEGAL_OPERATION, "Unsupported transfer mode")
            return False
        return True

    async def _resolve_and_validate_path(self, filename: str, addr: tuple[str, int]) -> str | None:
        normalized = pathlib.PurePosixPath(filename)
        if ".." in normalized.parts or normalized.is_absolute():
            self.logger.error(f"Path traversal attempt from {addr}: {filename}")
            self._send_error(addr, TftpErrorCode.ACCESS_VIOLATION, "Access violation")
            return None

        try:
            stat = await self.server.operator.stat(filename)
        except NotFound:
            self.logger.error(f"File not found: {filename}")
            self._send_error(addr, TftpErrorCode.FILE_NOT_FOUND, "File not found")
            return None

        if not stat.mode.is_file():
            self.logger.error(f"Not a file: {filename}")
            self._send_error(addr, TftpErrorCode.FILE_NOT_FOUND, "Not a file")
            return None

        return filename

    def _negotiate_block_size(self, requested_blksize: str | None) -> int | None:
        if requested_blksize is None:
            return self.server.block_size

        try:
            blksize = int(requested_blksize)
            if 512 <= blksize <= 65464:
                return blksize
            else:
                self.logger.warning(
                    f"Requested block size {blksize} out of range (512-65464), using default: {self.server.block_size}"
                )
                return None
        except ValueError:
            self.logger.warning(
                f"Invalid block size value '{requested_blksize}', using default: {self.server.block_size}"
            )
            return None

    def _negotiate_timeout(self, requested_timeout: str | None) -> float | None:
        if requested_timeout is None:
            return self.server.timeout

        try:
            timeout = int(requested_timeout)
            if 1 <= timeout <= 255:
                return float(timeout)
            else:
                self.logger.warning(
                    f"Timeout value {timeout} out of range (1-255), using default: {self.server.timeout}"
                )
                return None
        except ValueError:
            self.logger.warning(f"Invalid timeout value '{requested_timeout}', using default: {self.server.timeout}")
            return None

    def _negotiate_window_size(self, requested_windowsize: str) -> int | None:
        try:
            window_size = int(requested_windowsize)
        except ValueError:
            self.logger.warning(f"Invalid window size value '{requested_windowsize}', sending one block at a time")
            return None
        if not 1 <= window_size <= 65535:
            self.logger.warning(f"Window size {window_size} out of range (1-65535), sending one block at a time")
            return None
        # RFC 7440 lets the server answer with a smaller window; a window is held in memory until acknowledged
        return min(window_size, MAX_WINDOW_SIZE)

    def _negotiate_options(self, options: dict) -> "TransferOptions":
        negotiated = {}
        blksize = self.server.block_size
        timeout = self.server.timeout
        window_size = 1

        if "blksize" in options:
            accepted_blksize = self._negotiate_block_size(options["blksize"])
            if accepted_blksize is not None:
                blksize = negotiated["blksize"] = accepted_blksize

        if "timeout" in options:
            accepted_timeout = self._negotiate_timeout(options["timeout"])
            if accepted_timeout is not None:
                timeout = accepted_timeout
                negotiated["timeout"] = int(timeout)

        if "windowsize" in options:
            accepted_window_size = self._negotiate_window_size(options["windowsize"])
            if accepted_window_size is not None:
                window_size = negotiated["windowsize"] = accepted_window_size

        return TransferOptions(block_size=blksize, window_size=window_size, timeout=timeout, acknowledged=negotiated)

    async def _start_transfer(self, filepath: str, addr: tuple[str, int], options: "TransferOptions"):
        # anyio gives addresses as (host, port), with an IPv6 scope as "%<interface index>" in the host.
        # A socket given (host, port) drops that scope, and a link-local address cannot be bound or connected
        # without one, so the transfer gets full socket addresses: the listener's own, and the client's parsed.
        listener = self.sock.extra(SocketAttribute.raw_socket)
        local = listener.getsockname()
        resolved = socket.getaddrinfo(*addr, listener.family, socket.SOCK_DGRAM, 0, socket.AI_NUMERICHOST)
        # typeshed adds (family, bytes), which getaddrinfo returns only for families other than IP
        client = cast(SocketAddress, resolved[0][4])
        transfer = TftpReadTransfer(
            server=self.server,
            filepath=filepath,
            local_addr=(local[0], 0, *local[2:]),
            client_addr=client,
            family=listener.family,
            options=options,
        )
        self.tg.start_soon(transfer.start)


@dataclass(frozen=True, kw_only=True)
class TransferOptions:
    block_size: int
    window_size: int
    timeout: float
    acknowledged: dict[str, int]
    """The options to confirm in an OACK, empty when the client asked for none that were accepted."""


# (host, port) for IPv4; (host, port, flowinfo, scope_id) for IPv6
SocketAddress = tuple[str, int] | tuple[str, int, int, int]


class TransferEnded(Exception):
    """The transfer cannot go on: the client ended it, or stopped acknowledging."""


async def read_blocks(file: AsyncFile, block_size: int) -> AsyncIterator[bytes]:
    """Cuts a file into TFTP blocks, the last one shorter than the block size, if need be empty.

    The file is read READ_SIZE bytes at a time, not a block at a time: every read
    is a round trip into opendal's runtime, which would cost more than sending the block.
    """
    buffer, offset = b"", 0
    while True:
        while len(buffer) - offset < block_size and (chunk := await file.read(size=READ_SIZE)):
            buffer, offset = buffer[offset:] + chunk, 0
        block = buffer[offset : offset + block_size]
        offset += len(block)
        yield block
        if len(block) < block_size:
            return


class TftpReadTransfer:
    """Sends one file to one client, from a socket of its own.

    Blocks go out a window at a time (RFC 7440), a window of one block unless the client
    asked for more (RFC 1350). The client acknowledges the last block it received in order,
    and the next window starts after it.
    """

    def __init__(
        self,
        server: TftpServer,
        filepath: str,
        local_addr: SocketAddress,
        client_addr: SocketAddress,
        family: socket.AddressFamily,
        options: TransferOptions,
    ):
        self.server = server
        self.filepath = filepath
        self.local_addr = local_addr
        self.client_addr = client_addr
        self.family = family
        self.options = options
        self.logger = server.logger.getChild(self.__class__.__name__)

    async def start(self):
        self.logger.info(f"Starting read transfer of '{self.filepath}' to {self.client_addr}")
        try:
            # A plain non-blocking socket, not an anyio one: anyio yields to the event loop on every send,
            # which halved the throughput of windowed transfers.
            with socket.socket(self.family, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                sock.bind(self.local_addr)
                sock.connect(self.client_addr)
                await self._send_file(sock)
        except TransferEnded as e:
            self.logger.warning(f"Transfer of '{self.filepath}' to {self.client_addr} ended: {e}")
        except ConnectionRefusedError:
            # an ICMP port unreachable came back: the client is gone, as a transfer cannot move to another port
            self.logger.warning(f"Transfer of '{self.filepath}' to {self.client_addr} ended: the client port is closed")
        except Exception as e:  # noqa: BLE001
            self.logger.error(f"Error during read transfer: {e}")

    async def _send_file(self, sock: socket.socket):
        if self.options.acknowledged:
            await self._send_until_acknowledged(sock, [self._oack_packet()], first_block=0)

        async with await self.server.operator.open(self.filepath, "rb") as f:  # ty: ignore[invalid-context-manager]
            blocks = read_blocks(f, self.options.block_size)
            window: deque[bytes] = deque()  # DATA packets not acknowledged yet, from first_block on
            first_block = 1
            while True:
                # the final block may be empty, so the end of the blocks is None, not a falsy block
                while len(window) < self.options.window_size and (block := await anext(blocks, None)) is not None:
                    window.append(_data_packet(first_block + len(window), block))
                if not window:
                    self.logger.info(f"Sent '{self.filepath}' to {self.client_addr} in {first_block - 1} blocks")
                    return
                acknowledged = await self._send_until_acknowledged(sock, window, first_block)
                for _ in range(acknowledged):
                    window.popleft()
                first_block += acknowledged

    async def _send_until_acknowledged(
        self, sock: socket.socket, packets: Sequence[bytes], first_block: int
    ) -> int:
        """Sends *packets*, numbered from *first_block*, until the client acknowledges some of them.

        Returns how many, from the first, the client acknowledged.
        """
        for attempt in range(1, self.server.retries + 1):
            # sending, and receiving an ACK that is already there, do not yield to other tasks
            await checkpoint()
            for packet in packets:
                await _send(sock, packet)
            with move_on_after(self.options.timeout):
                while True:
                    reply = await _receive(sock)
                    if len(reply) < 4:
                        self.logger.warning(f"Received malformed packet from {self.client_addr}")
                        continue
                    opcode = int.from_bytes(reply[0:2], "big")
                    if opcode == Opcode.ACK:
                        acknowledged = (int.from_bytes(reply[2:4], "big") - first_block) % 65536 + 1
                        if acknowledged <= len(packets):
                            return acknowledged
                        # Not answered, even when it is a client reporting that the first block went missing:
                        # retransmitting on a duplicate ACK duplicates every block after it (RFC 1123, 4.2.3.1).
                    elif opcode == Opcode.ERROR:
                        message = reply[4:].split(b"\x00", 1)[0].decode(errors="replace")
                        raise TransferEnded(f"the client sent an error: {message}")
                    else:
                        self.logger.warning(f"Unexpected opcode {opcode} from {self.client_addr}")
                        await _send(sock, _error_packet(TftpErrorCode.ILLEGAL_OPERATION, "Unexpected opcode"))
            self.logger.warning(f"Timeout waiting for ACK of block {first_block % 65536} (attempt {attempt})")
        raise TransferEnded(f"block {first_block % 65536} was not acknowledged after {self.server.retries} attempts")

    def _oack_packet(self) -> bytes:
        packet = Opcode.OACK.to_bytes(2, "big")
        for opt_name, opt_value in self.options.acknowledged.items():
            packet += f"{opt_name}\0{opt_value!s}\0".encode()
        return packet


async def _send(sock: socket.socket, packet: bytes) -> None:
    while True:
        try:
            sock.send(packet)
            return
        except BlockingIOError:
            await wait_writable(sock)


async def _receive(sock: socket.socket) -> bytes:
    while True:
        try:
            return sock.recv(MAX_REPLY_SIZE)
        except BlockingIOError:
            await wait_readable(sock)


def _data_packet(block: int, data: bytes) -> bytes:
    # block numbers wrap around to 0 after 65535
    return Opcode.DATA.to_bytes(2, "big") + (block % 65536).to_bytes(2, "big") + data


def _error_packet(error_code: TftpErrorCode, message: str) -> bytes:
    return Opcode.ERROR.to_bytes(2, "big") + error_code.to_bytes(2, "big") + message.encode("utf-8") + b"\x00"
