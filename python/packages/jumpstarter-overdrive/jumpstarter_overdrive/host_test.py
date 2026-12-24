import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from anyio import Event, create_task_group, fail_after, open_process, sleep, sleep_forever

from . import host
from .cluster import Ledger
from .context import MOCK_EXPORTS
from .context_test import FakeKube, linux_only, make_ctx
from .host import MockExporterHosts, format_reply, parse_request
from jumpstarter.config.exporter import ExporterConfigV1Alpha1


def test_parse_request():
    assert parse_request(b'{"op": "start", "name": "e1", "config": "/x/e1.yaml"}') == ("start", "e1", "/x/e1.yaml")
    assert parse_request(b'{"op": "stop", "name": "e1"}') == ("stop", "e1", None)


@pytest.mark.parametrize(
    "line",
    [
        b"not json",
        b'["start"]',
        b'{"op": "restart", "name": "e1"}',
        b'{"op": "stop", "name": ""}',
        b'{"op": "start", "name": "e1"}',
        b'{"op": "stop", "name": "e1", "config": "/x/e1.yaml"}',
    ],
)
def test_parse_request_rejects(line):
    with pytest.raises((ValueError, TypeError)):
        parse_request(line)


def test_format_reply():
    assert json.loads(format_reply("stop", "e1")) == {"op": "stop", "name": "e1", "ok": True}
    assert json.loads(format_reply("stop", "e1", "boom")) == {"op": "stop", "name": "e1", "error": "boom"}


def _config(tmp_path, name):
    # Nothing listens on the endpoint, so the exporter fails to register and ends; its host keeps running.
    config = ExporterConfigV1Alpha1.model_validate(
        {
            "metadata": {"namespace": "perf", "name": name},
            "endpoint": "127.0.0.1:1",
            "token": "x",
            "export": MOCK_EXPORTS,
        }
    )
    path = tmp_path / f"{name}.yaml"
    ExporterConfigV1Alpha1.save(config, str(path))
    return path


@linux_only
@pytest.mark.anyio
async def test_hosts_pack_exporters_and_reuse_freed_slots(tmp_path):
    ledger = Ledger(tmp_path / "owned.jsonl")
    hosts = MockExporterHosts(workdir=tmp_path, ledger=ledger, prefix="pool", per_host=2)
    try:
        for name in ("e0", "e1", "e2"):
            await hosts.start(name, _config(tmp_path, name))
        assert [sorted(h.exporters) for h in hosts._hosts] == [["e0", "e1"], ["e2"]]
        entries = ledger.entries()
        assert [e["argv"][-1] for e in entries] == [str(h.log) for h in hosts._hosts]
        assert all(e["version"] == 1 for e in entries)

        assert await hosts.stop("e0") == []
        await hosts.start("e3", _config(tmp_path, "e3"))
        assert [sorted(h.exporters) for h in hosts._hosts] == [["e1", "e3"], ["e2"]]
        assert await hosts.stop("unknown") == []

        with pytest.raises(RuntimeError, match="FileNotFoundError"):
            await hosts.start("e4", tmp_path / "missing.yaml")
        assert sorted(hosts.exporters) == ["e1", "e2", "e3"]
    finally:
        processes = [h.process for h in hosts._hosts]
        await hosts.close()
    # Closed hosts exit on their own rather than being killed.
    assert [p.returncode for p in processes] == [0, 0]


@linux_only
@pytest.mark.anyio
async def test_a_dead_host_with_capacity_is_not_selected_for_new_exporters(tmp_path):
    # A host that exited during pool fill keeps its slot accounting for teardown, but a fresh
    # exporter must not be admitted to the dead process: selection skips it and a replacement
    # host is spawned instead of failing the setup.
    ledger = Ledger(tmp_path / "owned.jsonl")
    hosts = MockExporterHosts(workdir=tmp_path, ledger=ledger, prefix="pool", per_host=2)
    try:
        await hosts.start("e0", _config(tmp_path, "e0"))
        (dead, *_) = hosts._hosts
        dead.process.kill()
        await dead.process.wait()
        await hosts.start("e1", _config(tmp_path, "e1"))
        assert len(hosts._hosts) == 2
        assert dead.process.returncode is not None
        assert dead.exporters == {"e0"}
        assert hosts._hosts[1].process.returncode is None
        assert hosts._hosts[1].exporters == {"e1"}
    finally:
        await hosts.close()


