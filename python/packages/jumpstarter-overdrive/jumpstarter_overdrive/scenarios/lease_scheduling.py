import time
from contextlib import suppress
from datetime import timedelta
from typing import Any, Self

from anyio import CancelScope, move_on_after, sleep
from pydantic import model_validator

from ..config import Dimension, Duration, Load
from ..context import StepContext, exporter_status, ms
from ..observer import ObservedEvent, condition_true
from .base import Scenario
from jumpstarter.client.grpc import ClientService


class LeaseSchedulingLoad(Load):
    exporters: Dimension
    clients: Dimension
    concurrent_leases: Dimension
    hold: Duration = 1.0

    @model_validator(mode="after")
    def _check_capacity(self) -> Self:
        for step in self.steps():
            leases = step.n("concurrent_leases")
            if step.n("exporters") < leases or step.n("clients") < leases:
                raise ValueError(
                    f"every step needs at least as many exporters and clients as concurrent leases, got "
                    f"exporters={step.n('exporters')} clients={step.n('clients')} concurrent_leases={leases}"
                )
        return self


def _lease_status(event: ObservedEvent) -> dict[str, Any]:
    return event.obj.get("status", {})


def _assigned(event: ObservedEvent) -> bool:
    return bool(_lease_status(event).get("exporterRef"))


def _ready(event: ObservedEvent) -> bool:
    return condition_true(event.obj, "Ready")


def _ended(event: ObservedEvent) -> bool:
    return bool(_lease_status(event).get("ended"))


def _failed(event: ObservedEvent) -> bool:
    return _ended(event) or condition_true(event.obj, "Unsatisfiable") or condition_true(event.obj, "Invalid")


