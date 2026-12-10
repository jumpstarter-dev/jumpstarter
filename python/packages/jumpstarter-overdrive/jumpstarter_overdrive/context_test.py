import base64
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from anyio import fail_after, move_on_after, open_process, sleep
from kubernetes_asyncio.client.models import V1ObjectMeta, V1OwnerReference, V1Secret

from . import context
from .cluster import _NONCE_ENV, POOL_LABEL, RUN_LABEL, Ledger, NotOwnedError
from .config import Load, MockExportersConfig
from .context import StepContext
from .observer import Observer
from .recorder import Recorder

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
    """The typed exporter APIs start_mock_exporter uses, serving snapshots and credential Secrets.

    ``secret_owner_uid`` models the Secret's controller owner: None derives it from the object
    that currently holds the exporter name, "" serves a Secret with no owner reference, and any
    other value is that UID.
    """

    def __init__(self, kube: "FakeKube"):
        self.kube = kube
        self.core_api = self
        self.secret_reads = 0
        self.secret_owner_uid: str | None = None

    async def get_exporter(self, name):
        if self.kube.exporters_come_online:
            assert self.kube.observer is not None
            # The mock exporter registers right after it starts.
            self.kube.observer.record("exporters", "MODIFIED", available(name))
        return SimpleNamespace(
            metadata=SimpleNamespace(uid=self.kube.uids.get(("exporters", name)), namespace="perf", name=name),
            status=SimpleNamespace(credential=SimpleNamespace(name=f"{name}-token"), endpoint="grpc.example:443"),
        )

    async def get_ca_bundle(self):
        return "ca"

    async def read_namespaced_secret(self, secret_name, namespace):
        self.secret_reads += 1
        owner = (
            self.kube.uids.get(("exporters", secret_name.removesuffix("-token")))
            if self.secret_owner_uid is None
            else self.secret_owner_uid
        )
        references = (
            [
                V1OwnerReference(
                    api_version="jumpstarter.dev/v1alpha1",
                    kind="Exporter",
                    name=secret_name,
                    uid=owner,
                    controller=True,
                )
            ]
            if owner
            else None
        )
        return V1Secret(
            metadata=V1ObjectMeta(owner_references=references),
            data={"token": base64.b64encode(b"t0ken").decode()},
        )


class FakeKube:
    """Answers overdrive's Kubernetes calls by recording the watch events the API server and controller would send."""

    namespace = "perf"
    # The runner wraps this client for monitoring, which stays unused unless a test configures it.
    api = SimpleNamespace(api_client=object())

    def __init__(self, observer: Observer | None = None, *, issue_credentials=True, undeletable=()):
        self.observer = observer
        self.issue_credentials = issue_credentials
        self.exporters_come_online = True
        self.undeletable = set(undeletable)
        self.objects: dict[tuple[str, str], dict[str, str]] = {}
        self.uids: dict[tuple[str, str], str] = {}
        self.deleted: list[tuple[str, str]] = []
        self.selectors: list[str] = []
        self.sweep_failures: list[str] = []
        self.missing: list[str] = []
        self.policies: list[str] = []
        self.headroom: dict[str, float] = {}
        self.cluster_components: list = []
        self.clients = FakeClients()
        self.exporters = FakeExporters(self)

    async def create(self, plural, name, labels):
        assert self.observer is not None
        self.objects[(plural, name)] = labels
        self.uids[(plural, name)] = f"uid-{name}"
        self.observer.record(plural, "ADDED", {"metadata": {"name": name, "labels": labels}})
        if self.issue_credentials:
            self.observer.record(
                plural, "MODIFIED", {"metadata": {"name": name}, "status": {"credential": {"name": f"{name}-client"}}}
            )
        return f"uid-{name}"

    async def delete(self, plural, name, uid=None):
        self.deleted.append((plural, name))
        if name in self.undeletable:
            return  # held by a finalizer
        self.objects.pop((plural, name), None)
        self.uids.pop((plural, name), None)
        if self.observer is not None:  # `cleanup` deletes without watching
            self.observer.record(plural, "DELETED", {"metadata": {"name": name}})

    async def delete_matching(self, label_selector):
        self.selectors.append(label_selector)
        wanted = dict(term.split("=") for term in label_selector.split(","))
        for (plural, name), labels in list(self.objects.items()):
            if wanted.items() <= labels.items():
                await self.delete(plural, name)
        return list(self.sweep_failures)

    async def missing_permissions(self, extra=()):
        return self.missing

    async def access_policies(self):
        return self.policies

    async def cluster_info(self, components):
        self.cluster_components.append(components)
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


def make_ctx(
    tmp_path, kube: FakeKube | None = None, step: Load | None = None, drop_env: str | None = None
) -> StepContext:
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
        drop_env=drop_env,
    )


@pytest.fixture(autouse=True)
def _fake_client_service(monkeypatch):
    monkeypatch.setattr(context, "ClientService", FakeService)