# Stands in for a host process: answers every request with ok, except that for `fail_op` it does `mode`.
STAND_IN_HOST = """
import json, sys, time
fail_op, mode = sys.argv[1:]
started = set()
for line in sys.stdin:
    request = json.loads(line)
    reply = {"op": request["op"], "name": request["name"]}
    if request["op"] != fail_op:
        result = {"ok": True}
        if mode == "drop" and request["name"] not in started:
            result = {"error": "start was not delivered"}
        print(json.dumps({**reply, **result}), flush=True)
    elif mode == "drop":
        started.add(request["name"])
    elif mode == "silent":
        time.sleep(30)
    elif mode == "die":
        break
    elif mode == "error":
        print(json.dumps({**reply, "error": "boom"}), flush=True)
    elif mode == "no-result":
        print(json.dumps(reply), flush=True)
    else:
        print(mode, flush=True)
"""

# (what the host does for the failing request, the error the runner reports)
FAILURES = [
    ("error", "boom"),
    ("silent", "no reply from host process"),
    ("die", "exited, see"),
    ("not json", "malformed reply"),
    ("[]", "malformed reply"),
    ('{"op": "x"}', "malformed reply"),
    ("no-result", "malformed reply"),
    ('{"op": [], "name": "e0"}', "malformed reply"),
    ('{"op": "x"', "malformed reply"),
    ("x" * 200, "malformed reply"),
]


def use_stand_in_host(monkeypatch, fail_op: str = "none", mode: str = "") -> None:
    async def stand_in(command, **kwargs):
        assert command[1:3] == ["-m", "jumpstarter_overdrive.host"]
        return await open_process([sys.executable, "-c", STAND_IN_HOST, fail_op, mode], **kwargs)

    monkeypatch.setattr(host, "open_process", stand_in)
    monkeypatch.setattr(host, "_MAX_LINE", 100)
    # Starting the stand-in interpreter can take seconds on a loaded runner, so only a request that must go
    # unanswered gets the short timeout; tests that need a silent later request shorten it themselves.
    monkeypatch.setattr(host, "_REPLY_TIMEOUT", 0.2 if mode == "silent" and fail_op == "start" else 5)


@pytest.mark.anyio
async def test_host_spawn_drops_only_the_configured_token_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("OVD_TEST_BEARER", "secret-token")
    monkeypatch.setenv("OVD_TEST_KEPT", "kept")
    captured = {}

    async def stand_in(command, **kwargs):
        captured.update(kwargs)
        return await open_process([sys.executable, "-c", STAND_IN_HOST, "none", ""], **kwargs)

    monkeypatch.setattr(host, "open_process", stand_in)
    hosts = MockExporterHosts(
        workdir=tmp_path,
        ledger=Ledger(tmp_path / "owned.jsonl"),
        prefix="pool",
        per_host=2,
        drop_env="OVD_TEST_BEARER",
    )
    try:
        await hosts.start("e0", tmp_path / "e0.yaml")
        # The configured monitoring token variable never reaches the host; the rest of the
        # environment, including the launch nonce, does.
        assert "OVD_TEST_BEARER" not in captured["env"]
        assert captured["env"]["OVD_TEST_KEPT"] == "kept"
        assert "JUMPSTARTER_OVERDRIVE_LAUNCH_NONCE" in captured["env"]
    finally:
        await hosts.close()


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "error"), FAILURES)
async def test_failed_start_request_raises(tmp_path, monkeypatch, mode, error):
    use_stand_in_host(monkeypatch, "start", mode)
    hosts = MockExporterHosts(workdir=tmp_path, ledger=Ledger(tmp_path / "owned.jsonl"), prefix="pool", per_host=2)
    try:
        with pytest.raises(RuntimeError, match=f"mock exporter e0: .*{error}"):
            await hosts.start("e0", tmp_path / "e0.yaml")
        assert hosts.exporters == ([] if mode == "error" else ["e0"])
        assert hosts._hosts[0].exporters == (set() if mode == "error" else {"e0"})
    finally:
        await hosts.close()


