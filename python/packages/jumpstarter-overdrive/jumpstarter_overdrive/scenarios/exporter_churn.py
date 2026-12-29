import time
from contextlib import suppress
from itertools import count
from typing import Any

from anyio import CancelScope, move_on_after

from ..cluster import NotOwnedError
from ..config import Dimension, Load
from ..context import StepContext, exporter_available, exporter_status, ms
from ..observer import ObservedEvent, for_uid
from .base import Scenario


class ExporterChurnLoad(Load):
    concurrent_exporters: Dimension


def _has_credential(event: ObservedEvent) -> bool:
    return bool(event.obj.get("status", {}).get("credential"))


def _unregistered(event: ObservedEvent) -> bool:
    # Offline alone is an earlier write. Unregister clears the mock exporter's nonempty device list.
    return exporter_status(event) == "Offline" and not event.obj.get("status", {}).get("devices")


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

        try:
            await ctx.run_workers(step.n("concurrent_exporters"), cycle)
        finally:
            ctx.observer.retire_pool(ctx.pool)

    async def _cycle(self, ctx: StepContext, name: str, record: dict[str, Any]) -> None:  # noqa: C901 - a linear cycle with a shielded teardown
        observer, kube = ctx.observer, ctx.kube
        timeout = ctx.step.operation_timeout
        record.update(op="exporter_cycle", exporter=name, stage="create")
        created_uid: str | None = None
        running = delete_requested = deletion_seen = False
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
            start, after = time.monotonic(), observer.seq
            # Before create, so events of a create that returns late are accepted; forget ends the
            # name's active membership, which drops late events without a tombstone per object.
            observer.track_exporter(name, ctx.pool)
            # Only a create that returned success proves the name is ours; its UID preconditions every
            # delete and authorizes reading the exporter's credential. A failed or timed-out create is
            # checked against the pool labels before any failure-path delete.
            created_uid = await kube.create("exporters", name, ctx.labels)
            credential = await observer.wait(
                "exporters", name, for_uid(created_uid, _has_credential), after=after, timeout=timeout
            )
            record["create_ms"] = ms(credential.monotonic - start)

            record["stage"] = "available"
            start, after = time.monotonic(), observer.seq
            running = True
            await ctx.start_mock_exporter(name, uid=created_uid)
            record["runtime_start_ms"] = ms(time.monotonic() - start)
            available = await observer.wait("exporters", name, exporter_available, after=after, timeout=timeout)
            record["available_ms"] = ms(available.monotonic - start)

            record["stage"] = "disconnect"
            start, after = time.monotonic(), observer.seq
            running = False
            # Shielded: the stop's bounded attempt must not be abandoned midway; an unconfirmed stop
            # leaves the runtime tracked for the repetition's teardown to retry.
            with CancelScope(shield=True):
                try:
                    failures = await ctx.stop_mock_exporter(name)
                except Exception as e:  # noqa: BLE001 - a stop that cannot confirm ends the repetition
                    failures = [f"stop {name}: {e}"]
            if failures:
                # An unconfirmed stop must end the repetition; a later cycle would measure its leftover load.
                ctx.halt("; ".join(failures))
            unregistered = await observer.wait("exporters", name, _unregistered, after=after, timeout=timeout)
            record["disconnect_ms"] = ms(unregistered.monotonic - start)

            record["stage"] = "delete"
            start, after_delete = time.monotonic(), observer.seq
            await kube.delete("exporters", name, uid=created_uid)
            delete_requested = True
            gone = await observer.wait(
                "exporters",
                name,
                for_uid(created_uid, lambda e: e.type == "DELETED"),
                after=after_delete,
                timeout=timeout,
            )
            record["delete_ms"] = ms(gone.monotonic - start)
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
                    remaining = await kube.uid_of("exporters", name)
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
                cause = f"exporters/{name} remained after the deletion event (uid {created_uid})"
                note(cause)
                ctx.halt(cause)
            deletion_seen = True
        finally:
            # Bounded: stopping gives up after its own grace periods; the repetition's label sweep is the backstop.
            with CancelScope(shield=True):
                if running:
                    try:
                        if failures := await ctx.stop_mock_exporter(name):
                            note("; ".join(failures))
                    except Exception as e:  # noqa: BLE001 - keep the original stage and attempt object cleanup
                        note(f"stop {name}: {e}")
                if not deletion_seen:
                    owned: str | None = None
                    # The reads are bounded by the operation timeout like the delete below, not
                    # by the API client's request timeout alone: a read that outruns the budget
                    # leaves unknown state, which the scope notes below instead of reading as
                    # absence.
                    with move_on_after(timeout) as ownership:
                        try:
                            if created_uid:
                                owned = created_uid
                            else:
                                # A create that failed or never returned may still have landed: only an
                                # object carrying this pool's labels is ours to delete.
                                owned = await kube.owned_uid("exporters", name, ctx.labels)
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
                                await kube.delete("exporters", name, uid=owned)
                            await observer.wait(
                                "exporters",
                                name,
                                for_uid(owned, lambda e: e.type == "DELETED"),
                                after=after_delete,
                                timeout=timeout,
                                timed=False,
                            )
                        # Absence is verified by a fresh read of the owned UID, never by the wait
                        # alone: a namespace writer can flip the labels of an object that still
                        # exists, and a synthetic DELETED from a re-list gap can name an object a
                        # finalizer still holds. A genuinely deleted object reads as None and
                        # notes nothing, so the check runs whether or not the wait drained.
                        remaining: str | None = None
                        with move_on_after(timeout) as absence:
                            try:
                                remaining = await kube.uid_of("exporters", name)
                            except Exception as e:  # noqa: BLE001 - cannot confirm absence
                                note(f"delete {name}: {e}")
                        if absence.cancelled_caught:
                            note(f"absence read for {name} did not finish within the {timeout:.0f}s operation timeout")
                        elif remaining == owned:
                            note(f"exporters/{name} not deleted after {timeout:.0f}s (uid {owned})")
                observer.forget("exporters", name)
            if unconfirmed:
                ctx.halt(f"mock exporter {name}: {record['cleanup_error']}")
