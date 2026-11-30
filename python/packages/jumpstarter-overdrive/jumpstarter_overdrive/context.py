import logging
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from anyio import CancelScope, CapacityLimiter, create_task_group, fail_after, move_on_after, open_process, sleep
from anyio.abc import Process
from grpc import StatusCode
from grpc.aio import AioRpcError, Channel

from .cluster import POOL_LABEL, RUN_LABEL, Kube, Ledger, signal_tree
from .config import Load, MockExportersConfig
from .host import MockExporterHosts
from .observer import ObservedEvent, Observer, UnobservedError, condition_true
from .recorder import Recorder
from jumpstarter.client.grpc import ClientService
from jumpstarter.config.exporter import ExporterConfigV1Alpha1, ExporterConfigV1Alpha1DriverInstance

logger = logging.getLogger(__name__)

MOCK_EXPORTS = {
    "power": {"type": "jumpstarter_driver_power.driver.MockPower"},
    "echo": {"type": "jumpstarter_driver_network.driver.EchoNetwork"},
}
# Bounds concurrent setup calls so pool creation does not turn into its own load test.
_SETUP_CONCURRENCY = 20
# Pause after a failed cycle so a persistent failure does not become a tight retry loop.
_FAILED_CYCLE_PAUSE = 0.5

Cycle = Callable[[int, dict[str, Any]], Awaitable[bool | None]]


def ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def deadline_exceeded(exc: BaseException) -> bool:
    """A gRPC call that ran out of its deadline; translate_grpc_exceptions keeps it as the cause."""
    cause = exc.__cause__
    return isinstance(cause, AioRpcError) and cause.code() == StatusCode.DEADLINE_EXCEEDED


def exporter_status(event: ObservedEvent) -> str | None:
    return event.obj.get("status", {}).get("exporterStatus")


def exporter_available(event: ObservedEvent) -> bool:
    return exporter_status(event) == "Available" and condition_true(event.obj, "Online")


