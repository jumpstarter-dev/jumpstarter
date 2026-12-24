"""Many mock exporters in one process and event loop, started and stopped one at a time.

The runner talks to a host over its stdin and stdout, one JSON object per line::

    {"op": "start", "name": "<exporter>", "config": "<exporter config path>"}
    {"op": "stop", "name": "<exporter>"}

Each request gets a reply with the same op and name and either ``"ok": true`` or ``"error": "<message>"``.
Closing stdin, SIGTERM or SIGINT stops every exporter and ends the host.
"""

import json
import logging
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    DelimiterNotFound,
    EndOfStream,
    Event,
    IncompleteRead,
    Lock,
    create_task_group,
    move_on_after,
    open_process,
    open_signal_receiver,
    run,
    wait_readable,
)
from anyio.abc import Process
from anyio.streams.buffered import BufferedByteReceiveStream

from .cluster import Ledger
from jumpstarter.config.exporter import ExporterConfigV1Alpha1

logger = logging.getLogger(__name__)

# Same grace a `jmp run` mock exporter gets between SIGTERM and SIGKILL.
_STOP_GRACE = 15
_REPLY_TIMEOUT = _STOP_GRACE + 10
_MAX_LINE = 65536


def parse_request(line: bytes) -> tuple[str, str, str | None]:
    """Validate a request line. Returns (op, name, config path); raises ValueError or TypeError."""
    request = json.loads(line)
    if not isinstance(request, dict):
        raise TypeError("request must be a JSON object")
    op, name, config = request.get("op"), request.get("name"), request.get("config")
    if op not in ("start", "stop"):
        raise ValueError(f"unknown op {op!r}")
    if not isinstance(name, str) or not name:
        raise ValueError("name must be a non-empty string")
    if (op == "start") != isinstance(config, str):
        raise ValueError("start takes a config path, stop takes none")
    return op, name, config


def format_reply(op: str | None, name: str | None, error: str | None = None) -> bytes:
    return json.dumps({"op": op, "name": name, **({"error": error} if error else {"ok": True})}).encode() + b"\n"


class ExporterHost:
    """The host process side: runs exporters as tasks of one task group."""

    def __init__(self):
        self._running: dict[str, tuple[Any, CancelScope, Event]] = {}

    def _reply(self, op: str | None, name: str | None, error: str | None = None) -> None:
        # The runner stops reading once it closes the host.
        with suppress(BrokenPipeError):
            sys.stdout.buffer.write(format_reply(op, name, error))
            sys.stdout.buffer.flush()

    async def _handle(self, line: bytes) -> None:
        try:
            op, name, config = parse_request(line)
        except (ValueError, TypeError) as e:
            self._reply(None, None, f"invalid request: {e}")
            return
        if op == "stop":
            self._reply(op, name, await self._stop(name))
        elif name in self._running:
            self._reply(op, name, f"{name} is already running")
        else:
            assert config is not None
            await self._serve_exporter(name, Path(config))

    async def _serve_exporter(self, name: str, path: Path) -> None:
        done = Event()
        started = False
        try:
            with CancelScope() as scope:
                self._running[name] = (None, scope, done)
                config = ExporterConfigV1Alpha1.load_path(path)
                async with config.create_exporter() as exporter:
                    if scope.cancel_called:
                        return
                    self._running[name] = (exporter, scope, done)
                    started = True
                    self._reply("start", name)
                    await exporter.serve()
            if name in self._running:
                logger.warning("exporter %s stopped on its own", name)
        except Exception as e:
            if not started:
                self._reply("start", name, f"{type(e).__name__}: {e}")
            logger.exception("exporter %s failed", name)
        finally:
            if not started:
                self._running.pop(name, None)
            # A stop pops the entry once it completes; an exporter that exited on its own stays so
            # its stop still reports the completion instead of "not running".
            done.set()

    async def _stop(self, name: str) -> str | None:
        if (entry := self._running.get(name)) is None:
            return f"{name} is not running"
        exporter, scope, done = entry
        if exporter is not None:
            # What `jmp run` does on SIGTERM. A pending start has no exporter to unregister yet.
            exporter.stop(should_unregister=True)
            with move_on_after(_STOP_GRACE):
                await done.wait()
        # Escalate to cancelling the serving scope and bound the last wait. The entry is kept until
        # completion is proved, so a repeat stop joins this wait instead of reporting "not running"
        # while the exporter may still serve; only a completed stop or a start that never finished
        # removes it. Names are unique per run, so no new start can take the entry's place.
        scope.cancel()
        with move_on_after(5):
            await done.wait()
        if not done.is_set():
            return f"{name} did not stop"
        self._running.pop(name, None)
        return None

    async def serve(self) -> None:
        async with create_task_group() as tg:
            with CancelScope() as reading:
                tg.start_soon(_cancel_on_signal, reading)
                buffer = b""
                while True:
                    await wait_readable(sys.stdin.fileno())
                    if not (chunk := os.read(sys.stdin.fileno(), _MAX_LINE)):
                        break
                    *lines, buffer = (buffer + chunk).split(b"\n")
                    for line in lines:
                        tg.start_soon(self._handle, line)
            async with create_task_group() as stopping:
                for name in list(self._running):
                    stopping.start_soon(self._stop, name)
            tg.cancel_scope.cancel()


async def _cancel_on_signal(scope: CancelScope) -> None:
    with open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        async for _ in signals:
            scope.cancel()


