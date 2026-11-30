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

        try:
            await ctx.run_workers(step.n("concurrent_clients"), cycle)
        finally:
            ctx.observer.retire_pool(ctx.pool)

    async def _cycle(self, ctx: StepContext, step: Load, name: str, record: dict[str, Any]) -> None:
        observer = ctx.observer
        timeout = step.operation_timeout
        record.update(op="client_cycle", client=name, stage="create")
        created_uid: str | None = None
        delete_requested = deletion_seen = False
        after_delete = None
        try:
            # The controller writes status.credential only after the credential Secret exists, so this is
            # also the point from which a client config can be built.
            start, after_start = time.monotonic(), observer.seq
            with fail_after(timeout):
                # Only a create that returned success proves the name is ours; its UID preconditions
                # every delete, so a replacement at the name can never be removed by accident.
                created_uid = await ctx.kube.create("clients", name, ctx.labels)
                issued = await observer.wait("clients", name, _credential_issued, after=after_start, timeout=timeout)
            record["create_ms"] = ms(issued.monotonic - start)

            record["stage"] = "delete"
            delete_start, after_delete = time.monotonic(), observer.seq
            with fail_after(timeout):
                await ctx.kube.delete("clients", name, uid=created_uid)
                delete_requested = True
                gone = await observer.wait("clients", name, _deleted, after=after_delete, timeout=timeout)
            deletion_seen = True
            record["delete_ms"] = ms(gone.monotonic - delete_start)
            del record["stage"]
        finally:
            # Also after a failed create: a call that timed out may still have created the client,
            # but only an object carrying this pool's labels is ours to delete; an ownership check
            # that fails leaves it to the repetition cleanup's label sweep as the backstop.
            if not deletion_seen:
                with CancelScope(shield=True), move_on_after(timeout), suppress(Exception):
                    owned = created_uid or await ctx.kube.owned_uid("clients", name, ctx.labels)
                    if owned:
                        if after_delete is None:
                            after_delete = observer.seq
                        if not delete_requested:
                            await ctx.kube.delete("clients", name, uid=owned)
                        await observer.wait("clients", name, _deleted, after=after_delete, timeout=timeout, timed=False)
            observer.forget("clients", name)
