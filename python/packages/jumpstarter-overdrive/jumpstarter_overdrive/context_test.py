import sys
import time
from unittest.mock import AsyncMock

import pytest
import yaml
from anyio import fail_after, move_on_after, open_process, sleep

from . import context
from .cluster import POOL_LABEL, RUN_LABEL, Ledger
from .config import Load, MockExportersConfig
from .context import StepContext
from .observer import Observer
from .recorder import Recorder
from jumpstarter.config.common import ObjectMeta
from jumpstarter.config.exporter import ExporterConfigV1Alpha1

# Stands in for the tracked `jmp run` supervisor: sleeps until signaled.
SLEEPER = "import time; time.sleep(30)"
STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); " + SLEEPER
# Recovery tests use fake pidfds; these handle tests use ordinary subprocesses.
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="process handling reads /proc")


def available(name: str) -> dict:
    return {
        "metadata": {"name": name},
        "status": {"exporterStatus": "Available", "conditions": [{"type": "Online", "status": "True"}]},
    }


class FakeChannel:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeClientConfig:
    def __init__(self, channels: list[FakeChannel]):
        self.channels = channels

    async def channel(self):
        channel = FakeChannel()
        self.channels.append(channel)
        return channel


class FakeClients:
    def __init__(self):
        self.channels: list[FakeChannel] = []

    async def get_client_config(self, name, allow):
        return FakeClientConfig(self.channels)


class FakeExporters:
    def __init__(self, kube: "FakeKube"):
        self.kube = kube

    async def get_exporter_config(self, name):
        if self.kube.exporters_come_online:
            assert self.kube.observer is not None
            # The mock exporter registers right after it starts.
            self.kube.observer.record("exporters", "MODIFIED", available(name))
        return ExporterConfigV1Alpha1(
            metadata=ObjectMeta(namespace="perf", name=name), endpoint="grpc.example:443", token="t0ken"
        )


class FakeKube:
    """Answers overdrive's Kubernetes calls by recording the watch events the API server and controller would send."""

    namespace = "perf"
    api = None

    def __init__(self, observer: Observer | None = None, *, issue_credentials=True, undeletable=()):
        self.observer = observer
        self.issue_credentials = issue_credentials
        self.exporters_come_online = True
        self.undeletable = set(undeletable)
        self.objects: dict[tuple[str, str], dict[str, str]] = {}
        self.deleted: list[tuple[str, str]] = []
        self.selectors: list[str] = []
        self.sweep_failures: list[str] = []
        self.missing: list[str] = []
        self.policies: list[str] = []
        self.headroom: dict[str, float] = {}
        self.clients = FakeClients()
        self.exporters = FakeExporters(self)

    async def create(self, plural, name, labels):
        assert self.observer is not None
        self.objects[(plural, name)] = labels
        self.observer.record(plural, "ADDED", {"metadata": {"name": name, "labels": labels}})
        if self.issue_credentials:
            self.observer.record(
                plural, "MODIFIED", {"metadata": {"name": name}, "status": {"credential": {"name": f"{name}-client"}}}
            )

    async def delete(self, plural, name):
        self.deleted.append((plural, name))
        if name in self.undeletable:
            return  # held by a finalizer
        self.objects.pop((plural, name), None)
        if self.observer is not None:  # `cleanup` deletes without watching
            self.observer.record(plural, "DELETED", {"metadata": {"name": name}})

    async def delete_matching(self, label_selector):
        self.selectors.append(label_selector)
        wanted = dict(term.split("=") for term in label_selector.split(","))
        for (plural, name), labels in list(self.objects.items()):
            if wanted.items() <= labels.items():
                await self.delete(plural, name)
        return list(self.sweep_failures)

    async def missing_permissions(self):
        return self.missing

    async def access_policies(self):
        return self.policies

    async def cluster_info(self):
        return {"kubernetes": {"version": "v1.34.0"}, "nodes": {"unavailable": "403 Forbidden"}}

    async def quota_headroom(self):
        return self.headroom


def use_stand_in(monkeypatch, script: str = SLEEPER) -> None:
    async def stand_in(command, **kwargs):
        assert command[1:4] == ["-m", "jumpstarter_cli", "run"]
        return await open_process([sys.executable, "-c", script, *command[1:]], **kwargs)

    monkeypatch.setattr(context, "open_process", stand_in)
    monkeypatch.setattr(context, "stop_orphan", AsyncMock(return_value=True))


class FakeService:
    def __init__(self, channel, namespace):
        self.channel = channel
        self.namespace = namespace


