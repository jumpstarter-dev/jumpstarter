import base64
import logging
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from anyio import CancelScope, CapacityLimiter, create_task_group, fail_after, move_on_after, open_process, sleep
from anyio.abc import Process
from grpc import StatusCode
from grpc.aio import AioRpcError, Channel
from jumpstarter_kubernetes.exceptions import CredentialNotReadyError

from .cluster import POOL_LABEL, RUN_LABEL, Kube, Ledger, NotOwnedError, stop_orphan
from .config import Load, MockExportersConfig
from .host import MockExporterHosts
from .observer import ObservedEvent, Observer, ObserverUnavailableError, UnobservedError, condition_true
from .recorder import Recorder
from jumpstarter.client.grpc import ClientService
from jumpstarter.config.common import ObjectMeta
from jumpstarter.config.exporter import ExporterConfigV1Alpha1, ExporterConfigV1Alpha1DriverInstance
from jumpstarter.config.tls import TLSConfigV1Alpha1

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


class HaltRepetitionError(Exception):
    """A cycle left state the run no longer tracks, such as a stop that was never confirmed.

    Unlike an ordinary cycle failure, this ends the repetition so its teardown runs instead of
    letting later cycles measure the leftover load.
    """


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
        drop_env: str | None = None,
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
        # Name of the one environment variable child processes must not inherit, when
        # configured (the monitoring bearer); None keeps the environment unchanged.
        self.drop_env = drop_env
        self.labels = {RUN_LABEL: run_id, POOL_LABEL: pool}
        self.selector = f"{RUN_LABEL}={run_id},{POOL_LABEL}={pool}"
        self.clients: dict[str, ClientService] = {}
        self.exporters: list[str] = []
        self.window: tuple[float, float] | None = None
        self._measured_cycle_seconds = 0.0
        self.lost_exporters: list[str] = []
        self._created: list[tuple[str, str]] = []
        self._channels: list[Channel] = []
        self._processes: dict[str, tuple[Process, dict[str, Any]]] = {}
        self._hosts = MockExporterHosts(
            workdir=workdir, ledger=ledger, prefix=pool, per_host=mock_exporters.per_host, drop_env=drop_env
        )
        self._lease_count = 0

    def next_lease_name(self) -> str:
        self._lease_count += 1
        name = f"{self.pool}-l{self._lease_count:06d}"
        self.observer.track_lease(name)
        return name

    async def create_clients_and_mock_exporters(self, *, clients: int, exporters: int) -> None:
        limiter = CapacityLimiter(_SETUP_CONCURRENCY)
        async with create_task_group() as tg:
            for i in range(clients):
                tg.start_soon(self._add_client, f"{self.pool}-c{i:04d}", limiter)
            for i in range(exporters):
                tg.start_soon(self._add_exporter, f"{self.pool}-e{i:04d}", limiter)

    async def _create(self, plural: str, name: str) -> str:
        after = self.observer.seq
        self._created.append((plural, name))
        uid = await self.kube.create(plural, name, self.labels)
        await self.observer.wait(
            plural,
            name,
            lambda e: bool(e.obj.get("status", {}).get("credential")),
            after=after,
            timeout=self.step.operation_timeout,
            timed=False,
        )
        return uid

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
            uid = await self._create("exporters", name)
            await self.start_mock_exporter(name, uid=uid)
            self.exporters.append(name)

    async def start_mock_exporter(self, name: str, *, uid: str) -> None:
        """Start a mock exporter runtime for an existing Exporter object; it connects as a real exporter."""
        with fail_after(self.step.operation_timeout):
            config = await self._bound_exporter_config(name, uid)
        config.export = {k: ExporterConfigV1Alpha1DriverInstance.model_validate(v) for k, v in MOCK_EXPORTS.items()}
        path = self.workdir / f"{name}.yaml"
        ExporterConfigV1Alpha1.save(config, str(path))
        if self.mock_exporter_runtime == "hosted":
            await self._hosts.start(name, path)
            return
        argv = [sys.executable, "-m", "jumpstarter_cli", "run", "--exporter-config", str(path)]
        intent, env = self.ledger.process_intent(argv, drop_env=self.drop_env)
        with (self.workdir / f"{name}.log").open("ab") as log:
            process = await open_process(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                # Our own signal handling decides when exporters stop, not the terminal's Ctrl-C.
                start_new_session=True,
            )
            self._processes[name] = (process, intent)

    async def _bound_exporter_config(self, name: str, uid: str) -> ExporterConfigV1Alpha1:
        """The credential config of the exact exporter object this run created.

        One typed snapshot decides: it must be the created object, and its credential Secret's
        controller owner must be that same object, or no token is decoded. A same-name
        replacement, a vanished object, or a foreign credential can never supply a token.
        """
        exporter = await self.kube.exporters.get_exporter(name)
        if exporter.metadata.uid != uid:
            raise NotOwnedError(f"exporter {name} is not the created object (read uid {exporter.metadata.uid!r})")
        if exporter.status is None or exporter.status.credential is None:
            raise CredentialNotReadyError("exporter", name)
        secret = await self.kube.exporters.core_api.read_namespaced_secret(
            exporter.status.credential.name, self.kube.namespace
        )
        # The controller sets the credential Secret's controller owner reference to the exporter
        # (ensureSecret -> SetControllerReference, present since v0.9.0), so anything else means
        # the Secret is not this exporter's credential.
        owners = secret.metadata.owner_references if secret.metadata else None
        if not any(ref.controller and ref.uid == uid for ref in owners or []):
            raise NotOwnedError(f"exporter {name}: the credential Secret is not owned by the created object")
        token = base64.b64decode(secret.data["token"]).decode("utf8")
        return ExporterConfigV1Alpha1(
            alias=name,
            metadata=ObjectMeta(namespace=exporter.metadata.namespace, name=exporter.metadata.name),
            endpoint=exporter.status.endpoint,
            token=token,
            export={},
            tls=TLSConfigV1Alpha1(ca=await self.kube.exporters.get_ca_bundle()),
        )

    async def stop_mock_exporter(self, name: str) -> list[str]:
        """Stop an exporter's mock runtime and remove its config. Returns failure messages."""
        failures: list[str] = []
        if (tracked := self._processes.get(name)) is not None:
            process, intent = tracked
            await self._stop_process(name, process, intent, failures)
        hosted_failures = await self._hosts.stop(name)
        if not failures and not hosted_failures:
            # Keep the config while the stop is unconfirmed: the host may still be running the exporter.
            # Only a confirmed stop forgets the process: an unconfirmed one stays tracked, with its
            # config, so a later teardown can retry it.
            self._processes.pop(name, None)
            (self.workdir / f"{name}.yaml").unlink(missing_ok=True)
        return failures + hosted_failures

    async def wait_for_available_exporters(self) -> None:
        # shortcut: allows ~1s of startup per exporter since they all start at once; tune after larger runs.
        timeout = self.step.operation_timeout + len(self.exporters)

        def unready() -> list[str]:
            return [
                name
                for name in self.exporters
                if (event := self.observer.latest("exporters", name)) is None
                or event.type == "DELETED"
                or not exporter_available(event)
            ]

        try:
            await self.observer.wait_until(lambda: not unready(), timeout=timeout)
        except TimeoutError:
            names = ", ".join(unready())
            message = f"exporters not available after {timeout:.0f}s: {names}; see logs in {self.workdir}"
            raise TimeoutError(message) from None

    def begin_halt(self) -> None:
        """Stop admitting new sibling cycles at once, without ending this one.

        Called the moment cleanup knows a halt will be required — before it awaits more
        deletion work — so no sibling starts a cycle against the unconfirmed state while
        this worker's protected cleanup is still running. The repetition still ends via
        ``halt`` once the cleanup finishes; in-flight cycles are unaffected.
        """
        self.halted = True

    def halt(self, message: str) -> None:
        """Stop admitting new sibling cycles at once, then end the repetition with ``message``.

        Called the moment a halt is known — typically before the cycle's shielded cleanup runs —
        so workers between cycles do not start new ones against unconfirmed state. In-flight
        cycles and their protected cleanups are unaffected; errors are raised as usual.
        """
        self.begin_halt()
        raise HaltRepetitionError(message)

    async def run_workers(self, concurrency: int, cycle: Cycle) -> None:  # noqa: C901 - one linear worker loop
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
        self.halted = False

        async def worker(index: int) -> None:
            halt: HaltRepetitionError | None = None
            while (started := time.monotonic()) < end and not self.halted:
                record: dict[str, Any] = {
                    "worker": index,
                    "start_utc": datetime.now(UTC).isoformat(),
                    "warmup": started < warm_end,
                }
                recorded = False
                try:
                    recorded = bool(await cycle(index, record))
                    record["outcome"] = "ok"
                except HaltRepetitionError as e:
                    # Unconfirmed state, such as a stop the host never acknowledged: an ordinary
                    # failed cycle in the outcome counts, then the repetition ends instead of
                    # starting another cycle. No worker admits a new cycle against the
                    # unconfirmed state, including while this one's shielded cleanup runs.
                    self.halted = True
                    record["outcome"] = "error"
                    record["error"] = f"{type(e).__name__}: {e}"
                    halt = e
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
                if halt is not None:
                    raise halt
                if record["outcome"] != "ok":
                    await sleep(_FAILED_CYCLE_PAUSE)

        try:
            async with create_task_group() as tg:
                for i in range(concurrency):
                    tg.start_soon(worker, i)
        except BaseExceptionGroup as eg:
            # anyio wraps what child tasks raise; a lone halt stands for itself so callers can catch it.
            if len(eg.exceptions) == 1 and isinstance(eg.exceptions[0], HaltRepetitionError):
                raise eg.exceptions[0] from None
            raise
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
                    event.type == "DELETED"
                    or exporter_status(event) == "Offline"
                    or not condition_true(event.obj, "Online")
                ):
                    lost.append(name)
                    break
        return lost

    async def delete_owned_resources(self) -> list[str]:  # noqa: C901 - a linear teardown checklist
        """Stop mock exporters and delete this pool's objects. Returns failure messages; never raises."""
        failures: list[str] = []
        with CancelScope(shield=True):

            async def stop(name: str) -> None:
                try:
                    failures.extend(await self.stop_mock_exporter(name))
                except Exception as e:  # noqa: BLE001 - one stop raising must not skip the others or the host close
                    failures.append(f"stop {name}: {e}")

            async with create_task_group() as tg:
                for name in [*self._processes, *self._hosts.exporters]:
                    tg.start_soon(stop, name)
            await self._hosts.close()
            for channel in self._channels:
                await channel.close()
            after = self.observer.seq
            failures += await self.kube.delete_matching(self.selector)
            # Wait for deletion so the next repetition starts from an idle controller.
            try:
                if self.observer.unavailable:
                    raise ObserverUnavailableError("watch confirmation unavailable")
                for plural, name in self._created:
                    latest = self.observer.latest(plural, name)
                    if latest is None or latest.type == "DELETED":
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
            except ObserverUnavailableError as e:
                failures.append(str(e))
            finally:
                for plural, name in self._created:
                    self.observer.forget(plural, name)
        return failures

    async def _stop_process(self, name: str, process: Process, intent: dict[str, Any], failures: list[str]) -> None:
        # jmp run forwards SIGTERM to its child, which unregisters the exporter before exiting.
        with suppress(ProcessLookupError):
            process.terminate()
        with move_on_after(15):
            await process.wait()
        if not await stop_orphan(intent, grace=2):
            failures.append(f"mock exporter {name}: could not verify that all run-owned processes exited")
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        with move_on_after(5):
            await process.wait()
            return
        failures.append(f"mock exporter {name} (pid {process.pid}) did not exit")
