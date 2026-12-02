import json

import pytest

from .cluster import Ledger, owns_process
from .context import MOCK_EXPORTS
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