def make_ctx(tmp_path, kube: FakeKube | None = None, step: Load | None = None) -> StepContext:
    observer = Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]
    if kube is None:
        kube = FakeKube()
    kube.observer = observer
    return StepContext(
        run_id="ovd-test",
        pool="ovd-test-s001-r001",
        kube=kube,  # ty: ignore[invalid-argument-type]
        observer=observer,
        ledger=Ledger(tmp_path / "owned.jsonl"),
        workdir=tmp_path,
        step=step or Load(warmup=0, duration=0.05, operation_timeout=0.05),
        recorder=Recorder(tmp_path / "operations.jsonl"),
        # These tests drive the `jmp run` process runtime through a stand-in; host_test.py covers hosted.
        mock_exporters=MockExportersConfig(runtime="process"),
    )


@pytest.fixture(autouse=True)
def _fake_client_service(monkeypatch):
    monkeypatch.setattr(context, "ClientService", FakeService)


@linux_only
@pytest.mark.anyio
async def test_mock_exporter_runs_with_mock_drivers_and_stops_on_sigterm(tmp_path, monkeypatch):
    use_stand_in(monkeypatch)
    ctx = make_ctx(tmp_path)
    await ctx.start_mock_exporter("e0")
    config_path = tmp_path / "e0.yaml"
    config = yaml.safe_load(config_path.read_text())
    assert list(config["export"]) == ["power"]
    assert config["export"]["power"]["type"] == "jumpstarter_driver_power.driver.MockPower"
    assert config["token"] == "t0ken"
    [entry] = ctx.ledger.entries()
    assert entry["version"] == 1 and entry["argv"][-1] == str(config_path)
    assert (tmp_path / "e0.log").exists()

    process, _ = ctx._processes["e0"]
    assert await ctx.stop_mock_exporter("e0") == []
    assert process.returncode is not None and process.returncode < 0
    assert not config_path.exists()
    # Stopping an exporter that is not running only removes its config.
    assert await ctx.stop_mock_exporter("e0") == []


@pytest.fixture
def _short_stop_deadlines(monkeypatch):
    monkeypatch.setattr(context, "move_on_after", lambda seconds: move_on_after(seconds / 100))


async def _start_stubborn(ctx: StepContext, monkeypatch, name: str):
    use_stand_in(monkeypatch, STUBBORN)
    await ctx.start_mock_exporter(name)
    with fail_after(5):
        while "ready" not in (ctx.workdir / f"{name}.log").read_text():
            await sleep(0.01)
    return ctx._processes[name][0]