class LeaseScheduling(Scenario):
    name = "lease-scheduling"
    description = "Acquire, briefly hold, release and delete leases against a ready mock-exporter pool."
    load_model = LeaseSchedulingLoad
    metrics = (
        "assignment_ms",
        "lease_ready_ms",
        "exporter_lease_ready_ms",
        "release_lease_ended_ms",
        "release_exporter_available_ms",
        "delete_ms",
    )
    table_metric = "lease_ready_ms"

    def objects(self, step: Load) -> dict[str, int]:
        return {"clients": step.n("clients"), "exporters": step.n("exporters"), "leases": step.n("concurrent_leases")}

    async def setup(self, ctx: StepContext, step: Load) -> None:
        await ctx.create_clients_and_mock_exporters(clients=step.n("clients"), exporters=step.n("exporters"))
        await ctx.wait_for_available_exporters()

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        assert isinstance(step, LeaseSchedulingLoad)
        clients = sorted(ctx.clients.items())

        async def cycle(worker: int, record: dict[str, Any]) -> None:
            client_name, service = clients[worker]
            record["client"] = client_name
            await self._cycle(ctx, step, service, client_name, record)

        await ctx.run_workers(step.n("concurrent_leases"), cycle)

    async def _cycle(  # noqa: C901 - a linear cycle with a shielded teardown
        self,
        ctx: StepContext,
        step: LeaseSchedulingLoad,
        service: ClientService,
        client_name: str,
        record: dict[str, Any],
        *,
        retain: bool = False,
    ) -> None:
        observer = ctx.observer
        timeout = step.operation_timeout
        hold = step.hold
        name = ctx.next_lease_name()
        record.update(op="lease_cycle", lease=name, stage="create")
        released = False
        created = deleted = retained = False
        created_uid: str | None = None
        start, after_start = time.monotonic(), observer.seq
        try:
            await service.CreateLease(
                selector=ctx.selector,
                # Create, four serial watch waits, hold, and the release RPC. The persisted
                # BeginTime loses up to one second of precision.
                duration=timedelta(seconds=hold + 6 * timeout + 1),
                lease_id=name,
                timeout=timeout,
            )
            created = True
            if retain:
                # The gRPC response has no UID. Read the exact object back under this worker's
                # client binding so a retained lease can be verified and later deleted by UID.
                # Bounded by the operation budget: an unbounded read here would also leave the
                # retain path without a safe identity for cleanup.
                with move_on_after(timeout) as ownership:
                    created_uid = await ctx.kube.owned_uid("leases", name, ctx.labels, client=client_name)
                if ownership.cancelled_caught:
                    raise TimeoutError(
                        f"ownership read for {name} did not finish within the {timeout:.0f}s operation timeout"
                    )
                if created_uid is None:
                    raise RuntimeError(f"lease {name} disappeared after its create returned")
                record["retained_uid"] = created_uid

            record["stage"] = "assignment"
            assigned = await observer.wait("leases", name, _assigned, after=after_start, timeout=timeout, fail=_failed)
            exporter = _lease_status(assigned)["exporterRef"]["name"]
            record["exporter"] = exporter
            record["assignment_ms"] = ms(assigned.monotonic - start)

            record["stage"] = "lease_ready"
            ready = await observer.wait("leases", name, _ready, after=after_start, timeout=timeout, fail=_failed)
            record["lease_ready_ms"] = ms(ready.monotonic - start)

            # The exporter learns about a lease only once its own status.leaseRef names it, so the first
            # LeaseReady after that event is ours. Both arrive on the exporter watch stream, which is
            # ordered; the lease stream is not ordered relative to it.
            record["stage"] = "exporter_lease_ready"
            lease_ref = await observer.wait(
                "exporters",
                exporter,
                lambda e: e.obj.get("status", {}).get("leaseRef", {}).get("name") == name,
                after=after_start,
                timeout=timeout,
            )
            exporter_ready = await observer.wait(
                "exporters",
                exporter,
                lambda e: exporter_status(e) == "LeaseReady",
                after=lease_ref.seq,
                timeout=timeout,
            )
            record["exporter_lease_ready_ms"] = ms(exporter_ready.monotonic - start)

            record["stage"] = "hold"
            await sleep(hold)

            # The controller assigns only exporters whose saved status is Available, so the exporter must
            # write Available before anyone can lease it again, and the watch delivers that write.
            record["stage"] = "release"
            release_start, after_release = time.monotonic(), observer.seq
            await service.DeleteLease(name=name, timeout=timeout)
            released = True
            ended = await observer.wait("leases", name, _ended, after=after_release, timeout=timeout)
            record["release_lease_ended_ms"] = ms(ended.monotonic - release_start)
            available = await observer.wait(
                "exporters", exporter, lambda e: exporter_status(e) == "Available", after=after_release, timeout=timeout
            )
            record["release_exporter_available_ms"] = ms(available.monotonic - release_start)

            record["stage"] = "delete"
            if retain:
                # Keep the confirmed ended lease as fixed background load. Only this successful
                # path skips the delete; every failure below falls through to normal UID cleanup.
                retained = True
                record["retained"] = True
            else:
                delete_start = time.monotonic()
                await ctx.kube.delete("leases", name)
                deleted = True
                record["delete_ms"] = ms(time.monotonic() - delete_start)
            del record["stage"]
        finally:
            if not deleted and not retained:
                # A timed-out create may have landed. The release RPC itself verifies client
                # ownership, and the fallback read demands this pool's labels and this worker's
                # client on the same snapshot: the controller binds a lease to the requesting
                # client, so a foreign lease that merely carries the selector labels is never
                # ours to delete.
                with CancelScope(shield=True):
                    if not released:
                        with move_on_after(timeout), suppress(Exception):
                            await service.DeleteLease(name=name, timeout=timeout)
                    with move_on_after(timeout) as drain:
                        try:
                            if retain:
                                # Prefill never deletes by name alone: a successful ownership
                                # read under this pool's labels and client is required. If the
                                # create-time read failed, retry it once within this same budget.
                                uid = created_uid
                                if uid is None:
                                    uid = await ctx.kube.owned_uid("leases", name, ctx.labels, client=client_name)
                                if uid is not None:
                                    await ctx.kube.delete("leases", name, uid=uid)
                            elif created:
                                # Pre-existing normal lease-scheduling semantics: the create
                                # returned, so the name is ours to delete.
                                await ctx.kube.delete("leases", name)
                            elif uid := await ctx.kube.owned_uid("leases", name, ctx.labels, client=client_name):
                                await ctx.kube.delete("leases", name, uid=uid)
                        except Exception as e:  # noqa: BLE001 - preserve the measured error
                            record["cleanup_error"] = f"delete {name}: {e}"
                    if drain.cancelled_caught:
                        record["cleanup_error"] = f"delete {name}: timed out"
            observer.forget("leases", name)