@linux_only
@pytest.mark.anyio
async def test_mock_exporter_runs_with_mock_drivers_and_stops_on_sigterm(tmp_path, monkeypatch):
    use_stand_in(monkeypatch)
    ctx = make_ctx(tmp_path)
    uid = await ctx.kube.create("exporters", "e0", ctx.labels)
    await ctx.start_mock_exporter("e0", uid=uid)
    config_path = tmp_path / "e0.yaml"
    config = yaml.safe_load(config_path.read_text())
    assert list(config["export"]) == ["power", "echo"]
    assert config["export"]["power"]["type"] == "jumpstarter_driver_power.driver.MockPower"
    assert config["export"]["echo"]["type"] == "jumpstarter_driver_network.driver.EchoNetwork"
    assert config["token"] == "t0ken"
    # The exact created object's owned credential: one snapshot, one Secret read, its token.
    assert ctx.kube.exporters.secret_reads == 1  # ty: ignore[missing-attribute]
    [entry] = ctx.ledger.entries()
    assert entry["version"] == 1 and entry["argv"][-1] == str(config_path)
    assert (tmp_path / "e0.log").exists()

    process, _ = ctx._processes["e0"]
    assert await ctx.stop_mock_exporter("e0") == []
    assert process.returncode is not None and process.returncode < 0
    assert not config_path.exists()
    # Stopping an exporter that is not running only removes its config.
    assert await ctx.stop_mock_exporter("e0") == []


@linux_only
@pytest.mark.anyio
async def test_mock_exporter_environment_drops_only_the_configured_token_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("OVD_TEST_BEARER", "secret-token")
    monkeypatch.setenv("OVD_TEST_KEPT", "kept")
    ctx = make_ctx(tmp_path, drop_env="OVD_TEST_BEARER")
    captured = {}

    async def stand_in(command, **kwargs):
        captured.update(kwargs)
        return await open_process([sys.executable, "-c", SLEEPER, *command[1:]], **kwargs)

    monkeypatch.setattr(context, "open_process", stand_in)
    monkeypatch.setattr(context, "stop_orphan", AsyncMock(return_value=True))
    uid = await ctx.kube.create("exporters", "e0", ctx.labels)
    await ctx.start_mock_exporter("e0", uid=uid)
    # The configured monitoring token variable never reaches the child; the launch nonce
    # (the orphan-matching provenance marker) and the rest of the environment do.
    assert "OVD_TEST_BEARER" not in captured["env"]
    assert captured["env"]["OVD_TEST_KEPT"] == "kept"
    assert _NONCE_ENV in captured["env"]
    await ctx.stop_mock_exporter("e0")


@pytest.mark.anyio
async def test_start_refuses_a_replacement_at_the_created_name(tmp_path):
    ctx = make_ctx(tmp_path)
    uid = await ctx.kube.create("exporters", "e0", ctx.labels)
    # A same-name replacement carries the pool labels but not the created object's UID: the
    # snapshot is rejected before the credential Secret is ever read.
    ctx.kube.uids[("exporters", "e0")] = "foreign-uid"  # ty: ignore[missing-attribute]
    with pytest.raises(NotOwnedError, match="not the created object"):
        await ctx.start_mock_exporter("e0", uid=uid)
    assert ctx.kube.exporters.secret_reads == 0  # ty: ignore[missing-attribute]
    assert not ctx._processes
    assert not (tmp_path / "e0.yaml").exists()

    # An object that vanished reads the same: never a credential read under a stale name.
    ctx.kube.objects.pop(("exporters", "e0"))  # ty: ignore[missing-attribute]
    ctx.kube.uids.pop(("exporters", "e0"), None)  # ty: ignore[missing-attribute]
    with pytest.raises(NotOwnedError, match="not the created object"):
        await ctx.start_mock_exporter("e0", uid=uid)
    assert ctx.kube.exporters.secret_reads == 0  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_start_rejects_a_credential_secret_not_owned_by_the_created_object(tmp_path):
    ctx = make_ctx(tmp_path)
    uid = await ctx.kube.create("exporters", "e0", ctx.labels)
    # The snapshot is the created object, but its credential Secret is not: the token exists
    # (the Secret was read) yet is never decoded into a config or a process.
    ctx.kube.exporters.secret_owner_uid = "foreign-uid"  # ty: ignore[missing-attribute]
    with pytest.raises(NotOwnedError, match="credential Secret is not owned"):
        await ctx.start_mock_exporter("e0", uid=uid)
    assert ctx.kube.exporters.secret_reads == 1  # ty: ignore[missing-attribute]
    assert not ctx._processes
    assert not (tmp_path / "e0.yaml").exists()

    # A Secret without any owner reference is rejected the same way.
    ctx.kube.exporters.secret_owner_uid = ""  # ty: ignore[missing-attribute]
    with pytest.raises(NotOwnedError, match="credential Secret is not owned"):
        await ctx.start_mock_exporter("e0", uid=uid)
    assert ctx.kube.exporters.secret_reads == 2  # ty: ignore[missing-attribute]


@pytest.fixture
def _short_stop_deadlines(monkeypatch):
    monkeypatch.setattr(context, "move_on_after", lambda seconds: move_on_after(seconds / 100))


async def _start_stubborn(ctx: StepContext, monkeypatch, name: str):
    use_stand_in(monkeypatch, STUBBORN)
    uid = await ctx.kube.create("exporters", name, ctx.labels)
    await ctx.start_mock_exporter(name, uid=uid)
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
        await ctx.start_mock_exporter("e0", uid=await ctx.kube.create("exporters", "e0", ctx.labels))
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
