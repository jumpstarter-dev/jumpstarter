import time
from contextlib import suppress
from typing import Any

from anyio import CancelScope, fail_after, move_on_after

from ..cluster import NotOwnedError
from ..config import Dimension, Load
from ..context import StepContext, ms
from ..observer import ObservedEvent, for_uid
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

    async def _cycle(self, ctx: StepContext, step: Load, name: str, record: dict[str, Any]) -> None:  # noqa: C901 - a linear cycle with a shielded teardown
        observer = ctx.observer
        timeout = step.operation_timeout
        record.update(op="client_cycle", client=name, stage="create")
        created_uid: str | None = None
        delete_requested = deletion_seen = False
        after_delete = None
        # The ledger of unconfirmed cleanup: every problem appends here, first cause first, and
        # the halt after the shielded cleanup raises it once that cleanup has finished.
        unconfirmed = False

        def note(error: str) -> None:
            # A later cleanup problem must not overwrite an earlier one.
            record["cleanup_error"] = f"{record['cleanup_error']}; {error}" if record.get("cleanup_error") else error
            nonlocal unconfirmed
            unconfirmed = True
            # A halt is now required: stop sibling admission at once, before the cleanup
            # below awaits more deletion work. The repetition still ends via ctx.halt
            # after the protected cleanup finishes.
            ctx.begin_halt()

        try:
            # The controller writes status.credential only after the credential Secret exists, so this is
            # also the point from which a client config can be built.
            start, after_start = time.monotonic(), observer.seq
            with fail_after(timeout):
                # Only a create that returned success proves the name is ours; its UID preconditions
                # every delete, so a replacement at the name can never be removed by accident.
                created_uid = await ctx.kube.create("clients", name, ctx.labels)
                issued = await observer.wait(
                    "clients", name, for_uid(created_uid, _credential_issued), after=after_start, timeout=timeout
                )
            record["create_ms"] = ms(issued.monotonic - start)

            record["stage"] = "delete"
            delete_start, after_delete = time.monotonic(), observer.seq
            with fail_after(timeout):
                await ctx.kube.delete("clients", name, uid=created_uid)
                delete_requested = True
                gone = await observer.wait(
                    "clients", name, for_uid(created_uid, _deleted), after=after_delete, timeout=timeout
                )
            record["delete_ms"] = ms(gone.monotonic - delete_start)
            del record["stage"]
            # A label-selector-filtered watch emits a genuine DELETED when a label flip drops a
            # live object from the selector, so the event alone is not deletion proof. Confirm
            # against the created UID after the measured stage: a genuinely deleted object
            # reads as None, and a same-name replacement carries a different UID. The read is
            # bounded by the operation timeout like every other cleanup read. The flag lands
            # only once the confirmation completes: a read interrupted by cancellation must
            # fall back to the shielded cleanup below instead of forgetting the name.
            remaining = None
            with move_on_after(timeout) as confirmation:
                try:
                    remaining = await ctx.kube.uid_of("clients", name)
                except Exception as e:  # noqa: BLE001 - an unreadable absence check is unconfirmed, not absence
                    cause = f"could not confirm deletion of {name}: {e}"
                    # Recorded before the halt: the fallback below may add its own verdict, but
                    # this first cause must lead the final message.
                    note(cause)
                    ctx.halt(cause)
            if confirmation.cancelled_caught:
                cause = f"could not confirm deletion of {name} within the {timeout:.0f}s operation timeout"
                note(cause)
                ctx.halt(cause)
            if remaining == created_uid:
                cause = f"clients/{name} remained after the deletion event (uid {created_uid})"
                note(cause)
                ctx.halt(cause)
            deletion_seen = True
        finally:
            # Also after a failed create: a call that timed out may still have created the client,
            # but only an object carrying this pool's labels is ours to delete; an ownership read
            # that cannot check that fails closed and ends the repetition, leaving the object to
            # the cleanup sweep's label selection as the backstop.
            with CancelScope(shield=True):
                if not deletion_seen:
                    owned: str | None = None
                    # The reads are bounded by the operation timeout like the delete below, not
                    # by the API client's request timeout alone: a read that outruns the budget
                    # leaves unknown state, which the scope notes below instead of reading as
                    # absence.
                    with move_on_after(timeout) as ownership:
                        try:
                            owned = created_uid or await ctx.kube.owned_uid("clients", name, ctx.labels)
                        except NotOwnedError:
                            # Someone else's object holds the generated name: not ours to delete, and
                            # nothing of ours is left at it. Only this documented error is a definitive
                            # foreign object; a malformed read is unknown ownership and fails closed below.
                            owned = None
                        except Exception as e:  # noqa: BLE001 - ownership that cannot be checked fails closed
                            note(f"delete {name}: {e}")
                    if ownership.cancelled_caught:
                        note(f"ownership read for {name} did not finish within the {timeout:.0f}s operation timeout")
                    if owned:
                        with move_on_after(timeout), suppress(Exception):
                            if after_delete is None:
                                after_delete = observer.seq
                            if not delete_requested:
                                await ctx.kube.delete("clients", name, uid=owned)
                            await observer.wait(
                                "clients",
                                name,
                                for_uid(owned, _deleted),
                                after=after_delete,
                                timeout=timeout,
                                timed=False,
                            )
                        # Absence is verified by a fresh read of the owned UID, never by the wait
                        # alone: a namespace writer can flip the labels of an object that still
                        # exists, and a synthetic DELETED from a re-list gap can name an object a
                        # finalizer still holds. A genuinely deleted object reads as None and notes
                        # nothing, so the check runs whether or not the wait drained.
                        remaining: str | None = None
                        with move_on_after(timeout) as absence:
                            try:
                                remaining = await ctx.kube.uid_of("clients", name)
                            except Exception as e:  # noqa: BLE001 - cannot confirm absence
                                note(f"delete {name}: {e}")
                        if absence.cancelled_caught:
                            note(f"absence read for {name} did not finish within the {timeout:.0f}s operation timeout")
                        elif remaining == owned:
                            note(f"clients/{name} not deleted after {timeout:.0f}s (uid {owned})")
                observer.forget("clients", name)
            if unconfirmed:
                # The worker must not start another cycle against leftover quota.
                ctx.halt(f"client {name}: {record['cleanup_error']}")
