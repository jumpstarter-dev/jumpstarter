import time
from contextlib import suppress
from itertools import count
from typing import Any

from anyio import CancelScope, move_on_after

from ..config import Dimension, Load
from ..context import StepContext, exporter_available, exporter_status, ms
from ..observer import ObservedEvent, condition_true
from .base import Scenario


class ExporterChurnLoad(Load):
    concurrent_exporters: Dimension


def _has_credential(event: ObservedEvent) -> bool:
    return bool(event.obj.get("status", {}).get("credential"))


def _unregistered(event: ObservedEvent) -> bool:
    # A graceful shutdown first reports Offline, then Unregister clears the devices, which drops Registered.
    return exporter_status(event) == "Offline" and not condition_true(event.obj, "Registered")


class ExporterChurn(Scenario):
    name = "exporter-churn"
    description = "Create exporters, connect mock runtimes until available, then disconnect and delete them."
    load_model = ExporterChurnLoad
    metrics = ("create_ms", "runtime_start_ms", "available_ms", "disconnect_ms", "delete_ms")
    table_metric = "available_ms"

    def objects(self, step: Load) -> dict[str, int]:
        return {"exporters": step.n("concurrent_exporters")}

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        numbers = count(1)

        async def cycle(worker: int, record: dict[str, Any]) -> None:
            await self._cycle(ctx, f"{ctx.pool}-e{next(numbers):06d}", record)

        await ctx.run_workers(step.n("concurrent_exporters"), cycle)

    async def _cycle(self, ctx: StepContext, name: str, record: dict[str, Any]) -> None:
        observer, kube = ctx.observer, ctx.kube
        timeout = ctx.step.operation_timeout
        record.update(op="exporter_cycle", exporter=name, stage="create")
        created = running = deleted = False
        try:
            start, after = time.monotonic(), observer.seq
            # Set first: a create call that fails may still have created the object.
            created = True
            await kube.create("exporters", name, ctx.labels)
            credential = await observer.wait("exporters", name, _has_credential, after=after, timeout=timeout)
            record["create_ms"] = ms(credential.monotonic - start)

            record["stage"] = "available"
            start, after = time.monotonic(), observer.seq
            running = True
            await ctx.start_mock_exporter(name)
            record["runtime_start_ms"] = ms(time.monotonic() - start)
            available = await observer.wait("exporters", name, exporter_available, after=after, timeout=timeout)
            record["available_ms"] = ms(available.monotonic - start)

            record["stage"] = "disconnect"
            start, after = time.monotonic(), observer.seq
            running = False
            # Shielded: the runtime is no longer tracked once stopping begins, so it must not be abandoned midway.
            with CancelScope(shield=True):
                failures = await ctx.stop_mock_exporter(name)
            if failures:
                raise RuntimeError("; ".join(failures))
            unregistered = await observer.wait("exporters", name, _unregistered, after=after, timeout=timeout)
            record["disconnect_ms"] = ms(unregistered.monotonic - start)

            record["stage"] = "delete"
            start, after = time.monotonic(), observer.seq
            await kube.delete("exporters", name)
            deleted = True
            gone = await observer.wait("exporters", name, lambda e: e.type == "DELETED", after=after, timeout=timeout)
            record["delete_ms"] = ms(gone.monotonic - start)
            del record["stage"]
        finally:
            # Bounded: stopping gives up after its own grace periods; the repetition's label sweep is the backstop.
            with CancelScope(shield=True):
                if running and (failures := await ctx.stop_mock_exporter(name)):
                    record["cleanup_error"] = "; ".join(failures)
                if created and not deleted:
                    with move_on_after(timeout), suppress(Exception):
                        await kube.delete("exporters", name)
            observer.forget("exporters", name)