class _HostProcess:
    """The runner's end of one host process."""

    def __init__(self, process: Process, log: Path):
        assert process.stdin is not None and process.stdout is not None
        self.process = process
        self.log = log
        self.exporters: set[str] = set()
        self._stdin = process.stdin
        self._lines = BufferedByteReceiveStream(process.stdout)
        self._replies: dict[tuple[str, str], dict[str, Any]] = {}
        self._send_lock = Lock()
        self._read_lock = Lock()

    async def request(self, op: str, name: str, **fields: str) -> tuple[str | None, bool]:
        """Return the error (if any) and whether the host acknowledged the request."""
        key = (op, name)
        # A reply left by an earlier attempt that gave up must not confirm this one. shortcut: a reply
        # delayed past its own attempt's timeout can still be read from the stream by the next attempt;
        # replies carry no request id, and for a stop that late reply still truthfully reports the stop.
        self._replies.pop(key, None)
        with move_on_after(_REPLY_TIMEOUT):
            try:
                async with self._send_lock:
                    await self._stdin.send(json.dumps({"op": op, "name": name, **fields}).encode() + b"\n")
                # Whoever holds the lock reads replies, including other callers', until its own arrives.
                async with self._read_lock:
                    while key not in self._replies:
                        reply = json.loads(await self._lines.receive_until(b"\n", _MAX_LINE))
                        reply_key = (reply["op"], reply["name"])
                        if not (
                            (reply.get("ok") is True and "error" not in reply)
                            or ("ok" not in reply and isinstance(reply.get("error"), str))
                        ):
                            raise ValueError("reply has no result")
                        self._replies[reply_key] = reply
            except (OSError, BrokenResourceError, ClosedResourceError, EndOfStream, IncompleteRead):
                return f"host process {self.process.pid} exited, see {self.log}", False
            except (ValueError, KeyError, TypeError, DelimiterNotFound):
                return f"malformed reply from host process {self.process.pid}, see {self.log}", False
            return self._replies.pop(key).get("error"), True
        return f"no reply from host process {self.process.pid} within {_REPLY_TIMEOUT}s, see {self.log}", False


class MockExporterHosts:
    """Host processes for one step's mock exporters, started lazily and filled up to per_host exporters each."""

    def __init__(self, *, workdir: Path, ledger: Ledger, prefix: str, per_host: int, drop_env: str | None = None):
        self.workdir = workdir
        self.ledger = ledger
        self.prefix = prefix
        self.per_host = per_host
        self.drop_env = drop_env
        self._hosts: list[_HostProcess] = []
        self._by_exporter: dict[str, _HostProcess] = {}
        self._lock = Lock()

    @property
    def exporters(self) -> list[str]:
        return list(self._by_exporter)

    async def start(self, name: str, config: Path) -> None:
        async with self._lock:
            # A host that exited keeps its slot accounting for teardown, but a fresh exporter
            # must not be admitted to a dead process: selection skips it and spawns a replacement.
            host = (
                next(
                    (h for h in self._hosts if len(h.exporters) < self.per_host and h.process.returncode is None),
                    None,
                )
                or await self._spawn()
            )
            host.exporters.add(name)
            # A start can land even if the reply never arrives; cleanup still owns it.
            self._by_exporter[name] = host
        error, acknowledged = await host.request("start", name, config=str(config))
        if error is not None:
            if acknowledged:
                self._by_exporter.pop(name)
                host.exporters.discard(name)
            raise RuntimeError(f"mock exporter {name}: {error}")

    async def stop(self, name: str) -> list[str]:
        """Stop and unregister one exporter. Returns failure messages.

        Ownership and the host's slot are released only when the host confirms the stop finished.
        An error reply is not a proof — the host may still be running the exporter — so every other
        outcome keeps the exporter owned for a later attempt or for ``close()`` to end its host.
        """
        if (host := self._by_exporter.get(name)) is None:
            return []
        error, acknowledged = await host.request("stop", name)
        if acknowledged and error is None:
            self._by_exporter.pop(name, None)
            host.exporters.discard(name)
            return []
        return [f"mock exporter {name}: {error}"]

    async def close(self) -> None:
        """End every host; one still running exporters stops them first, and is killed if it takes too long."""

        async def close_one(host: _HostProcess) -> None:
            with move_on_after(_REPLY_TIMEOUT):
                await host.process.aclose()

        async with create_task_group() as tg:
            for host in self._hosts:
                tg.start_soon(close_one, host)
        self._hosts.clear()

    async def _spawn(self) -> _HostProcess:
        log = self.workdir / f"{self.prefix}-h{len(self._hosts):03d}.log"
        argv = [sys.executable, "-m", "jumpstarter_overdrive.host", str(log)]
        _, env = self.ledger.process_intent(argv, drop_env=self.drop_env)
        with log.open("ab") as stderr:
            process = await open_process(
                argv,
                env=env,
                stderr=stderr,
                # Our own signal handling decides when exporters stop, not the terminal's Ctrl-C.
                start_new_session=True,
            )
        host = _HostProcess(process, log)
        self._hosts.append(host)
        return host


def main() -> None:
    # Exporter sessions share root handlers; the root level does not filter propagated driver records.
    logging.basicConfig(
        filename=sys.argv[1], level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    run(ExporterHost().serve)


if __name__ == "__main__":
    main()
