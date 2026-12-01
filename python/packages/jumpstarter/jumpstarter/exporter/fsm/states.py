"""Production exporter lifecycle states for controller and standalone modes.

Each state class docstring is the canonical description of that phase. Keep those
docstrings aligned with JEP-0016 and any exported lifecycle diagrams when
transitions or policies change (see the exporter-fsm-docs-sync Cursor rule).
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from anyio import CancelScope, sleep

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase
from jumpstarter.exporter.fsm.input import Inputs, LeaseKey, ShutdownMode, Takeover
from jumpstarter.exporter.fsm.lease_context import LeaseContext
from jumpstarter.exporter.hooks import HookExecutionError
from jumpstarter.exporter.lease_hooks import (
    FINISHED_HOOK_PHASES,
    HookPlan,
    Restart,
    hook_failure_ended_lease,
    resumed_ready_message,
)
from jumpstarter.fsm import ExitFSM
from jumpstarter.logging import clear_log_context, set_log_context

if TYPE_CHECKING:
    from jumpstarter.exporter.exporter import Exporter
    from jumpstarter.exporter.session import Session

logger = logging.getLogger("jumpstarter.exporter.fsm")


@dataclass
class Starting:
    """Registered; wait for the first status before admitting or taking over a lease.

    Waiting state: honor shutdown, then return ``None`` until the Status stream
    has delivered its first observation. That observation carries the
    controller's hook record, so the exporter knows whether a previous process
    left hook work owed: go to ``RecoveringLease`` if it did and this exporter
    records its hooks, otherwise to ``Available``.
    """

    exporter: Exporter

    async def run(self, inputs: Inputs) -> Available | RecoveringLease | Stopping | None:
        if inputs.shutdown is not None:
            return Stopping(self.exporter)
        if not inputs.status_seen:
            # AVAILABLE is reported only once the exporter knows it owes no hook
            # work from a previous process: the record arrives with the first status.
            return None
        if inputs.takeover is not None and self.exporter.records_lease_hooks:
            return RecoveringLease(self.exporter, inputs.takeover)
        return Available(self.exporter)


@dataclass
class RecoveringLease:
    """Take over the lease a previous exporter process left, per the controller's hook record.

    Activity state: pass the recorded facts to ``Leased``, whose phases always
    start at ``BeforeLeaseHook`` and each skip work already completed. A record
    with nothing owed, or one belonging to a different assigned lease, goes to
    ``Available``. Recovery does not execute hooks or choose an inner entry state.
    Its context keeps the recorded lease's identity; only a matching current
    assignment can supply its key, never a replacement lease.
    """

    exporter: Exporter
    takeover: Takeover

    async def run(self, inputs: Inputs) -> Available | Leased | Stopping:
        exporter, takeover = self.exporter, self.takeover
        if inputs.shutdown is not None:
            return Stopping(exporter)
        restart, before = takeover.restart, takeover.before
        if restart in (Restart.NEW, Restart.NOTHING):
            if restart is Restart.NEW and before is not None:
                logger.info(
                    "Not finishing hooks of lease %s (uid %s): lease %s is assigned now",
                    takeover.lease_name,
                    takeover.lease_uid,
                    inputs.lease_assignment.key.name if inputs.lease_assignment is not None else "",
                )
            return Available(exporter)
        key = (
            inputs.lease_assignment.key
            if (
                takeover.assigned
                and inputs.lease_assignment is not None
                and (inputs.lease_assignment.key.name, inputs.lease_assignment.key.uid)
                == (takeover.lease_name, takeover.lease_uid)
            )
            else LeaseKey(takeover.lease_name, 1, takeover.lease_uid)
        )
        lease = LeaseContext(
            key=key,
            client_name=takeover.client_name,  # kept by the record, as the lease may have ended
            hooks=HookPlan(tracked=True, recorded=True),
            takeover=takeover,
        )
        set_log_context(lease_id=lease.key.name, exporter=exporter.exporter_name)
        set_log_context(client=lease.client_name)
        return Leased(exporter, lease)


@dataclass
class Available:
    """Admit a new lease or honor exporter shutdown.

    Waiting state: honor an outstanding shutdown before admission. Reject the
    last completed assignment key so a stale observation cannot reopen the same
    lease. Otherwise admit the current assignment and transition to ``Leased``,
    which opens its session. Return ``None`` when there is nothing admissible.
    """

    exporter: Exporter
    last_completed: LeaseKey | None = None
    # Standalone TCP injects its session here; controller mode leaves this None
    # and Leased falls back to exporter.session_for_lease().
    session_context: AbstractAsyncContextManager[tuple[Session, str, str]] | None = None

    async def run(self, inputs: Inputs) -> Leased | Stopping | None:
        # Drain/stop-now already requested: never admit another lease.
        if inputs.shutdown:
            return Stopping(self.exporter)
        if self.exporter.exporter_status != ExporterStatus.AVAILABLE:
            await self.exporter.report_status(ExporterStatus.AVAILABLE, "Available for new lease")
        lease_assignment = inputs.lease_assignment
        # Skip a stale snapshot of the lease we just tore down.
        if not lease_assignment or lease_assignment.key == self.last_completed:
            return None

        lease = LeaseContext(
            key=lease_assignment.key,
            client_name=lease_assignment.client_name,
            # Hook records identify a lease by its UID, which every controller that keeps them sends.
            hooks=HookPlan(
                tracked=(
                    inputs.controller_has_hook_states
                    and self.exporter.records_lease_hooks
                    and bool(lease_assignment.key.uid)
                )
            ),
        )
        set_log_context(
            **{"lease_id": lease.key.name, "exporter": self.exporter.exporter_name, **lease_assignment.context}
        )
        set_log_context(client=lease.client_name)
        logger.info("Starting new lease: %s", lease.key.name)
        return Leased(self.exporter, lease, session_context=self.session_context)


@dataclass
class _LeaseState:
    """States inside ``Leased`` share one context, including its assignment key."""

    exporter: Exporter
    lease: LeaseContext


@dataclass
class Leased:
    """Own one lease's session, sockets, drivers, and I/O for as long as it runs.

    Composite state: open the session, and in controller mode the lease's
    Listen/dial tasks, then run the lease's own states as a nested machine
    inside that ``async with`` block, from ``BeforeLeaseHook`` until one returns
    ``ExitFSM``. Leaving the block stops and joins lease I/O before closing the
    session, sockets, and drivers, whether the lease's states exited, failed, or
    were cancelled.

    New and recovered leases follow the same phases. Recovery that needs only
    settlement opens no resources. Resumed and cleanup-only leases do not reset
    the device; cleanup-only leases do not listen for clients. Neither does a
    lease that ended while its session was being set up.

    A failed close propagates and does not free the admission slot. Clear
    lease-local log context, then return ``Available(last_completed=key)`` to
    continue serving, or ``Stopping`` for exit-on-lease-end and standalone mode.
    """

    exporter: Exporter
    lease: LeaseContext
    session_context: AbstractAsyncContextManager[tuple[Session, str, str]] | None = None

    async def run(self, inputs: Inputs) -> Available | Stopping:
        exporter, lease = self.exporter, self.lease
        restart = lease.takeover.restart if lease.takeover is not None else Restart.NEW
        reset_device = restart in (Restart.NEW, Restart.FINISH_SETUP)
        session_context = (
            nullcontext(None)
            if restart is Restart.SETTLE
            else self.session_context or exporter.session_for_lease(reset_device=reset_device)
        )
        async with session_context as connection:
            if connection is not None:
                session, lease.socket_path, lease.hook_socket_path = connection
                lease.session = session
                session.lease_context = lease
                session.on_end_session = partial(exporter.fsm.inputs.request_end_session, lease.key)
                # All entries pass through setup; buffer dials until its outcome is published.
                session.update_status(ExporterStatus.BEFORE_LEASE_HOOK, "Preparing lease")
            # Controller mode: Listen/dial tasks for this lease, closed before its session.
            # Not for a lease that ended during session setup: this state's snapshot predates it.
            latest = exporter.fsm.inputs.snapshot()
            ended = _released(latest, lease.key) or _stop_now(latest)
            serve_clients = (
                connection is not None and restart is not Restart.CLEAN_UP and not exporter.standalone and not ended
            )
            async with exporter.lease_connections(lease) if serve_clients else nullcontext():
                await exporter.fsm.run_nested(BeforeLeaseHook(exporter, lease))
        clear_log_context()
        set_log_context(exporter=exporter.exporter_name)
        if exporter.exit_on_lease_end and not exporter.standalone:
            exporter.stop(should_unregister=True)
        # One-shot / standalone sessions exit after this lease.
        if exporter.exit_on_lease_end or exporter.standalone:
            return Stopping(exporter)
        # Available gets a fresh snapshot: it honors shutdown before admitting any replacement.
        return Available(exporter, last_completed=lease.key)


@dataclass
class BeforeLeaseHook(_LeaseState):
    """Run the before-lease hook for an admitted assignment.

    Activity state: new and recovered leases enter here. Preserve a completed
    setup's outcome, or finish a cut-off setup according to ``onInterrupt``.
    Cleanup-only and settled recoveries advance without running setup.
    Session setup awaits, so check the latest assignment first:
    if it was revoked or stop-now applies,
    the setup does not start and its record is closed. Pass cleanup eligibility
    through ``LeaseReady``, which advances without publishing readiness.
    Otherwise record the hook's start with the controller, which can refuse it
    (``ExitFSM``), await the execution-only before-lease hook under a shielded
    cancel scope, record its outcome, and select ``LeaseReady`` or
    ``BeforeLeaseHookFailed`` from it.
    """

    async def run(self, inputs: Inputs) -> LeaseReady | BeforeLeaseHookFailed | ExitFSM:
        exporter, lease = self.exporter, self.lease
        if lease.takeover is not None:
            takeover, before = lease.takeover, lease.takeover.before
            if takeover.restart is Restart.SETTLE:
                return LeaseReady(exporter, lease, message=None)
            if takeover.restart is Restart.CLEAN_UP:
                if before is not None and before.phase not in FINISHED_HOOK_PHASES:
                    await exporter.record_lease_hook(
                        lease,
                        "before_lease",
                        LeaseHookPhase.FAILED,
                        "beforeLease hook did not finish: the lease ended while the exporter was restarting",
                        attempts=max(before.attempts, 1),
                    )
                return LeaseReady(exporter, lease, message=None)
            assert before is not None
            if before.phase in FINISHED_HOOK_PHASES:
                message = resumed_ready_message(before)
                if message is None:
                    return BeforeLeaseHookFailed(
                        exporter, lease, RuntimeError(before.message or "beforeLease hook failed")
                    )
                return LeaseReady(exporter, lease, message)
            lease.hooks.finish_cut_off("before_lease", before, exporter.on_interrupt("before_lease"), lease.key.name)
        if _released(inputs, lease.key) or _stop_now(inputs):
            # Close a setup that will not run; cleanup runs only if its start was recorded.
            cleanup_owed = await exporter.setup_did_not_start(lease)
            return LeaseReady(exporter, lease, message=None, cleanup_owed=cleanup_owed)
        _update_client(inputs, lease)
        return await self._run_hook()

    async def _run_hook(self) -> LeaseReady | BeforeLeaseHookFailed | ExitFSM:
        """Record and execute setup that this process still owes."""
        exporter, lease = self.exporter, self.lease
        executor = exporter.hook_executor
        warning = None
        try:
            if executor is None or executor.config.before_lease is None:
                # No setup hook: the record must still show the lease as set up.
                if not await exporter.record_lease_hook(lease, "before_lease", LeaseHookPhase.SKIPPED):
                    return ExitFSM()
            else:
                # The record's retries stop by themselves once this lease ends.
                if not await exporter.record_start(lease, "before_lease"):
                    await exporter.setup_did_not_start(lease)
                    return ExitFSM()
                await exporter.report_status(ExporterStatus.BEFORE_LEASE_HOOK, "Running beforeLease hook", lease=lease)
                # Ordinary stop/release updates are inputs. External cancellation also
                # leaves this bounded hook time to finish before its session is closed.
                with CancelScope(shield=True):
                    warning = await executor.execute_before_lease_hook(lease)
                await exporter.record_outcome(lease, "before_lease", warning)
        except HookExecutionError as error:
            await exporter.record_lease_hook(lease, "before_lease", LeaseHookPhase.FAILED, str(error), error.on_failure)
            return BeforeLeaseHookFailed(exporter, lease, error)
        except Exception as error:  # noqa: BLE001 - failure policy is the successor state's
            await exporter.record_lease_hook(lease, "before_lease", LeaseHookPhase.FAILED, str(error))
            return BeforeLeaseHookFailed(exporter, lease, error)
        if warning:
            return LeaseReady(exporter, lease, f"{HOOK_WARNING_PREFIX}beforeLease hook warning: {warning}")
        return LeaseReady(exporter, lease)


@dataclass
class LeaseReady(_LeaseState):
    """Serve an active lease until the session needs finishing.

    Waiting state: if setup supplied no ready message, advance straight to
    ``AfterLeaseHook`` without publishing readiness. Otherwise inspect shutdown
    mode, revocation/reassignment, and this lease's EndSession request from the
    input snapshot. Report ``LEASE_READY``
    with ``message`` (a before-hook warning, or that the lease was resumed) while
    normal service continues and return ``None``. Transition to ``AfterLeaseHook`` when the
    session must finish. On stop-now, a lease whose hooks the controller tracks
    is left in place for the next exporter process instead (``ExitFSM``).
    """

    message: str | None = "Ready for commands"
    """None means setup did not yield a serving phase; continue directly to cleanup."""
    cleanup_owed: bool = True

    async def run(self, inputs: Inputs) -> AfterLeaseHook | ExitFSM | None:
        _update_client(inputs, self.lease)
        if self.message is None:
            return AfterLeaseHook(self.exporter, self.lease, skip_hook=not self.cleanup_owed)
        if _released(inputs, self.lease.key) or inputs.end_session == self.lease.key:
            return AfterLeaseHook(self.exporter, self.lease)
        if _stop_now(inputs):
            if _hand_off(self.exporter, inputs, self.lease):
                return ExitFSM()
            return AfterLeaseHook(self.exporter, self.lease)
        # Still serving: publish LEASE_READY once.
        if self.exporter.exporter_status != ExporterStatus.LEASE_READY:
            await self.exporter.report_status(ExporterStatus.LEASE_READY, self.message, lease=self.lease)
        return None


@dataclass
class BeforeLeaseHookFailed(_LeaseState):
    """Hold a failed before-lease hook outcome until cleanup policy applies.

    Waiting/policy state: publish ``BEFORE_LEASE_HOOK_FAILED``. Explicit
    ``HookExecutionError`` outcomes never run the after-hook: ``endLease`` goes
    to ``ReleasingLease``; ``exit`` requests drain shutdown and waits in
    ``AwaitingLeaseRelease``. Unexpected failures retain the failed status until
    release, stop-now, or EndSession in the inputs requires ``AfterLeaseHook``
    cleanup. On stop-now, a lease whose hooks the controller tracks is left in
    place for the next exporter process instead (``ExitFSM``).
    """

    error: Exception

    async def run(self, inputs: Inputs) -> ReleasingLease | AwaitingLeaseRelease | AfterLeaseHook | ExitFSM | None:
        if self.exporter.exporter_status != ExporterStatus.BEFORE_LEASE_HOOK_FAILED:
            await self.exporter.report_status(
                ExporterStatus.BEFORE_LEASE_HOOK_FAILED,
                f"beforeLease hook failed: {self.error}",
                lease=self.lease,
            )
        if isinstance(self.error, HookExecutionError):
            # Explicit before-hook failures never run the after-hook.
            if self.error.should_end_lease():
                # A lease whose setup failed with endLease owes no cleanup: close
                # its record, or the controller holds this exporter for it.
                await self.exporter.record_lease_hook(
                    self.lease, "after_lease", LeaseHookPhase.SKIPPED, "beforeLease hook failed"
                )
                return ReleasingLease(self.exporter, self.lease)
            # on_failure=exit: drain shutdown, keep reservation until controller releases.
            self.exporter.stop(wait_for_lease_exit=True, should_unregister=True, exit_code=1)
            return AwaitingLeaseRelease(self.exporter, self.lease)
        # Unexpected failures retain their failed status until the lease needs cleanup.
        if _released(inputs, self.lease.key) or inputs.end_session == self.lease.key:
            return AfterLeaseHook(self.exporter, self.lease)
        if _stop_now(inputs):
            if _hand_off(self.exporter, inputs, self.lease):
                return ExitFSM()
            return AfterLeaseHook(self.exporter, self.lease)
        return None


@dataclass
class AfterLeaseHook(_LeaseState):
    """Run the after-lease cleanup hook once for this assignment.

    Activity state: record the hook's start with the controller, await the
    execution-only after-lease hook under a shielded cancel scope, record its
    outcome, then select ``AwaitingLeaseRelease`` or ``AfterLeaseHookFailed``.
    The hook is recorded as skipped, and does not run, when none is configured
    or the predecessor supplies ``skip_hook`` because setup never ran; it does
    not run either if the controller refuses its start. Recovery preserves a
    completed cleanup record and finishes cut-off cleanup per ``onInterrupt``.
    Settled recovery advances without publishing a new status. Reports ``AVAILABLE``
    after a successful (or warning-only) cleanup; reservation retention still
    belongs to the successor.
    """

    skip_hook: bool = False

    async def run(self, inputs: Inputs) -> AwaitingLeaseRelease | AfterLeaseHookFailed:
        _update_client(inputs, self.lease)
        exporter, lease = self.exporter, self.lease
        if lease.takeover is not None:
            takeover = lease.takeover
            if takeover.restart is Restart.SETTLE:
                if takeover.after is None:
                    await exporter.record_lease_hook(
                        lease, "after_lease", LeaseHookPhase.SKIPPED, "beforeLease hook failed"
                    )
                return AwaitingLeaseRelease(exporter, lease)
            if takeover.after is not None:
                lease.hooks.finish_cut_off(
                    "after_lease", takeover.after, exporter.on_interrupt("after_lease"), lease.key.name
                )
        executor = exporter.hook_executor
        warning = None
        reason = "beforeLease hook failed" if self.skip_hook else None
        try:
            if reason is None and (executor is None or executor.config.after_lease is None):
                reason = "no afterLease hook configured"
            if reason is not None:
                # Close the lease's record, so it owes no cleanup.
                await exporter.record_lease_hook(lease, "after_lease", LeaseHookPhase.SKIPPED, reason)
            else:
                await exporter.report_status(ExporterStatus.AFTER_LEASE_HOOK, "Running afterLease hook", lease=lease)
                if not await exporter.record_start(lease, "after_lease"):
                    # Another lease has the board now, or the next process runs the
                    # hook; this one must not touch the board.
                    logger.warning(
                        "Not running afterLease hook for lease %s: its start was not recorded", lease.key.name
                    )
                else:
                    assert executor is not None
                    # Ordinary stop/release updates are inputs. External cancellation also
                    # leaves this bounded hook time to finish before its session is closed.
                    with CancelScope(shield=True):
                        warning = await executor.execute_after_lease_hook(lease)
                    await exporter.record_outcome(lease, "after_lease", warning)
        except Exception as error:  # noqa: BLE001 - failure policy belongs to the successor state
            return AfterLeaseHookFailed(exporter, lease, error)
        # Session is done; AVAILABLE here does not free the controller reservation yet.
        message = f"{HOOK_WARNING_PREFIX}afterLease hook warning: {warning}" if warning else "Available for new lease"
        if inputs.shutdown is None:
            await exporter.report_status(ExporterStatus.AVAILABLE, message, lease=lease)
        return AwaitingLeaseRelease(exporter, lease)


@dataclass
class AfterLeaseHookFailed(_LeaseState):
    """Apply after-lease hook failure policy, then wait for release or close.

    Activity/policy state: publish ``AFTER_LEASE_HOOK_FAILED``. Explicit
    ``endLease`` failures go through ``ReleasingLease``; ``exit`` requests drain
    shutdown. All paths then reach ``AwaitingLeaseRelease`` (or release then
    exit) so reservation and transport teardown stay ordered.
    """

    error: Exception

    async def run(self, inputs: Inputs) -> ReleasingLease | AwaitingLeaseRelease:
        await self.exporter.report_status(
            ExporterStatus.AFTER_LEASE_HOOK_FAILED,
            f"afterLease hook failed: {self.error}",
            lease=self.lease,
        )
        if isinstance(self.error, HookExecutionError):
            if self.error.should_end_lease():
                return ReleasingLease(self.exporter, self.lease)
            # on_failure=exit: request drain; still wait for release before closing.
            self.exporter.stop(wait_for_lease_exit=True, should_unregister=True, exit_code=1)
        # Unexpected failures still retain reservation until release/stop-now.
        return AwaitingLeaseRelease(self.exporter, self.lease)


@dataclass
class ReleasingLease(_LeaseState):
    """Request controller release after an explicit ``endLease`` hook failure.

    Activity state: reached only for ``endLease`` hook failures. In standalone
    mode the single failed session is retained until stop
    (``AwaitingLeaseRelease``). Otherwise preserve the one-second
    failure-observation window for polling clients, attempt a named release when
    still assigned, then return ``ExitFSM`` so ``Leased`` closes the lease.
    Ordinary cleanup never enters this state.
    """

    async def run(self, inputs: Inputs) -> ExitFSM | AwaitingLeaseRelease:
        if self.exporter.standalone:
            # Direct mode retains its single failed session until the exporter stops.
            return AwaitingLeaseRelease(self.exporter, self.lease)
        if not _released(inputs, self.lease.key) and not _stop_now(inputs):
            # Preserve the existing observation window for clients polling failed status.
            await sleep(1)
            # Named ReleaseLease so a delayed retry cannot target a replacement.
            await self.exporter.request_lease_release(self.lease.key)
        return ExitFSM()


@dataclass
class AwaitingLeaseRelease(_LeaseState):
    """Retain reservation and final-log access after hooks complete.

    Waiting state: may report ``AVAILABLE`` while still holding the controller
    reservation—only ``Available`` admits another lease. Return ``None`` until
    controller release/reassignment or stop-now; return ``ExitFSM`` immediately
    if one already applies, so ``Leased`` closes the lease. EndSession (and
    drain alone) does not release the reservation.

    A recovered lease whose hooks were already settled exits without waiting
    or opening resources; request release only for its recorded ``endLease``
    failure. ``Available.last_completed`` prevents admitting that assignment again.
    """

    async def run(self, inputs: Inputs) -> ExitFSM | None:
        _update_client(inputs, self.lease)
        takeover = self.lease.takeover
        if takeover is not None and takeover.restart is Restart.SETTLE:
            if takeover.assigned and (
                hook_failure_ended_lease(takeover.before) or hook_failure_ended_lease(takeover.after)
            ):
                await self.exporter.request_lease_release(self.lease.key)
            return ExitFSM()
        # Only controller release/reassignment or stop-now frees the reservation.
        if _released(inputs, self.lease.key) or _stop_now(inputs):
            return ExitFSM()
        # EndSession (and drain alone) does not release the controller reservation.
        return None


@dataclass
class Stopping:
    """Finish exporter shutdown and terminate the lifecycle runner.

    Activity state: publish offline status and complete applicable controller
    unregistration, telemetry, and runtime-sidecar shutdown via
    ``Exporter.finish_shutdown``, then return ``ExitFSM()``.
    """

    exporter: Exporter

    async def run(self, inputs: Inputs) -> ExitFSM:
        # Offline status, unregister, telemetry, and sidecar cleanup live on Exporter.
        await self.exporter.finish_shutdown()
        return ExitFSM()


def _stop_now(inputs: Inputs) -> bool:
    return bool(inputs.shutdown) and inputs.shutdown.mode == ShutdownMode.STOP_NOW


def _released(inputs: Inputs, key: LeaseKey) -> bool:
    return not inputs.lease_assignment or inputs.lease_assignment.key != key


def _update_client(inputs: Inputs, lease: LeaseContext) -> None:
    if inputs.lease_assignment and inputs.lease_assignment.key == lease.key:
        lease.client_name = inputs.lease_assignment.client_name
        set_log_context(client=lease.client_name)


def _hand_off(exporter: Exporter, inputs: Inputs, lease: LeaseContext) -> bool:
    """A dying process leaves a live lease to the next one instead of ending it.

    With the lease's hooks tracked by the controller, the next process resumes
    it, or runs its afterLease hook if it ended meanwhile. A dying process
    never cleans up a live lease, since it may not be able to report the
    outcome.
    """
    if not (lease.hooks.tracked and not _released(inputs, lease.key) and inputs.end_session != lease.key):
        return False
    exporter.hand_off_lease(lease.key.name)
    return True