class StepContext:
    """Resources and helpers for one repetition of one load step. Everything it creates carries the pool label."""

    def __init__(
        self,
        *,
        run_id: str,
        pool: str,
        kube: Kube,
        observer: Observer,
        ledger: Ledger,
        workdir: Path,
        step: Load,
        recorder: Recorder,
        mock_exporters: MockExportersConfig | None = None,
    ):
        mock_exporters = mock_exporters or MockExportersConfig()
        self.run_id = run_id
        self.pool = pool
        self.kube = kube
        self.observer = observer
        self.ledger = ledger
        self.workdir = workdir
        self.step = step
        self.recorder = recorder
        self.mock_exporter_runtime = mock_exporters.runtime
        self.labels = {RUN_LABEL: run_id, POOL_LABEL: pool}
        self.selector = f"{RUN_LABEL}={run_id},{POOL_LABEL}={pool}"
        self.clients: dict[str, ClientService] = {}
        self.exporters: list[str] = []
        self.window: tuple[float, float] | None = None
        self._measured_cycle_seconds = 0.0
        self.lost_exporters: list[str] = []
        self._created: list[tuple[str, str]] = []
        self._channels: list[Channel] = []
        self._processes: dict[str, Process] = {}
        self._hosts = MockExporterHosts(workdir=workdir, ledger=ledger, prefix=pool, per_host=mock_exporters.per_host)
        self._lease_count = 0

    def next_lease_name(self) -> str:
        self._lease_count += 1
        return f"{self.pool}-l{self._lease_count:06d}"

    async def create_clients_and_mock_exporters(self, *, clients: int, exporters: int) -> None:
        limiter = CapacityLimiter(_SETUP_CONCURRENCY)
        async with create_task_group() as tg:
            for i in range(clients):
                tg.start_soon(self._add_client, f"{self.pool}-c{i:04d}", limiter)
            for i in range(exporters):
                tg.start_soon(self._add_exporter, f"{self.pool}-e{i:04d}", limiter)

    async def _create(self, plural: str, name: str) -> None:
        after = self.observer.seq
        self._created.append((plural, name))
        await self.kube.create(plural, name, self.labels)
        await self.observer.wait(
            plural,
            name,
            lambda e: bool(e.obj.get("status", {}).get("credential")),
            after=after,
            timeout=self.step.operation_timeout,
            timed=False,
        )

    async def _add_client(self, name: str, limiter: CapacityLimiter) -> None:
        async with limiter:
            await self._create("clients", name)
            with fail_after(self.step.operation_timeout):
                config = await self.kube.clients.get_client_config(name, allow=[])
            channel = await config.channel()
            self._channels.append(channel)
            self.clients[name] = ClientService(channel=channel, namespace=self.kube.namespace)

    async def _add_exporter(self, name: str, limiter: CapacityLimiter) -> None:
        async with limiter:
            await self._create("exporters", name)
            await self.start_mock_exporter(name)
            self.exporters.append(name)

    async def start_mock_exporter(self, name: str) -> None:
        """Start a mock exporter runtime for an existing Exporter object; it connects as a real exporter."""
        with fail_after(self.step.operation_timeout):
            config = await self.kube.exporters.get_exporter_config(name)
        config.export = {k: ExporterConfigV1Alpha1DriverInstance.model_validate(v) for k, v in MOCK_EXPORTS.items()}
        path = self.workdir / f"{name}.yaml"
        ExporterConfigV1Alpha1.save(config, str(path))
        if self.mock_exporter_runtime == "hosted":
            await self._hosts.start(name, path)
            return
        with (self.workdir / f"{name}.log").open("ab") as log:
            process = await open_process(
                [sys.executable, "-m", "jumpstarter_cli", "run", "--exporter-config", str(path)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                # Our own signal handling decides when exporters stop, not the terminal's Ctrl-C.
                start_new_session=True,
            )
        self.ledger.add({"kind": "process", "pid": process.pid, "marker": str(path)})
        self._processes[name] = process

    async def stop_mock_exporter(self, name: str) -> list[str]:
        """Stop an exporter's mock runtime and remove its config. Returns failure messages."""
        failures: list[str] = []
        if (process := self._processes.pop(name, None)) is not None:
            await self._stop_process(name, process, failures)
        failures += await self._hosts.stop(name)
        (self.workdir / f"{name}.yaml").unlink(missing_ok=True)
        return failures

    async def wait_for_available_exporters(self) -> None:
        # shortcut: allows ~1s of startup per exporter since they all start at once; tune after larger runs.
        timeout = self.step.operation_timeout + len(self.exporters)

        async def wait_one(name: str) -> None:
            try:
                await self.observer.wait("exporters", name, exporter_available, after=0, timeout=timeout, timed=False)
            except TimeoutError:
                raise TimeoutError(
                    f"exporter {name} not available after {timeout:.0f}s, see the logs in {self.workdir}"
                ) from None

        async with create_task_group() as tg:
            for name in self.exporters:
                tg.start_soon(wait_one, name)

    async def run_workers(self, concurrency: int, cycle: Cycle) -> None:
        """Run closed-loop workers: each starts a new cycle as soon as its previous one finishes.

        Cycles starting during warmup are flagged and excluded from summaries. After the measurement
        window no new cycles start; cycles in flight finish, bounded by their own deadlines.

        A cycle returning True has recorded its sample itself, for instance into ``Buckets``, so its record is not
        written. Its duration still counts toward ``achieved_concurrency``.
        """
        start = time.monotonic()
        warm_end = start + self.step.warmup
        end = warm_end + self.step.duration
        self.window = (warm_end, end)

        async def worker(index: int) -> None:
            while (started := time.monotonic()) < end:
                record: dict[str, Any] = {
                    "worker": index,
                    "start_utc": datetime.now(UTC).isoformat(),
                    "warmup": started < warm_end,
                }
                recorded = False
                try:
                    recorded = bool(await cycle(index, record))
                    record["outcome"] = "ok"
                except TimeoutError:
                    record["outcome"] = "timeout"
                except UnobservedError as e:
                    record["outcome"] = "unobserved"
                    record["error"] = str(e)
                except Exception as e:  # noqa: BLE001 - every failure is a sample, not a crash
                    record["outcome"] = "timeout" if deadline_exceeded(e) else "error"
                    record["error"] = f"{type(e).__name__}: {e}"
                duration = time.monotonic() - started
                record["duration_ms"] = ms(duration)
                if not record["warmup"]:
                    self._measured_cycle_seconds += duration
                if not recorded:
                    self.recorder.write(record)
                if record["outcome"] != "ok":
                    await sleep(_FAILED_CYCLE_PAUSE)

        try:
            async with create_task_group() as tg:
                for i in range(concurrency):
                    tg.start_soon(worker, i)
        finally:
            # An interrupted run measured less than the configured duration.
            self.window = (warm_end, max(warm_end, min(time.monotonic(), end)))
            # Now, while the observer still has the history that cleanup forgets.
            self.lost_exporters = self.exporters_lost_during_measurement()

    @property
    def measured_seconds(self) -> float:
        return self.window[1] - self.window[0] if self.window else 0.0

    @property
    def achieved_concurrency(self) -> float | None:
        """Mean cycles in flight while measuring: the measured cycles' total time over the window.

        Approximate: cycles started near the end of the window count fully, even the part after it.
        """
        return round(self._measured_cycle_seconds / self.measured_seconds, 2) if self.measured_seconds else None

    def exporters_lost_during_measurement(self) -> list[str]:
        """Exporters seen offline inside the measurement window: capacity shortfall, not scheduler latency."""
        if self.window is None:
            return []
        begin, end = self.window
        lost = []
        for name in self.exporters:
            for event in self.observer.history("exporters", name):
                if begin <= event.monotonic <= end and (
                    exporter_status(event) == "Offline" or not condition_true(event.obj, "Online")
                ):
                    lost.append(name)
                    break
        return lost

    async def delete_owned_resources(self) -> list[str]:
        """Stop mock exporters and delete this pool's objects. Returns failure messages; never raises."""
        failures: list[str] = []
        with CancelScope(shield=True):

            async def stop(name: str) -> None:
                failures.extend(await self.stop_mock_exporter(name))

            async with create_task_group() as tg:
                for name in [*self._processes, *self._hosts.exporters]:
                    tg.start_soon(stop, name)
            await self._hosts.close()
            for channel in self._channels:
                await channel.close()
            after = self.observer.seq
            failures += await self.kube.delete_matching(self.selector)
            # Wait for deletion so the next repetition starts from an idle controller.
            for plural, name in self._created:
                if self.observer.latest(plural, name) is None:
                    continue
                try:
                    await self.observer.wait(
                        plural,
                        name,
                        lambda e: e.type == "DELETED",
                        after=after,
                        timeout=self.step.operation_timeout,
                        timed=False,
                    )
                except TimeoutError:
                    failures.append(f"{plural}/{name} not deleted after {self.step.operation_timeout:.0f}s")
                self.observer.forget(plural, name)
        return failures

    async def _stop_process(self, name: str, process: Process, failures: list[str]) -> None:
        # jmp run forwards SIGTERM to its child, which unregisters the exporter before exiting.
        process.terminate()
        with move_on_after(15):
            await process.wait()
            return
        signal_tree(process.pid, signal.SIGKILL)
        with move_on_after(5):
            await process.wait()
            return
        failures.append(f"mock exporter {name} (pid {process.pid}) did not exit")
