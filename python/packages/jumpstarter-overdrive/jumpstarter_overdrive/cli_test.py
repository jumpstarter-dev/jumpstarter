import logging

import pytest
import yaml
from click.testing import CliRunner

from . import runner
from .cli import overdrive
from .runner import RunError

CONFIG = {"cluster": {"context": "kind", "namespace": "perf"}, "scenarios": {"lease-scheduling": {}}}


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "overdrive.yaml"
    path.write_text(yaml.safe_dump(CONFIG))
    return path


def test_list_scenarios():
    result = CliRunner().invoke(overdrive, ["list-scenarios"])
    assert result.exit_code == 0
    assert result.output.startswith("lease-scheduling: Acquire, briefly hold")


def test_malformed_yaml_is_a_path_qualified_error_for_both_commands(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text("cluster: [\n")
    for command, flags in (("run", []), ("cleanup", ["--run-id", "ovd-test"])):
        result = CliRunner().invoke(overdrive, [command, "--config", str(path), *flags])
        assert result.exit_code == 1
        assert f"invalid configuration {path}" in result.output


def test_invalid_configuration_is_reported(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump({"cluster": {"context": "kind"}, "scenarios": {}}))
    result = CliRunner().invoke(overdrive, ["run", "--config", str(path)])
    assert result.exit_code == 1
    assert f"invalid configuration {path}" in result.output
    assert "cluster.namespace" in result.output


def test_run_passes_selection_and_exit_code(config_path, monkeypatch):
    calls = []

    async def run(config, include, exclude):
        calls.append((config.cluster.namespace, include, exclude))
        return 130

    monkeypatch.setattr(runner, "run", run)
    result = CliRunner().invoke(
        overdrive, ["-v", "run", "--config", str(config_path), "--include", "a", "--include", "b", "--exclude", "c"]
    )
    assert result.exit_code == 130
    assert calls == [("perf", ("a", "b"), ("c",))]


def test_cleanup_passes_run_id(config_path, monkeypatch):
    async def cleanup(config, run_id):
        assert run_id == "ovd-1"
        return 1

    monkeypatch.setattr(runner, "cleanup", cleanup)
    assert CliRunner().invoke(overdrive, ["cleanup", "--config", str(config_path), "--run-id", "ovd-1"]).exit_code == 1


def test_task_group_errors_are_unwrapped(config_path, monkeypatch, caplog):
    async def run(config, include, exclude):
        raise ExceptionGroup("tg", [RunError("cleanup failed"), ExceptionGroup("inner", [ValueError("boom")])])

    monkeypatch.setattr(runner, "run", run)
    # CI runs pytest with --log-level=CRITICAL, which would hide the ERROR record this test checks.
    caplog.set_level(logging.ERROR)
    result = CliRunner().invoke(overdrive, ["run", "--config", str(config_path)])
    assert result.exit_code == 1
    assert result.output == "Error: cleanup failed; boom\n"
    # Unexpected errors keep their traceback in the log; expected ones are just the message.
    assert [repr(r.exc_info[1]) for r in caplog.records if r.exc_info] == ["ValueError('boom')"]