@pytest.mark.anyio
async def test_host_can_stop_an_exporter_still_starting(monkeypatch):
    entering, exited = Event(), Event()

    @asynccontextmanager
    async def create_exporter():
        entering.set()
        try:
            await sleep_forever()
            yield
        finally:
            exited.set()

    monkeypatch.setattr(ExporterConfigV1Alpha1, "load_path", lambda _: SimpleNamespace(create_exporter=create_exporter))
    server = host.ExporterHost()
    async with create_task_group() as tg:
        tg.start_soon(server._serve_exporter, "e0", Path("e0.yaml"))
        with fail_after(2):
            await entering.wait()
            assert await server._stop("e0") is None
        assert exited.is_set()
        assert not server._running


@pytest.mark.anyio
async def test_cleanup_stops_a_delivered_start_without_a_reply(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch, "start", "drop")
    monkeypatch.setattr(host, "_REPLY_TIMEOUT", 0.2)
    ctx = make_ctx(tmp_path, FakeKube())
    ctx.mock_exporter_runtime = "hosted"
    try:
        with pytest.raises(RuntimeError, match="no reply from host process"):
            await ctx.start_mock_exporter("e0", uid=await ctx.kube.create("exporters", "e0", ctx.labels))
        assert ctx._hosts.exporters == ["e0"]
        monkeypatch.setattr(host, "_REPLY_TIMEOUT", 5)
        assert await ctx.delete_owned_resources() == []
        assert ctx._hosts.exporters == []
        assert not (tmp_path / "e0.yaml").exists()
    finally:
        await ctx._hosts.close()


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "error"), FAILURES)
async def test_failed_stop_request_is_returned(tmp_path, monkeypatch, mode, error):
    use_stand_in_host(monkeypatch, "stop", mode)
    hosts = MockExporterHosts(workdir=tmp_path, ledger=Ledger(tmp_path / "owned.jsonl"), prefix="pool", per_host=2)
    try:
        await hosts.start("e0", tmp_path / "e0.yaml")
        if mode == "silent":
            monkeypatch.setattr(host, "_REPLY_TIMEOUT", 0.2)
        [failure] = await hosts.stop("e0")
        assert failure.startswith("mock exporter e0: ")
        assert error in failure
        # No confirmed stop: an explicit error reply is not a proof either, so the exporter stays
        # owned for a later attempt or for close() to end its host.
        assert hosts.exporters == ["e0"]
    finally:
        await hosts.close()


@pytest.mark.anyio
async def test_a_repeat_stop_waits_for_the_original_instead_of_reporting_not_running(monkeypatch):
    entering, stopping, serve_ended = Event(), Event(), Event()

    class SlowExporter:
        def stop(self, should_unregister=True):
            stopping.set()

        async def serve(self):
            await serve_ended.wait()

    @asynccontextmanager
    async def create_exporter():
        entering.set()
        yield SlowExporter()

    monkeypatch.setattr(ExporterConfigV1Alpha1, "load_path", lambda _: SimpleNamespace(create_exporter=create_exporter))
    server = host.ExporterHost()
    results: list[str | None] = []
    async with create_task_group() as tg:
        tg.start_soon(server._serve_exporter, "e0", Path("e0.yaml"))
        await entering.wait()

        async def stop(name):
            results.append(await server._stop(name))

        tg.start_soon(stop, "e0")
        await stopping.wait()  # the first stop signaled the exporter and is waiting for it to end
        tg.start_soon(stop, "e0")
        await sleep(0.05)  # the repeat must join the wait, not report "not running" while it serves
        assert "e0" in server._running
        serve_ended.set()
    # Both stops report the completed stop; only completion removes the entry.
    assert results == [None, None]
    assert "e0" not in server._running
    assert await server._stop("e0") == "e0 is not running"


