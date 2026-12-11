import pytest
from anyio import create_task_group
from pydantic import ValidationError

from .. import context
from ..cluster import Ledger
from ..context import StepContext
from ..observer import Observer
from ..recorder import Recorder
from .client_churn import ClientChurn, ClientChurnLoad
from .lease_scheduling_test import DelayedObserver


@pytest.fixture(autouse=True)
def _no_failure_pause(monkeypatch):
    monkeypatch.setattr(context, "_FAILED_CYCLE_PAUSE", 0)


class FakeKube:
    """Creates and deletes clients by recording the watch events the API server and controller would send."""

    def __init__(self, observer: Observer, issue_credentials: bool = True):
        self.observer = observer
        self.issue_credentials = issue_credentials
        self.created: list[str] = []
        self.deleted: list[str] = []

    async def create(self, plural, name, labels):
        self.created.append(name)
        self.observer.record(plural, "ADDED", {"metadata": {"name": name, "labels": labels}})
        if self.issue_credentials:
            self.observer.record(
                plural, "MODIFIED", {"metadata": {"name": name}, "status": {"credential": {"name": f"{name}-client"}}}
            )

    async def delete(self, plural, name):
        self.deleted.append(name)
        self.observer.record(plural, "DELETED", {"metadata": {"name": name}})


def _ctx(tmp_path, **kube) -> StepContext:
    observer = Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]
    return StepContext(
        run_id="ovd-test",
        pool="ovd-20261130-120000-abcd-s001-r001",
        kube=FakeKube(observer, **kube),  # ty: ignore[invalid-argument-type]
        observer=observer,
        ledger=Ledger(tmp_path / "owned.jsonl"),
        workdir=tmp_path,
        step=ClientChurnLoad(concurrent_clients=2, warmup=0, duration=0.05, operation_timeout=0.05),
        recorder=Recorder(tmp_path / "operations.jsonl"),
    )


@pytest.mark.anyio
async def test_cycles_create_and_delete_unique_clients(tmp_path):
    ctx = _ctx(tmp_path)
    await ClientChurn().run_step(ctx, ctx.step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "ok" for r in records)
    assert all(r["create_ms"] >= 0 and r["delete_ms"] >= 0 and "stage" not in r for r in records)
    names = [r["client"] for r in records]
    assert len(set(names)) == len(names) and all(len(n) <= 63 for n in names)
    assert sorted(ctx.kube.created) == sorted(ctx.kube.deleted) == sorted(names)  # ty: ignore[missing-attribute]
    assert not any(ctx.observer.history("clients", n) for n in names)


@pytest.mark.anyio
async def test_client_without_credential_times_out_and_is_deleted(tmp_path):
    ctx = _ctx(tmp_path, issue_credentials=False)
    await ClientChurn().run_step(ctx, ctx.step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "timeout" and r["stage"] == "create" for r in records)
    assert sorted(ctx.kube.created) == sorted(ctx.kube.deleted)  # ty: ignore[missing-attribute]
    assert not any(ctx.observer.history("clients", r["client"]) for r in records)


@pytest.mark.anyio
async def test_latencies_match_the_controllers_delays(tmp_path):
    ctx = _ctx(tmp_path)
    step = ctx.step.model_copy(update={"operation_timeout": 5})
    record = {}
    async with create_task_group() as tg:
        # In the order FakeKube sends them: client added, credential issued; then on delete: DELETED.
        ctx.kube.observer = DelayedObserver(ctx.observer, tg, [0, 0.1, 0.2])  # ty: ignore[missing-attribute]
        await ClientChurn()._cycle(ctx, step, "c0", record)
    for metric, expected in {"create_ms": 100, "delete_ms": 200}.items():
        # Waits start before the delays do, so they can only add scheduling overhead.
        assert expected - 5 <= record[metric] < expected + 500, (metric, record[metric])


def test_concurrent_clients_range_expands_into_steps():
    load = ClientChurnLoad.model_validate({"concurrent_clients": {"min": 10, "max": 30, "step": 10}, "duration": "30s"})
    assert [(s.n("concurrent_clients"), s.duration) for s in load.steps()] == [(10, 30), (20, 30), (30, 30)]
    assert ClientChurn().objects(load.steps()[1]) == {"clients": 20}


@pytest.mark.parametrize("load", [{}, {"concurrent_clients": 0}, {"concurrent_clients": 1, "exporters": 1}])
def test_invalid_load(load):
    with pytest.raises(ValidationError):
        ClientChurnLoad.model_validate(load)