@pytest.mark.anyio
@pytest.mark.usefixtures("_short_stop_deadlines")
async def test_mock_exporter_ignoring_sigterm_is_killed(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    process = await _start_stubborn(ctx, monkeypatch, "e0")
    assert await ctx.stop_mock_exporter("e0") == []
    assert process.returncode == -9


@pytest.mark.anyio
@pytest.mark.usefixtures("_short_stop_deadlines")
async def test_mock_exporter_that_survives_kill_is_reported(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    process = await _start_stubborn(ctx, monkeypatch, "e0")
    kill = process.kill
    monkeypatch.setattr(process, "kill", lambda: None)
    try:
        assert await ctx.stop_mock_exporter("e0") == [f"mock exporter e0 (pid {process.pid}) did not exit"]
    finally:
        kill()
        await process.wait()


@pytest.mark.anyio
@pytest.mark.usefixtures("_short_stop_deadlines")
async def test_an_unconfirmed_stop_keeps_the_process_for_a_teardown_retry(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    process = await _start_stubborn(ctx, monkeypatch, "e0")
    kill = process.kill
    monkeypatch.setattr(process, "kill", lambda: None)
    try:
        assert await ctx.stop_mock_exporter("e0") == [f"mock exporter e0 (pid {process.pid}) did not exit"]
        # Nothing was confirmed: the process stays in the inventory, with its config, for the retry.
        assert ctx._processes["e0"][0] is process
        assert (tmp_path / "e0.yaml").exists()
    finally:
        kill()
        await process.wait()
    # Teardown retries the still-tracked process and now confirms its exit.
    assert await ctx.delete_owned_resources() == []
    assert "e0" not in ctx._processes
    assert not (tmp_path / "e0.yaml").exists()


@pytest.mark.anyio
async def test_setup_and_cleanup_of_a_pool(tmp_path, monkeypatch):
    use_stand_in(monkeypatch)
    kube = FakeKube()
    ctx = make_ctx(tmp_path, kube, Load(operation_timeout=5))
    await ctx.create_clients_and_mock_exporters(clients=2, exporters=2)
    pool = ctx.pool
    assert sorted(ctx.clients) == [f"{pool}-c0000", f"{pool}-c0001"]
    assert all(s.namespace == "perf" for s in ctx.clients.values())
    assert sorted(ctx.exporters) == [f"{pool}-e0000", f"{pool}-e0001"]
    assert all(labels == {RUN_LABEL: "ovd-test", POOL_LABEL: pool} for labels in kube.objects.values())
    assert len([e for e in ctx.ledger.entries() if e["kind"] == "process"]) == 2
    await ctx.wait_for_available_exporters()

    processes = [process for process, _ in ctx._processes.values()]
    assert await ctx.delete_owned_resources() == []
    assert all(p.returncode is not None for p in processes)
    assert all(channel.closed for channel in kube.clients.channels)
    assert kube.selectors == [ctx.selector]
    assert kube.objects == {}
    assert not any(ctx.observer.history(plural, name) for plural, name in kube.deleted)
    assert list(tmp_path.glob("*.yaml")) == []


@pytest.mark.anyio
async def test_client_without_credential_times_out(tmp_path):
    ctx = make_ctx(tmp_path, FakeKube(issue_credentials=False))
    with pytest.RaisesGroup(TimeoutError):
        await ctx.create_clients_and_mock_exporters(clients=1, exporters=0)
    # Recorded before the wait, so cleanup still deletes it.
    assert ctx._created == [("clients", f"{ctx.pool}-c0000")]


@pytest.mark.anyio
async def test_unavailable_exporter_names_its_log(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.exporters = ["e0"]
    ctx.observer.record("exporters", "MODIFIED", {"metadata": {"name": "e0"}, "status": {"exporterStatus": "Offline"}})
    with pytest.raises(TimeoutError, match=r"exporters not available after 1s: e0; see logs in"):
        await ctx.wait_for_available_exporters()


@pytest.mark.anyio
async def test_recording_intent_failure_prevents_spawn(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    spawn = AsyncMock()
    monkeypatch.setattr(context, "open_process", spawn)

    def fail(entry):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(ctx.ledger, "add", fail)
    with pytest.raises(OSError, match="ledger unavailable"):
        await ctx.start_mock_exporter("e0")
    spawn.assert_not_awaited()
    assert not ctx._processes


@pytest.mark.anyio
async def test_already_exited_supervisor_is_reaped_and_verified(tmp_path, monkeypatch):
    from unittest.mock import Mock

    ctx = make_ctx(tmp_path)
    process = Mock(pid=42, returncode=0, terminate=Mock(side_effect=ProcessLookupError), wait=AsyncMock())
    intent = {"kind": "process", "version": 1}
    ctx._processes["e0"] = (process, intent)
    verify = AsyncMock(return_value=True)
    monkeypatch.setattr(context, "stop_orphan", verify)
    assert not await ctx.stop_mock_exporter("e0")
    process.wait.assert_awaited()
    process.kill.assert_not_called()
    verify.assert_awaited_once_with(intent, grace=2)


@pytest.mark.anyio
async def test_cleanup_reports_stuck_objects_and_sweep_failures(tmp_path):
    kube = FakeKube(undeletable={"ovd-test-s001-r001-c0000"})
    kube.sweep_failures = ["delete leases/x: Forbidden"]
    ctx = make_ctx(tmp_path, kube, Load(operation_timeout=0.05))
    await ctx.create_clients_and_mock_exporters(clients=2, exporters=0)
    # Never observed, so cleanup does not wait for its deletion.
    ctx._created.append(("leases", "ghost"))
    failures = await ctx.delete_owned_resources()
    assert failures == ["delete leases/x: Forbidden", "clients/ovd-test-s001-r001-c0000 not deleted after 0s"]


def test_exporters_lost_during_measurement(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.exporters = ["e0", "e1", "e2", "e3"]
    assert ctx.exporters_lost_during_measurement() == []
    observer = ctx.observer
    offline = {"exporterStatus": "Offline", "conditions": [{"type": "Online", "status": "False"}]}
    observer.record("exporters", "MODIFIED", {"metadata": {"name": "e2"}, "status": offline})
    time.sleep(0.001)
    begin = time.monotonic()
    observer.record("exporters", "MODIFIED", {"metadata": {"name": "e0"}, "status": offline})
    observer.record("exporters", "MODIFIED", available("e1"))
    observer.record("exporters", "MODIFIED", {"metadata": {"name": "e3"}, "status": {"exporterStatus": "Available"}})
    ctx.window = (begin, time.monotonic())
    assert ctx.exporters_lost_during_measurement() == ["e0", "e3"]