@pytest.mark.anyio
async def test_a_stale_stop_reply_cannot_confirm_a_repeat_stop(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch, "stop", "silent")
    hosts = MockExporterHosts(workdir=tmp_path, ledger=Ledger(tmp_path / "owned.jsonl"), prefix="pool", per_host=2)
    try:
        await hosts.start("e0", tmp_path / "e0.yaml")
        # The stand-in interpreter must answer the successful start within the regular budget;
        # only the stop that must go unanswered gets the short timeout.
        monkeypatch.setattr(host, "_REPLY_TIMEOUT", 0.2)
        [failure] = await hosts.stop("e0")
        assert "no reply" in failure
        assert hosts.exporters == ["e0"]
        # A reply that belonged to the attempt that gave up, stored by a later request's read loop.
        hosts._hosts[0]._replies[("stop", "e0")] = {"op": "stop", "name": "e0", "ok": True}
        [failure] = await hosts.stop("e0")
        assert "no reply" in failure
        assert hosts.exporters == ["e0"]
    finally:
        await hosts.close()


@pytest.mark.anyio
async def test_close_still_terminates_a_host_that_never_confirms_a_stop(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch, "stop", "silent")
    hosts = MockExporterHosts(workdir=tmp_path, ledger=Ledger(tmp_path / "owned.jsonl"), prefix="pool", per_host=2)
    await hosts.start("e0", tmp_path / "e0.yaml")
    # The start answered within the regular budget; only the silent stop gets the short timeout.
    monkeypatch.setattr(host, "_REPLY_TIMEOUT", 0.2)
    [failure] = await hosts.stop("e0")
    assert "no reply" in failure
    assert hosts.exporters == ["e0"]
    process = hosts._hosts[0].process
    with fail_after(5):
        await hosts.close()
    assert process.returncode is not None


@pytest.mark.anyio
async def test_step_context_runs_exporters_in_hosts(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch)
    ctx = make_ctx(tmp_path)
    ctx.mock_exporter_runtime = "hosted"
    await ctx.start_mock_exporter("e0", uid=await ctx.kube.create("exporters", "e0", ctx.labels))
    await ctx.start_mock_exporter("e1", uid=await ctx.kube.create("exporters", "e1", ctx.labels))
    config = yaml.safe_load((tmp_path / "e0.yaml").read_text())
    assert list(config["export"]) == list(MOCK_EXPORTS)
    assert config["token"] == "t0ken"
    assert ctx._processes == {}
    [entry] = ctx.ledger.entries()
    assert entry["kind"] == "process"
    assert entry["argv"][-1].endswith("-h000.log")

    assert await ctx.stop_mock_exporter("e0") == []
    assert not (tmp_path / "e0.yaml").exists()
    assert ctx._hosts.exporters == ["e1"]

    process = ctx._hosts._hosts[0].process
    assert await ctx.delete_owned_resources() == []
    assert ctx._hosts.exporters == []
    assert process.returncode == 0
    assert list(tmp_path.glob("*.yaml")) == []


@pytest.mark.anyio
async def test_step_context_cleanup_survives_a_malformed_host_reply(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch, "stop", "not json")
    ctx = make_ctx(tmp_path, FakeKube())
    ctx.mock_exporter_runtime = "hosted"
    await ctx.start_mock_exporter("e0", uid=await ctx.kube.create("exporters", "e0", ctx.labels))
    [failure] = await ctx.delete_owned_resources()
    assert failure.startswith("mock exporter e0: malformed reply from host process")
    # The stop was never confirmed, so the exporter's config stays for another attempt.
    assert (tmp_path / "e0.yaml").exists()


@pytest.mark.anyio
async def test_cleanup_closes_hosts_even_when_a_stop_raises(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch)
    ctx = make_ctx(tmp_path, FakeKube())
    ctx.mock_exporter_runtime = "hosted"
    await ctx.start_mock_exporter("e0", uid=await ctx.kube.create("exporters", "e0", ctx.labels))
    process = ctx._hosts._hosts[0].process

    async def broken(name):
        raise OSError("ipc broken")

    monkeypatch.setattr(ctx, "stop_mock_exporter", broken)
    failures = await ctx.delete_owned_resources()
    assert failures == ["stop e0: ipc broken"]
    # The host was still closed and terminated rather than skipped after the raised stop.
    assert ctx._hosts._hosts == []
    with fail_after(5):
        await process.wait()
    assert process.returncode is not None
