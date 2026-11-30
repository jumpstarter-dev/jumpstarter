import time
from contextlib import suppress
from typing import Any

from anyio import CancelScope, fail_after, move_on_after

from ..config import Dimension, Load
from ..context import StepContext, ms
from ..observer import ObservedEvent
from .base import Scenario


class ClientChurnLoad(Load):
    concurrent_clients: Dimension


def _credential_issued(event: ObservedEvent) -> bool:
    return bool(event.obj.get("status", {}).get("credential"))


def _deleted(event: ObservedEvent) -> bool:
    return event.type == "DELETED"


class ClientChurn(Scenario):
    name = "client-churn"
    description = "Create clients, wait for their credentials, and delete them again; no exporters or leases."
    load_model = ClientChurnLoad
    metrics = ("create_ms", "delete_ms")
    table_metric = "create_ms"

    def objects(self, step: Load) -> dict[str, int]:
        return {"clients": step.n("concurrent_clients")}

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        counts: dict[int, int] = {}

        async def cycle(worker: int, record: dict[str, Any]) -> None:
            counts[worker] = counts.get(worker, 0) + 1
            await self._cycle(ctx, step, f"{ctx.pool}-w{worker:04d}-{counts[worker]:06d}", record)

        await ctx.run_workers(step.n("concurrent_clients"), cycle)

    async def _cycle(self, ctx: StepContext, step: Load, name: str, record: dict[str, Any]) -> None:
        observer = ctx.observer
        timeout = step.operation_timeout
        record.update(op="client_cycle", client=name, stage="create")
        deleted = False
        try:
            # The controller writes status.credential only after the credential Secret exists, so this is
            # also the point from which a client config can be built.
            start, after_start = time.monotonic(), observer.seq
            with fail_after(timeout):
                await ctx.kube.create("clients", name, ctx.labels)
                issued = await observer.wait("clients", name, _credential_issued, after=after_start, timeout=timeout)
            record["create_ms"] = ms(issued.monotonic - start)

            record["stage"] = "delete"
            delete_start, after_delete = time.monotonic(), observer.seq
            with fail_after(timeout):
                await ctx.kube.delete("clients", name)
                deleted = True
                gone = await observer.wait("clients", name, _deleted, after=after_delete, timeout=timeout)
            record["delete_ms"] = ms(gone.monotonic - delete_start)
            del record["stage"]
        finally:
            # Also after a failed create: a call that timed out may still have created the client.
            # The repetition cleanup's label sweep is the backstop if this attempt fails too.
            if not deleted:
                with CancelScope(shield=True), move_on_after(timeout), suppress(Exception):
                    after_cleanup = observer.seq
                    await ctx.kube.delete("clients", name)
                    # Wait out the DELETED event so it does not re-add history after the forget below.
                    if observer.latest("clients", name) is not None:
                        await observer.wait(
                            "clients", name, _deleted, after=after_cleanup, timeout=timeout, timed=False
                        )
            observer.forget("clients", name)
