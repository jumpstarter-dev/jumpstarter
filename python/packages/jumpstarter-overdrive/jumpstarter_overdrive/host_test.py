import json
import sys

import pytest
import yaml
from anyio import open_process

from . import host
from .cluster import Ledger, owns_process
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
        assert [e["pid"] for e in entries] == [h.process.pid for h in hosts._hosts]
        assert all(owns_process(e["pid"], e["marker"]) for e in entries)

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
    assert not any(owns_process(e["pid"], e["marker"]) for e in entries)


# Stands in for a host process: answers every request with ok, except that for `fail_op` it does `mode`.
STAND_IN_HOST = """
import json, sys, time
fail_op, mode = sys.argv[1:]
for line in sys.stdin:
    request = json.loads(line)
    reply = {"op": request["op"], "name": request["name"]}
    if request["op"] != fail_op:
        print(json.dumps({**reply, "ok": True}), flush=True)
    elif mode == "silent":
        time.sleep(30)
    elif mode == "die":
        break
    elif mode == "error":
        print(json.dumps({**reply, "error": "boom"}), flush=True)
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
@pytest.mark.parametrize(("mode", "error"), FAILURES)
async def test_failed_start_request_raises(tmp_path, monkeypatch, mode, error):
    use_stand_in_host(monkeypatch, "start", mode)
    hosts = MockExporterHosts(workdir=tmp_path, ledger=Ledger(tmp_path / "owned.jsonl"), prefix="pool", per_host=2)
    try:
        with pytest.raises(RuntimeError, match=f"mock exporter e0: .*{error}"):
            await hosts.start("e0", tmp_path / "e0.yaml")
        assert hosts.exporters == []
        assert all(not h.exporters for h in hosts._hosts)
    finally:
        await hosts.close()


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
        assert hosts.exporters == []
    finally:
        await hosts.close()


@pytest.mark.anyio
async def test_step_context_runs_exporters_in_hosts(tmp_path, monkeypatch):
    use_stand_in_host(monkeypatch)
    ctx = make_ctx(tmp_path)
    ctx.mock_exporter_runtime = "hosted"
    await ctx.start_mock_exporter("e0")
    await ctx.start_mock_exporter("e1")
    config = yaml.safe_load((tmp_path / "e0.yaml").read_text())
    assert list(config["export"]) == list(MOCK_EXPORTS)
    assert config["token"] == "t0ken"
    assert ctx._processes == {}
    [entry] = ctx.ledger.entries()
    assert entry["kind"] == "process"
    assert entry["marker"].endswith("-h000.log")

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
    await ctx.start_mock_exporter("e0")
    [failure] = await ctx.delete_owned_resources()
    assert failure.startswith("mock exporter e0: malformed reply from host process")
    assert not (tmp_path / "e0.yaml").exists()
