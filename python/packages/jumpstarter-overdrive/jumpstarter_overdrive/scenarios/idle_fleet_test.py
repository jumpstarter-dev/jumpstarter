import pytest
from anyio import create_task_group, sleep
from pydantic import ValidationError

from ..context_test import make_ctx
from .idle_fleet import IdleFleet, IdleFleetLoad


def _load(**overrides) -> IdleFleetLoad:
    return IdleFleetLoad(**({"exporters": 2, "warmup": 0, "duration": 0.05, "operation_timeout": 0.05} | overrides))


@pytest.mark.anyio
async def test_idle_fleet_measures_an_idle_window_without_clients_or_leases(tmp_path, monkeypatch):
    step = _load()
    ctx = make_ctx(tmp_path, step=step)
    calls = []

    async def create(*, clients, exporters):
        calls.append((clients, exporters))
        ctx.exporters = [f"e{i}" for i in range(exporters)]

    async def ready():
        calls.append("ready")

    monkeypatch.setattr(ctx, "create_clients_and_mock_exporters", create)
    monkeypatch.setattr(ctx, "wait_for_available_exporters", ready)

    scenario = IdleFleet()
    await scenario.setup(ctx, step)
    assert calls == [(0, 2), "ready"]
    assert scenario.objects(step) == {"exporters": 2}
    assert ctx.recorder.records[-1]["setup"] is True
    assert ctx.recorder.records[-1]["startup_ms"] >= 0

    await scenario.run_step(ctx, step)
    assert ctx.window is not None
    begin, end = ctx.window
    assert end - begin == pytest.approx(0.05, abs=0.02)
    assert ctx.lost_exporters == []


@pytest.mark.anyio
async def test_idle_fleet_reports_exporters_lost_during_the_window(tmp_path, monkeypatch):
    step = _load(exporters=1)
    ctx = make_ctx(tmp_path, step=step)

    async def create(*, clients, exporters):
        ctx.exporters = ["e0"]

    async def ready():
        pass

    monkeypatch.setattr(ctx, "create_clients_and_mock_exporters", create)
    monkeypatch.setattr(ctx, "wait_for_available_exporters", ready)
    scenario = IdleFleet()
    await scenario.setup(ctx, step)

    async def lose_exporter():
        await sleep(0.01)
        offline = {"exporterStatus": "Offline", "conditions": [{"type": "Online", "status": "False"}]}
        ctx.observer.record("exporters", "MODIFIED", {"metadata": {"name": "e0"}, "status": offline})

    async with create_task_group() as tg:
        tg.start_soon(lose_exporter)
        await scenario.run_step(ctx, step)
    assert ctx.lost_exporters == ["e0"]


@pytest.mark.anyio
async def test_idle_fleet_zero_exporter_baseline_sets_up_and_measures_an_empty_window(tmp_path, monkeypatch):
    step = _load(exporters=0)
    ctx = make_ctx(tmp_path, step=step)
    calls = []

    async def create(*, clients, exporters):
        calls.append((clients, exporters))
        ctx.exporters = []

    async def ready():
        calls.append("ready")

    monkeypatch.setattr(ctx, "create_clients_and_mock_exporters", create)
    monkeypatch.setattr(ctx, "wait_for_available_exporters", ready)

    scenario = IdleFleet()
    await scenario.setup(ctx, step)
    assert calls == [(0, 0), "ready"]
    assert scenario.objects(step) == {"exporters": 0}

    await scenario.run_step(ctx, step)
    assert ctx.window is not None
    assert ctx.lost_exporters == []


def test_idle_fleet_allows_a_zero_baseline_and_positive_ranges():
    assert IdleFleet().objects(IdleFleetLoad(exporters=0)) == {"exporters": 0}
    load = IdleFleetLoad.model_validate({"exporters": {"min": 100, "max": 300, "step": 100}})
    assert [step.n("exporters") for step in load.steps()] == [100, 200, 300]


@pytest.mark.parametrize("load", [{}, {"exporters": -1}, {"exporters": {"min": 0, "max": 100, "step": 100}}])
def test_invalid_idle_fleet_load(load):
    with pytest.raises(ValidationError):
        IdleFleetLoad.model_validate(load)
