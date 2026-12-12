import json
import logging
import os
import sys
import time
from contextlib import AsyncExitStack, ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import anyio
import anyio.from_thread
import anyio.to_thread
import click
import grpc
import grpc.aio
from anyio import create_task_group, get_cancelled_exc_class
from anyio.from_thread import start_blocking_portal
from jumpstarter_cli_common.config import opt_config
from jumpstarter_cli_common.exceptions import find_exception_in_group, handle_exceptions_with_reauthentication
from jumpstarter_cli_common.oidc import (
    TOKEN_EXPIRY_WARNING_SECONDS,
    Config,
    decode_jwt_issuer,
    format_duration,
    get_token_remaining_seconds,
)
from jumpstarter_cli_common.signal import signal_handler

from .common import (
    opt_acquisition_timeout,
    opt_allow_disabled,
    opt_dial_timeout,
    opt_duration_partial,
    opt_exporter_name,
    opt_retry_timeout,
    opt_selector,
)
from .formatter import RSTStrippingCommand
from .login import relogin_client
from .members import MemberRequest, opt_members, parse_member_request
from jumpstarter.client import DirectLease
from jumpstarter.client.client import client_from_path, fetch_motd
from jumpstarter.client.exceptions import LeaseError
from jumpstarter.client.grpc import ForwardEndpoint, LeaseForward
from jumpstarter.client.telemetry import attach_client_telemetry
from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus
from jumpstarter.common.exceptions import (
    ConnectionError,
    ExporterOfflineError,
    ExporterUnreachableError,
)
from jumpstarter.common.utils import launch_members_shell, launch_shell, shell_is_bash
from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.env import JMP_CLIENT_CONFIG, JMP_LEASE
from jumpstarter.config.exporter import ExporterConfigV1Alpha1
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.utils.env import JMP_LEASE_FORWARDS

logger = logging.getLogger(__name__)

# Refresh token when less than this many seconds remain
_TOKEN_REFRESH_THRESHOLD_SECONDS = 120

# How often a client re-checks that it still has access to the lease. This
# bounds the exposure window between an owner revoking a share (or transferring
# the lease) and the client's live session tearing itself down.
_SHARED_ACCESS_POLL_SECONDS = 15
# gRPC deadline for the one-off lease reads that decide how a session ends
_LEASE_CHECK_TIMEOUT_SECONDS = 5
# gRPC deadline for the local client that registers `j` completion; past it,
# the shell starts without completion
_LOCAL_CLIENT_TIMEOUT_SECONDS = 5


def _run_shell_only(lease, config, command, path: str, motd: str | None = None, client=None) -> int:
    """Run just the shell command without log streaming."""
    allow = config.drivers.allow if config is not None else getattr(lease, "allow", [])
    unsafe = config.drivers.unsafe if config is not None else getattr(lease, "unsafe", False)
    use_profiles = config.shell.use_profiles if config is not None else False
    insecure = getattr(lease, "insecure", False)
    passphrase = getattr(lease, "passphrase", None)
    return launch_shell(
        path,
        lease.exporter_name,
        allow,
        unsafe,
        use_profiles,
        command=command,
        lease=lease,
        insecure=insecure,
        passphrase=passphrase,
        motd=motd,
        client=client,
    )


@contextmanager
def _local_client(path: str, *, connect: bool = True):
    """Yield a client of the local exporter at ``path``, or None.

    The shell uses it to register `j` completion, which is best effort: if
    the client cannot connect, the shell starts without completion.
    """
    with ExitStack() as stack:
        client = None
        if connect:
            try:
                portal = stack.enter_context(start_blocking_portal())
                # SAFETY: the exporter config is local thus considered trusted
                client = stack.enter_context(
                    portal.wrap_async_context_manager(
                        client_from_path(
                            path, portal, stack, allow=[], unsafe=True, report_timeout=_LOCAL_CLIENT_TIMEOUT_SECONDS
                        )
                    )
                )
                stack.callback(client.close)
            except Exception:
                logger.debug("Failed to connect to the local exporter for completion", exc_info=True)
        yield client


def _warn_about_expired_token(lease_name: str, selector: str) -> None:
    """Warn user that lease won't be cleaned up due to expired token."""
    click.echo(click.style("\nToken expired - lease cleanup will fail.", fg="yellow", bold=True))
    click.echo(click.style(f"Lease '{lease_name}' will remain active.", fg="yellow"))
    click.echo(click.style(f"To reconnect: JMP_LEASE={lease_name} jmp shell", fg="cyan"))


async def _update_lease_channel(config, lease) -> None:
    """Update the lease's gRPC channel with the current config credentials."""
    if lease is not None:
        new_channel = await config.channel()
        lease.refresh_channel(new_channel)


async def _try_refresh_token(config, lease) -> bool:
    """Attempt to refresh the token and update the lease channel.

    Returns True if refresh succeeded, False otherwise.
    """
    refresh_token = getattr(config, "refresh_token", None)
    if not refresh_token:
        return False

    old_token = config.token
    old_refresh_token = config.refresh_token
    try:
        issuer = decode_jwt_issuer(config.token)
        oidc = Config(
            issuer=issuer,
            client_id="jumpstarter-cli",
            offline_access=True,
        )

        tokens = await oidc.refresh_token_grant(refresh_token)
        config.token = tokens["access_token"]
        new_refresh_token = tokens.get("refresh_token")
        if new_refresh_token is not None:
            config.refresh_token = new_refresh_token

        # Update the lease channel first (critical for the running session)
        await _update_lease_channel(config, lease)

        # Persist to disk (best-effort, uses original config path)
        try:
            ClientConfigV1Alpha1.save(config, path=config.path)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to save refreshed token to disk: %s", e)

        return True
    except Exception as e:  # noqa: BLE001
        # Restore old token so the monitor doesn't think we succeeded
        config.token = old_token
        config.refresh_token = old_refresh_token
        logger.debug("Token refresh failed: %s", e)
        return False


async def _try_reload_token_from_disk(config, lease) -> bool:
    """Check if the config on disk has a newer/valid token (e.g. from 'jmp login').

    If a valid token is found on disk, updates the in-memory config and lease channel.
    Returns True if a valid token was loaded, False otherwise.
    """
    config_path = getattr(config, "path", None)
    if not config_path:
        return False

    old_token = config.token
    old_refresh_token = config.refresh_token
    try:
        disk_config = ClientConfigV1Alpha1.from_file(config_path)
        disk_token = getattr(disk_config, "token", None)
        if not disk_token or disk_token == config.token:
            return False

        # Check if the token on disk is actually valid
        disk_remaining = get_token_remaining_seconds(disk_token)
        if disk_remaining is None or disk_remaining <= 0:
            return False

        # Token on disk is valid and different - use it
        config.token = disk_token
        config.refresh_token = getattr(disk_config, "refresh_token", None)

        # Update the lease channel (critical for the running session)
        await _update_lease_channel(config, lease)

        return True
    except Exception as e:  # noqa: BLE001
        config.token = old_token
        config.refresh_token = old_refresh_token
        logger.debug("Failed to reload token from disk: %s", e)
        return False


async def _attempt_token_recovery(config, lease) -> str | None:
    """Try all available methods to recover a valid token.

    Attempts OIDC refresh first, then falls back to reloading from disk
    (e.g. if user ran 'jmp login' from the shell).

    Returns a message describing the recovery method, or None if all failed.
    """
    if await _try_refresh_token(config, lease):
        return "Token refreshed automatically."
    if await _try_reload_token_from_disk(config, lease):
        return "Token reloaded from login."
    return None


def _warn_refresh_failed(remaining: float) -> None:
    """Warn the user that token refresh failed."""
    if remaining > 0:
        duration = format_duration(remaining)
        click.echo(
            click.style(
                f"\nToken expires in {duration} and auto-refresh failed. "
                "Run 'jmp login' from this shell to refresh manually.",
                fg="yellow",
                bold=True,
            )
        )
    else:
        click.echo(
            click.style(
                "\nToken expired and auto-refresh failed. "
                "New commands will fail until you run 'jmp login' from this shell.",
                fg="red",
                bold=True,
            )
        )


async def _handle_token_refresh(config, lease, remaining, warn_state, token_state=None) -> None:
    """Try to recover the token and update warning state accordingly."""
    recovery_msg = await _attempt_token_recovery(config, lease)
    if recovery_msg:
        click.echo(click.style(f"\n{recovery_msg}", fg="green"))
        warn_state["expiry"] = False
        warn_state["refresh_failed"] = False
        warn_state["token_expired"] = False
        if token_state is not None:
            token_state["expired_unrecovered"] = False
    elif remaining <= 0 and not warn_state["token_expired"]:
        _warn_refresh_failed(remaining)
        warn_state["token_expired"] = True
        if token_state is not None:
            token_state["expired_unrecovered"] = True
    elif remaining > 0 and not warn_state["refresh_failed"]:
        _warn_refresh_failed(remaining)
        warn_state["refresh_failed"] = True


async def _monitor_token_expiry(config, lease, cancel_scope, token_state=None) -> None:
    """Monitor token expiry, auto-refresh when possible, warn user otherwise.

    this monitor:
    1. Proactively refreshes the token before it expires using the refresh token
    2. Updates the lease's gRPC channel with new credentials
    3. If refresh fails, periodically checks the config on disk for a token
       refreshed externally (e.g. via 'jmp login' from within the shell)
    4. Never cancels the scope - the shell stays alive regardless
    """
    token = getattr(config, "token", None)
    if not token:
        return

    warn_state = {"expiry": False, "refresh_failed": False, "token_expired": False}
    while not cancel_scope.cancel_called:
        try:
            # Re-read config.token each iteration since it may have been refreshed
            remaining = get_token_remaining_seconds(config.token)
            if remaining is None:
                return

            if remaining <= _TOKEN_REFRESH_THRESHOLD_SECONDS:
                await _handle_token_refresh(config, lease, remaining, warn_state, token_state)
            elif remaining <= TOKEN_EXPIRY_WARNING_SECONDS and not warn_state["expiry"]:
                duration = format_duration(remaining)
                click.echo(
                    click.style(
                        f"\nToken expires in {duration}. Will attempt auto-refresh.",
                        fg="yellow",
                        bold=True,
                    )
                )
                warn_state["expiry"] = True

            # Check more frequently as we approach expiry
            if remaining <= _TOKEN_REFRESH_THRESHOLD_SECONDS:
                await anyio.sleep(5)
            else:
                await anyio.sleep(30)
        except Exception:  # noqa: BLE001
            return


async def _monitor_shared_access(lease, cancel_scope) -> None:
    """End the session once this client has lost access to the lease.

    Revoking a share (owner running `jmp share remove`, or an access-policy
    change dropping the client from the lease's effective set) or transferring
    the lease does NOT forcibly tear down a router stream the exporter has
    already established — the controller only stops granting *new* connections.
    So to honor either for a live session, the client polls its own lease and
    ends the session once it is neither the owner nor in the effective
    (granted) share set.

    This is a *soft*, cooperative guarantee with a bounded exposure window (up to
    one poll interval): a client that ignores this signal, or whose clock is
    stopped, keeps its existing stream until the exporter itself drops it. The
    hard guarantee remains the owner's: `jmp delete lease` / release ends the
    lease for everyone.

    A lease that ended is left to the lease monitor, which ends the session for
    every client: the controller clears the share set when a lease ends, so it
    would otherwise look like revoked access.
    """
    client_name = lease.client_name
    if not client_name:
        return
    while not cancel_scope.cancel_called:
        try:
            fresh = await lease.get()
        except Exception:
            # Transient list/get failures must not tear down a healthy session;
            # keep the stream and retry on the next tick.
            logger.debug("shared-access monitor: could not refresh lease %s", lease.name, exc_info=True)
            await anyio.sleep(_SHARED_ACCESS_POLL_SECONDS)
            continue
        if fresh.effective_end_time is not None:
            return
        if not fresh.is_accessible_by(client_name):
            # The owner is recorded at acquisition, so a transfer before the
            # first poll still reads as a transfer
            if fresh.client != lease.owner:
                reason = f"Lease {lease.name} has been transferred to {fresh.client}."
            else:
                reason = "Shared access to this lease has been revoked."
            click.echo(click.style(f"\n{reason} Exiting session.", fg="yellow", bold=True))
            lease.lease_revoked = True
            if lease.lease_ending_callback is not None:
                # The shell runs in a worker thread that cancellation cannot
                # stop; end it the way lease expiry does.
                lease.lease_ending_callback(lease, timedelta(0))
            else:
                # No shell yet; launch_shell ends one that starts after this.
                cancel_scope.cancel()
            return
        await anyio.sleep(_SHARED_ACCESS_POLL_SECONDS)


async def _still_owns_lease(lease) -> bool:
    """Whether the controller confirms this client still holds the lease.

    EndSession runs the afterLease hook on whatever lease the exporter is
    serving, without checking who asks, so the lease must still be ours.
    lease_revoked is not enough: the shared-access monitor polls every
    _SHARED_ACCESS_POLL_SECONDS, and an owner who transfers the lease and
    exits straight away gets here before the monitor has noticed.

    Anything short of the controller's confirmation counts as no. The
    exporter runs the hook itself when the lease ends, so skipping EndSession
    only means this session does not watch it.
    """
    try:
        fresh = await lease.get(timeout=_LEASE_CHECK_TIMEOUT_SECONDS)
    except Exception:
        logger.debug("Ownership check for lease %s failed", lease.name, exc_info=True)
        logger.info(
            "Could not confirm that lease %s is still ours, so its afterLease hook will run when the lease ends",
            lease.name,
        )
        return False
    if fresh.client != lease.client_name:
        logger.info("Lease %s now belongs to %s, so its afterLease hook is theirs to run", lease.name, fresh.client)
        return False
    return fresh.effective_end_time is None


async def _lease_has_ended(lease) -> bool:
    """Whether the controller says the lease has ended.

    A Dial on an ended lease fails like one on a lost exporter or, for a shared
    client, like one on a transferred lease, since the controller clears the
    share set when the lease ends. The lease monitor may not have polled since,
    least of all during the first Dial, which runs before it starts. A lease
    never stops being ended, so a read after the failure tells them apart. If
    the controller cannot be reached, the failure keeps its usual meaning.
    """
    try:
        fresh = await lease.get(timeout=_LEASE_CHECK_TIMEOUT_SECONDS)
    except Exception:
        logger.debug("Could not check whether lease %s has ended", lease.name, exc_info=True)
        return False
    if fresh.effective_end_time is None:
        return False
    logger.info("Lease %s ended at %s", lease.name, fresh.effective_end_time)
    return True


async def _cancel_if_connection_lost(monitor, coro):
    """Run *coro* but cancel it as soon as monitor.connection_lost becomes True.

    Returns the coroutine's result, or None if cancelled due to connection loss.
    """
    result = None
    async with anyio.create_task_group() as tg:
        async def _watcher():
            while not monitor.connection_lost:
                await anyio.sleep(1)
            tg.cancel_scope.cancel()

        tg.start_soon(_watcher)
        result = await coro
        tg.cancel_scope.cancel()
    return result


async def _run_shell_with_lease_async(lease, exporter_logs, config, command, cancel_scope):
    """Run an interactive session, ignoring exporter loss or a lease end that arrives after the shell exits.

    The shell runs in a worker thread that anyio cannot cancel. If a
    per-connection Dial fails while the user is at the prompt, the listener's
    task group cancels the session, but the cancellation only lands once the
    shell returns - discarding its exit code and making the caller's retry loop
    reconnect the user into a fresh shell. Once the shell has exited the user
    is done, so report its exit code instead.
    """
    exit_code = None  # recorded from inside the shell thread once it returns

    def record_exit(code):
        nonlocal exit_code
        exit_code = code

    try:
        return await _run_shell_session(lease, exporter_logs, config, command, cancel_scope, record_exit)
    except (BaseExceptionGroup, ExporterUnreachableError) as exc:
        if isinstance(exc, BaseExceptionGroup):
            unreachable = find_exception_in_group(exc, ExporterUnreachableError)
            ended_quietly = lease.lease_ended and find_exception_in_group(exc, ExporterOfflineError) is None
        else:
            unreachable, ended_quietly = exc, False
        if exit_code is None or (unreachable is None and not ended_quietly):
            raise
        logger.debug("Session failed after the shell exited, keeping its exit code: %s", exc)
        return exit_code


async def _run_shell_session(lease, exporter_logs, config, command, cancel_scope, on_shell_exit):  # noqa: C901
    """Run shell with lease context managers and wait for afterLease hook if logs enabled.

    When exporter_logs is enabled, this function will:
    1. Connect and start log streaming with background status monitor
    2. Wait for beforeLease hook to complete (logs stream in real-time)
    3. Run the shell command
    4. After shell exits, call EndSession to trigger and wait for afterLease hook
    5. Logs stream to client during hook execution
    6. Release the lease after hook completes

    Uses non-blocking polling via StatusMonitor for robust status tracking.
    If Ctrl+C is pressed during EndSession, the wait is skipped but the lease is still released.
    """
    async with lease.serve_unix_async() as path, lease.monitor_async():
        # Use ExitStack for the client (required by client_from_path)
        with ExitStack() as stack:
            async with client_from_path(
                path,
                lease.portal,
                stack,
                allow=lease.allow,
                unsafe=lease.unsafe,
                tls_config=getattr(lease, "tls_config", None),
                grpc_options=getattr(lease, "grpc_options", None),
                insecure=getattr(lease, "insecure", False),
                passphrase=getattr(lease, "passphrase", None),
            ) as client:
                try:
                    await client.get_status_async()
                except grpc.aio.AioRpcError as e:
                    if e.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                        raise ExporterUnreachableError(
                            f"Exporter {lease.exporter_name} did not respond to initial status check"
                        ) from e
                    raise  # pragma: no cover

                # Start log streaming and status monitor together
                # The status monitor polls in the background for reliable status tracking
                async with (
                    client.log_stream_async(show_all_logs=exporter_logs),
                    client.status_monitor_async(poll_interval=0.3) as monitor,
                ):
                    # Wait for beforeLease hook to complete while logs are streaming
                    # This allows hook output to be displayed in real-time
                    # Uses non-blocking polling instead of streaming for robustness
                    logger.info("Waiting for beforeLease hook to complete...")

                    # Wait for LEASE_READY or hook failure using background monitor
                    result = await monitor.wait_for_any_of(
                        [ExporterStatus.LEASE_READY, ExporterStatus.BEFORE_LEASE_HOOK_FAILED], timeout=300.0
                    )

                    if result == ExporterStatus.BEFORE_LEASE_HOOK_FAILED:  # pragma: no cover
                        reason = monitor.status_message or "beforeLease hook failed"
                        raise ExporterOfflineError(reason)
                    elif result is None:
                        if monitor.connection_lost:
                            raise ExporterUnreachableError(
                                f"Exporter {lease.exporter_name} was lost during the beforeLease hook"
                            )
                        else:  # pragma: no cover
                            reason = monitor.status_message or "Timeout waiting for beforeLease hook"
                            raise ExporterOfflineError(reason)

                    logger.debug("Exporter ready (status: %s), launching shell...", result)

                    if monitor.status_message and monitor.status_message.startswith(  # pragma: no cover
                        HOOK_WARNING_PREFIX
                    ):
                        warning_text = monitor.status_message[len(HOOK_WARNING_PREFIX) :]
                        click.echo(click.style(f"Warning: {warning_text}", fg="yellow", bold=True))

                    # Fetch motd now (after the beforeLease hook has run);
                    # skipped in command mode where it is never shown
                    motd = None
                    if not command:
                        try:
                            with anyio.fail_after(5):
                                motd = await fetch_motd(client)
                        except Exception:  # pragma: no cover  # noqa: BLE001
                            logger.debug("Failed to fetch motd, continuing without it")

                    # Run the shell command. The exit code is reported from
                    # inside the thread: run_sync is not cancellable, so if the
                    # enclosing task group is already unwinding, the await below
                    # raises instead of returning and the value would be lost.
                    def _run_and_record():
                        code = _run_shell_only(lease, config, command, path, motd, client)
                        on_shell_exit(code)
                        return code

                    exit_code = await anyio.to_thread.run_sync(_run_and_record)

                    # Shell has exited. For auto-created leases (release=True), call
                    # EndSession to trigger afterLease hook while keeping log stream
                    # and status monitor open. For pre-created leases (release=False),
                    # skip EndSession so the exporter stays in LEASE_READY and the
                    # user can reconnect later. A lease transferred away belongs to
                    # its new owner, so its afterLease hook is not ours to run.
                    if (
                        lease.release
                        and lease.name
                        and not lease.lease_ended
                        and not lease.lease_revoked
                        and not cancel_scope.cancel_called
                        and not monitor._get_status_unsupported
                    ):
                        # Quick probe to catch exporter restarts the slow-poll loop
                        # (5s interval in LEASE_READY) may not have detected yet.
                        if not monitor.connection_lost:
                            try:
                                probe_status = await _cancel_if_connection_lost(
                                    monitor, client.get_status_async()
                                )
                                if probe_status is None:
                                    logger.debug(
                                        "Connection probe timed out, marking connection as lost"
                                    )
                                    monitor._connection_lost = True
                                elif lease.lease_ended:
                                    logger.debug(
                                        "Lease ended during probe (status=%s), skipping afterLease hook",
                                        probe_status,
                                    )
                                    return exit_code
                                elif probe_status not in (  # pragma: no cover
                                    ExporterStatus.LEASE_READY,
                                    ExporterStatus.AFTER_LEASE_HOOK,
                                ):
                                    logger.debug(
                                        "Exporter in unexpected state (%s), skipping afterLease hook",
                                        probe_status,
                                    )
                                    monitor._connection_lost = True
                            except Exception:  # pragma: no cover  # noqa: BLE001
                                if lease.lease_ended:
                                    logger.debug("Lease ended during probe, skipping afterLease hook")
                                    return exit_code
                                logger.debug("Connection probe failed, marking connection as lost")
                                monitor._connection_lost = True

                        if monitor.connection_lost:
                            logger.debug("Connection already lost, skipping afterLease hook")
                        elif not await _still_owns_lease(lease):
                            logger.debug("Lease %s is no longer ours, skipping afterLease hook", lease.name)
                        else:
                            logger.info("Running afterLease hook (Ctrl+C to skip)...")
                            try:
                                # EndSession triggers the afterLease hook asynchronously
                                # Wrap in anyio timeout as safety net in case gRPC deadline
                                # doesn't fire on a broken channel (e.g. lease timeout)
                                success = False
                                with anyio.move_on_after(10):
                                    success = await client.end_session_async()
                                if success:
                                    # Wait for hook to complete using background monitor
                                    # This allows afterLease logs to be displayed in real-time
                                    result = await monitor.wait_for_any_of(
                                        [ExporterStatus.AVAILABLE, ExporterStatus.AFTER_LEASE_HOOK_FAILED],
                                        timeout=300.0,
                                    )
                                    if result == ExporterStatus.AVAILABLE:
                                        if monitor.status_message and monitor.status_message.startswith(
                                            HOOK_WARNING_PREFIX  # pragma: no cover
                                        ):
                                            warning_text = monitor.status_message[len(HOOK_WARNING_PREFIX) :]
                                            click.echo(
                                                click.style(f"Warning: {warning_text}", fg="yellow", bold=True)
                                            )
                                        logger.info("afterLease hook completed")
                                    elif result == ExporterStatus.AFTER_LEASE_HOOK_FAILED:  # pragma: no cover
                                        reason = monitor.status_message or "afterLease hook failed"
                                        raise ExporterOfflineError(reason)
                                    elif monitor.connection_lost:  # pragma: no cover
                                        # If connection lost during afterLease hook lifecycle
                                        # (running or failed), the exporter shut down
                                        if monitor.current_status in (
                                            ExporterStatus.AFTER_LEASE_HOOK,
                                            ExporterStatus.AFTER_LEASE_HOOK_FAILED,
                                        ):
                                            reason = (
                                                monitor.status_message
                                                or "afterLease hook failed (connection lost)"
                                            )
                                            raise ExporterOfflineError(reason)
                                        # Connection lost but hook wasn't running. This is expected when
                                        # the lease times out - exporter handles its own cleanup.
                                        logger.info("Connection lost, skipping afterLease hook wait")
                                    elif result is None:  # pragma: no cover
                                        logger.warning("Timeout waiting for afterLease hook to complete")
                                else:  # pragma: no cover
                                    logger.debug("EndSession not implemented, skipping hook wait")
                            except ExporterOfflineError:  # pragma: no cover
                                raise
                            except Exception as e:  # pragma: no cover  # noqa: BLE001
                                logger.warning("Error during afterLease hook: %s", e)

                    return exit_code


async def _shell_with_signal_handling(  # noqa: C901
    config, selector, exporter_name, lease_name, duration, exporter_logs, command, acquisition_timeout,
    retry_timeout=None, dial_timeout=None, allow_disabled=False,
):
    """Handle lease acquisition and shell execution with signal handling."""
    exit_code = None
    cancelled_exc_class = get_cancelled_exc_class()
    lease_used = None
    token_state = {"expired_unrecovered": False}

    # Check token before starting
    token = getattr(config, "token", None)
    if token:
        remaining = get_token_remaining_seconds(token)
        if remaining is not None and remaining <= 0:
            err = ConnectionError("token is expired")
            err.set_config(config)
            raise err

    telemetry = None
    async with create_task_group() as tg:
        tg.start_soon(signal_handler, tg.cancel_scope)

        telemetry = await attach_client_telemetry(config)
        if telemetry is not None:
            # Dial, including tls.insecure certificate discovery, runs here so a
            # down telemetry service cannot block or fail lease startup.
            tg.start_soon(telemetry.run)

        try:
            try:
                async with anyio.from_thread.BlockingPortal() as portal:
                    connect_deadline = None
                    while True:
                        async with config.lease_async(
                            selector, exporter_name, lease_name, duration, portal, acquisition_timeout,
                            retry_timeout=retry_timeout, dial_timeout=dial_timeout,
                            allow_disabled=allow_disabled,
                        ) as lease:
                            lease_used = lease

                            # Start token monitoring only once we're in the shell
                            tg.start_soon(_monitor_token_expiry, config, lease, tg.cancel_scope, token_state)
                            # Shared clients cooperatively exit if their access is revoked
                            tg.start_soon(_monitor_shared_access, lease, tg.cancel_scope)

                            unreachable = None
                            try:
                                exit_code = await _run_shell_with_lease_async(
                                    lease, exporter_logs, config, command, tg.cancel_scope
                                )
                            except BaseExceptionGroup as eg:
                                # SIGINT cancels in-flight Dial, which is mapped to
                                # ExporterUnreachableError. If we extract only that
                                # error we swallow CancelledError and reacquire.
                                if find_exception_in_group(eg, cancelled_exc_class):
                                    exit_code = 2
                                    break
                                unreachable = find_exception_in_group(eg, ExporterUnreachableError)
                                if unreachable is None:
                                    raise
                            except ExporterUnreachableError as exc:
                                unreachable = exc
                            if unreachable is not None:
                                if tg.cancel_scope.cancel_called:
                                    exit_code = 2
                                    break
                                if lease.lease_ended or await _lease_has_ended(lease):
                                    break  # lease expired naturally, do not retry
                                if lease.lease_transferred:
                                    raise ExporterOfflineError(
                                        "Lease has been transferred to another client. "
                                        "Session is no longer valid."
                                    ) from unreachable
                                if connect_deadline is None:
                                    connect_deadline = time.monotonic() + lease.retry_timeout
                                if time.monotonic() >= connect_deadline:
                                    raise ExporterUnreachableError(
                                        f"Exporter {lease.exporter_name} unreachable after "
                                        f"{lease.retry_timeout:.0f}s of retrying"
                                    ) from unreachable
                                logger.warning(
                                    "Exporter %s is unreachable, releasing lease and retrying...",
                                    lease.exporter_name,
                                )
                                logger.debug("Unreachable cause: %s", unreachable)
                                continue  # lease released by __aexit__, loop re-acquires
                            if lease.release and lease.name and token_state["expired_unrecovered"]:
                                _warn_about_expired_token(lease.name, selector)
                            break
            except BaseExceptionGroup as eg:
                if find_exception_in_group(eg, cancelled_exc_class):
                    token = getattr(config, "token", None)
                    if lease_used and token:
                        remaining = get_token_remaining_seconds(token)
                        if remaining is not None and remaining <= 0:
                            _warn_about_expired_token(lease_used.name, selector)
                    exit_code = 2
                else:
                    for exc in eg.exceptions:
                        if isinstance(exc, TimeoutError):
                            raise exc from None
                    unreachable_exc = find_exception_in_group(eg, ExporterUnreachableError)
                    if unreachable_exc:
                        raise unreachable_exc from None
                    offline_exc = find_exception_in_group(eg, ExporterOfflineError)
                    if offline_exc:
                        raise offline_exc from None
                    lease_exc = find_exception_in_group(eg, LeaseError)
                    if lease_exc:
                        raise lease_exc from None
                    if lease_used is not None:
                        if lease_used.lease_ended:
                            # Lease expired naturally (e.g. during beforeLease hook)
                            # - exit gracefully instead of showing a scary error
                            pass
                        elif lease_used.lease_transferred:
                            raise ExporterOfflineError(
                                "Lease has been transferred to another client. Session is no longer valid."
                            ) from None
                        else:
                            raise ExporterOfflineError("Connection to exporter lost") from None
                    else:
                        raise
            except cancelled_exc_class:
                # Check if cancellation was due to token expiry
                token = getattr(config, "token", None)
                if lease_used and token:
                    remaining = get_token_remaining_seconds(token)
                    if remaining is not None and remaining <= 0:
                        _warn_about_expired_token(lease_used.name, selector)
                exit_code = 2
        finally:
            if not tg.cancel_scope.cancel_called:
                tg.cancel_scope.cancel()
            # Close even when the task group is failing. Shield the flush so a
            # cancellation that caused the exit cannot skip it, and keep it
            # inside the handler's own shutdown budget.
            if telemetry is not None:
                with anyio.CancelScope(shield=True):
                    await telemetry.aclose()

    if exit_code is None:
        click.echo(click.style("Warning: the lease ended before the command ran", fg="yellow", bold=True), err=True)
        return 1
    return exit_code


def _report_failed_forwards(lease, fresh, reported: set[str]) -> None:
    """Tell the user one time about each forward that fails while the shell is open."""
    failed_forwards = getattr(fresh, "failed_forwards", None)
    failed = {status.name: status for status in (failed_forwards() if callable(failed_forwards) else [])}
    # A forward that recovers and fails again is reported again.
    reported &= set(failed)
    for name, status in failed.items():
        if name in reported:
            continue
        reported.add(name)
        click.echo(
            click.style(
                f"\nLease {lease.name}: {status.describe_failure()}. The members stay usable. "
                "Run 'j-forward status' for the state of the forwards.",
                fg="yellow",
                bold=True,
            )
        )


async def _monitor_lost_members(lease, cancel_scope) -> None:
    """Tell the user when a member of the lease loses its exporter, or a forward fails.

    The lease keeps its other members (DD-8), so the session goes on. A role
    that was lost before the attach is in the list of roles at the start,
    and so is a forward that failed before the shell started.
    """
    reported: set[str] = set(lease.lost)
    reported_forwards: set[str] = set(getattr(lease, "failed_forwards", None) or {})
    while not cancel_scope.cancel_called:
        try:
            fresh = await lease.get()
        except Exception:
            logger.debug("lost-member monitor: could not refresh lease %s", lease.name, exc_info=True)
            await anyio.sleep(_SHARED_ACCESS_POLL_SECONDS)
            continue
        if fresh.effective_end_time is not None:
            return
        for status in fresh.lost_members():
            lease.lost[status.name] = status.describe_loss()
            if status.name not in reported:
                reported.add(status.name)
                click.echo(
                    click.style(
                        f"\nLease {lease.name}: {status.describe_loss()}. The other members stay usable.",
                        fg="yellow",
                        bold=True,
                    )
                )
        _report_failed_forwards(lease, fresh, reported_forwards)
        await anyio.sleep(_SHARED_ACCESS_POLL_SECONDS)


def _forwards_environment(lease) -> list[dict]:
    """What JMP_LEASE_FORWARDS says: the endpoints and the state of each forward when the shell starts.

    An endpoint has the direction of its port when the exporter of the role
    reports it. `j-forward status` and `env_members()` read the current
    state from the lease; this is what they show when they cannot.
    """
    forwards = getattr(lease, "lease_forwards", None) or []
    if not forwards:
        return []
    statuses = getattr(lease, "forward_statuses", None) or {}
    directions = lease.port_directions()
    described = []
    for forward in forwards:
        endpoints = []
        for endpoint in forward.endpoints:
            entry = {"member": endpoint.member_name, "port": endpoint.port_name}
            direction = directions.get((endpoint.member_name, endpoint.port_name))
            if direction:
                entry["direction"] = direction
            endpoints.append(entry)
        status = statuses.get(forward.name)
        entry = {
            "name": forward.name,
            "endpoints": endpoints,
            "state": status.state if status is not None else "Pending",
            "message": status.message if status is not None else None,
        }
        # The state of each end, when the controller gives it.
        ends = getattr(status, "ends", None) or []
        if ends:
            entry["ends"] = [{"member": end.member_name, "state": end.state, "message": end.message} for end in ends]
        described.append(entry)
    return described


def _members_shell_env(config, forwards: list[dict]) -> dict[str, str | None]:
    """The variables that only the shell of a lease with members gets. None removes one that an outer shell set.

    JMP_LEASE_FORWARDS has the forwards. JMP_CLIENT_CONFIG has the path of
    the client config of this shell, so `j-forward status`, `env_members()`
    and `jmp` in the shell read the lease with the same client. It is a path,
    never a credential. A config that is not from a file comes from the JMP_*
    variables, which the shell inherits.
    """
    path = getattr(config, "path", None)
    return {
        JMP_LEASE_FORWARDS: json.dumps(forwards) if forwards else None,
        JMP_CLIENT_CONFIG: str(Path(path).absolute()) if path else None,
    }


def _forward_line(entry: dict) -> str:
    forward = LeaseForward(
        name=entry["name"],
        endpoints=[ForwardEndpoint(member_name=e["member"], port_name=e["port"]) for e in entry["endpoints"]],
    )
    directions = {(e["member"], e["port"]): e["direction"] for e in entry["endpoints"] if e.get("direction")}
    text = f"  forward {forward.name}: {forward.describe(directions)} ({entry['state']})"
    if entry["state"] in ("Failed", "Disabled"):
        if entry.get("message"):
            text += f": {entry['message']}"
        return click.style(text, fg="yellow")
    return text


def _warn_about_failed_forwards(forwards: list[dict]) -> None:
    """A lease with a Failed forward is not Ready. The shell opens, and says why (JEP-0016)."""
    for entry in forwards:
        if entry["state"] != "Failed":
            continue
        cause = f": {entry['message']}" if entry.get("message") else ""
        click.echo(
            click.style("Warning: ", fg="yellow", bold=True)
            + f"forward '{entry['name']}' failed{cause}. The members stay usable. "
            "Run 'j-forward status' for the state of the forwards.",
            err=True,
        )


def _members_environment(lease, paths: dict[str, str | None]) -> dict[str, dict | None]:
    """What JMP_LEASE_MEMBERS says: the exporter, its labels and the local socket of each role.

    A role that lost its exporter has no socket, and `lost` with the reason:
    `j ROLE` and `env_members()` then name the role and the reason.
    """
    members: dict[str, dict | None] = {}
    for role, path in paths.items():
        if path is None:
            lost = lease.lost_member(role)
            members[role] = (
                {
                    "exporter": lost.exporter,
                    "labels": dict(lease.member_labels.get(role, {})),
                    "socket": None,
                    "lost": {"reason": lost.reason or "Lost", "message": lost.message or ""},
                }
                if lost is not None
                else None
            )
            continue
        members[role] = {
            "exporter": lease.member_exporter(role),
            "labels": dict(lease.member_labels.get(role, {})),
            "socket": path,
        }
    return members


async def _run_members_shell_session(lease, exporter_logs, config, command) -> int:
    """Serve each member of the lease on its own socket and run the shell.

    The lease is Ready, so the beforeLease hook of each member is complete
    (DD-16) and there is no hook to wait for here. A degraded lease that the
    shell attached to is not Ready: its bound roles are served as they are.
    The exporters run their afterLease hooks when the lease ends; this
    session does not wait for them.
    """
    async with lease.serve_unix_async() as paths, lease.monitor_async():
        with ExitStack() as stack:
            async with AsyncExitStack() as logs:
                if exporter_logs:
                    for role, path in paths.items():
                        if path is None:
                            continue
                        client = await logs.enter_async_context(
                            client_from_path(path, lease.portal, stack, allow=lease.allow, unsafe=lease.unsafe)
                        )
                        # The role says which exporter a line comes from.
                        await logs.enter_async_context(client.log_stream_async(show_all_logs=True, prefix=role))
                return await _launch_members_shell(lease, config, command, paths)


def _member_line(role: str, entry: dict | None) -> str:
    if entry is None:
        return f"  {role}: (no exporter)"
    lost = entry.get("lost")
    if lost is None:
        return f"  {role}: {entry['exporter']}"
    text = f"  {role}: lost ({lost['reason']})"
    if entry.get("exporter"):
        text += f", was {entry['exporter']}"
    if lost.get("message"):
        text += f": {lost['message']}"
    return click.style(text, fg="yellow")


async def _launch_members_shell(lease, config, command, paths) -> int:
    members = _members_environment(lease, paths)
    forwards = _forwards_environment(lease)
    if not command:
        for role, entry in members.items():
            click.echo(_member_line(role, entry), err=True)
        for forward in forwards:
            click.echo(_forward_line(forward), err=True)
    _warn_about_failed_forwards(forwards)
    return await anyio.to_thread.run_sync(
        lambda: launch_members_shell(
            members,
            lease.name,
            config.drivers.allow,
            config.drivers.unsafe,
            config.shell.use_profiles,
            command=command,
            lease=lease,
            extra_env=_members_shell_env(config, forwards),
        )
    )


async def _members_shell_with_signal_handling(
    config,
    request: MemberRequest | None,
    lease_name,
    duration,
    exporter_logs,
    command,
    acquisition_timeout,
    retry_timeout=None,
    dial_timeout=None,
):
    """Acquire or attach to a lease with members and run the shell, with signal handling.

    Ctrl+C at any point releases a lease that this command created. An
    exporter that cannot be reached ends the command: the lease is not
    requested again, because its other members are bound.
    """
    exit_code = 0
    cancelled_exc_class = get_cancelled_exc_class()
    token_state = {"expired_unrecovered": False}

    token = getattr(config, "token", None)
    if token:
        remaining = get_token_remaining_seconds(token)
        if remaining is not None and remaining <= 0:
            err = ConnectionError("token is expired")
            err.set_config(config)
            raise err

    async with create_task_group() as tg:
        tg.start_soon(signal_handler, tg.cancel_scope)
        try:
            async with anyio.from_thread.BlockingPortal() as portal, config.lease_members_async(
                portal=portal,
                lease_name=lease_name,
                duration=duration,
                acquisition_timeout=acquisition_timeout,
                retry_timeout=retry_timeout,
                dial_timeout=dial_timeout,
                # A failed forward does not stop the shell: the user can examine the members (DD-7).
                tolerate_failed_forwards=True,
                **(request.create_kwargs() if request is not None else {}),
            ) as lease:
                tg.start_soon(_monitor_token_expiry, config, lease, tg.cancel_scope, token_state)
                tg.start_soon(_monitor_shared_access, lease, tg.cancel_scope)
                tg.start_soon(_monitor_lost_members, lease, tg.cancel_scope)
                exit_code = await _run_members_shell_session(lease, exporter_logs, config, command)
                if lease.release and lease.name and token_state["expired_unrecovered"]:
                    _warn_about_expired_token(lease.name, None)
        except BaseExceptionGroup as eg:
            if find_exception_in_group(eg, cancelled_exc_class):
                exit_code = 2
            else:
                for exc_type in (TimeoutError, LeaseError, ExporterUnreachableError, ExporterOfflineError):
                    if found := find_exception_in_group(eg, exc_type):
                        raise found from None
                raise
        except cancelled_exc_class:
            exit_code = 2
        finally:
            if not tg.cancel_scope.cancel_called:
                tg.cancel_scope.cancel()

    return exit_code


def _is_member_form_lease(config, lease_name: str) -> bool:
    """Whether an existing lease has members, so the shell serves one socket for each role.

    Any failure to read the lease answers no: the usual path then reports it.
    """
    try:
        existing = config.get_lease(name=lease_name)
    except Exception:
        logger.debug("Could not read lease %s before attaching", lease_name, exc_info=True)
        return False
    members = getattr(existing, "members", None)
    return isinstance(members, list) and bool(members)


def _format_lease_display(lease, viewer: str | None = None) -> str:
    parts = []
    if viewer and viewer != lease.client and lease.is_accessible_by(viewer):
        parts.append(f"shared by {lease.client}")
    if lease.members:
        if lease.template:
            parts.append(f"template={lease.template.template}")
        exporters = lease.member_exporters()
        parts.append("members=" + ",".join(f"{role}={exporters[role] or '-'}" for role in exporters))
    if lease.exporter:
        parts.append(f"exporter={lease.exporter}")
    if lease.selector:
        parts.append(f"selector={lease.selector}")
    if lease.effective_end_time:
        parts.append(f"expires {lease.effective_end_time.strftime('%Y-%m-%d %H:%M')}")
    elif lease.effective_begin_time and lease.duration:
        end = lease.effective_begin_time + lease.duration
        parts.append(f"expires {end.strftime('%Y-%m-%d %H:%M')}")
    return ", ".join(parts) if parts else ""


async def _resolve_lease_from_active_async(config) -> str:
    lease_list = await config.list_leases(only_active=True)
    client_name = config.metadata.name
    leases = [lease for lease in lease_list.leases if lease.is_accessible_by(client_name)]

    if not leases:
        raise click.UsageError(
            "no active leases found. Use --selector/-l or --name/-n to create one, "
            "or create a lease with 'jmp create lease'."
        )

    if len(leases) == 1:
        return leases[0].name

    if sys.stdin.isatty():
        click.echo("Multiple active leases found:\n")
        for i, lease in enumerate(leases, 1):
            info = _format_lease_display(lease, viewer=client_name)
            click.echo(f"  {i}) {lease.name}")
            if info:
                click.echo(f"     {info}")
        click.echo()
        chosen = click.prompt(
            f"Select a lease [1-{len(leases)}]",
            type=click.IntRange(1, len(leases)),
        )
        return leases[chosen - 1].name

    lease_summaries = []
    for lease in leases:
        info = _format_lease_display(lease, viewer=client_name)
        summary = f"{lease.name} ({info})" if info else lease.name
        lease_summaries.append(summary)
    raise click.UsageError(
        "multiple active leases found:\n  "
        + "\n  ".join(lease_summaries)
        + "\nUse --lease to specify one, or run interactively to select."
    )


async def _shell_direct_async(
    tls_grpc_address: str,
    tls_grpc_insecure: bool,
    exporter_logs: bool,
    command: tuple,
    passphrase: str | None = None,
):
    """Run shell with direct connection to exporter (no controller)."""
    exit_code = 0
    cancelled_exc_class = get_cancelled_exc_class()

    async with anyio.from_thread.BlockingPortal() as portal:
        lease = DirectLease(
            address=tls_grpc_address,
            portal=portal,
            allow=[],
            unsafe=True,
            tls_config=TLSConfigV1Alpha1(),
            grpc_options={},
            insecure=tls_grpc_insecure,
            passphrase=passphrase,
        )
        # Minimal config for _run_shell_with_lease_async (allow/unsafe/use_profiles)
        config = SimpleNamespace(
            drivers=SimpleNamespace(allow=lease.allow, unsafe=lease.unsafe),
            shell=SimpleNamespace(use_profiles=False),
        )

        async with create_task_group() as tg:
            tg.start_soon(signal_handler, tg.cancel_scope)
            try:
                exit_code = await _run_shell_with_lease_async(lease, exporter_logs, config, command, tg.cancel_scope)
            except grpc.aio.AioRpcError as e:
                if e.code() == grpc.StatusCode.UNAUTHENTICATED:
                    raise click.ClickException("Authentication failed: invalid or missing passphrase") from None
                raise
            except cancelled_exc_class:
                exit_code = 2
            finally:
                if not tg.cancel_scope.cancel_called:
                    tg.cancel_scope.cancel()

    return exit_code


def _members_shell(
    config, request, lease_name, duration, exporter_logs, command, acquisition_timeout, retry_timeout, dial_timeout
) -> int:
    if request is not None and request.template is not None:
        template = config.get_lease_template(request.template)
        request.check_template(template)
        # --duration has a default here. Without the option, the default of the template applies.
        ctx = click.get_current_context(silent=True)
        explicit = ctx is not None and ctx.get_parameter_source("duration") in (
            click.core.ParameterSource.COMMANDLINE,
            click.core.ParameterSource.ENVIRONMENT,
        )
        if not explicit and template.default_duration is not None:
            duration = None
    return anyio.run(
        _members_shell_with_signal_handling,
        config,
        request,
        lease_name,
        duration,
        exporter_logs,
        command,
        acquisition_timeout,
        retry_timeout,
        dial_timeout,
    )


@click.command("shell", cls=RSTStrippingCommand)
@opt_config(allow_missing=True)
@click.argument("command", nargs=-1)
# client specific
# TODO: warn if these are specified with exporter config
@click.option(
    "--lease",
    "lease_name",
    help="Use an existing lease by ID instead of acquiring one. "
    "Required to enter a lease shared with you by another client when you hold more than one active lease.",
)
@opt_selector
@opt_exporter_name
@opt_members
@opt_duration_partial(default=timedelta(minutes=30), show_default="00:30:00")
@click.option("--exporter-logs", is_flag=True, help="Enable exporter log streaming")
@opt_allow_disabled
@opt_acquisition_timeout()
@opt_retry_timeout()
@opt_dial_timeout()
# direct connection (no controller)
@click.option(
    "--tls-grpc",
    "tls_grpc_address",
    metavar="HOST:PORT",
    help="Connect directly to an exporter at this address (no controller). E.g. exporter.host.name:1234.",
)
@click.option(
    "--tls-grpc-insecure",
    "tls_grpc_insecure",
    is_flag=True,
    help="With --tls-grpc, connect without TLS (insecure, for development only).",
)
@click.option(
    "--passphrase",
    "passphrase",
    default=None,
    help="Passphrase for authenticating with a standalone exporter (--tls-grpc).",
)
# end client specific
@handle_exceptions_with_reauthentication(relogin_client)
def shell(
    config,
    command: tuple[str, ...],
    lease_name,
    selector,
    exporter_name,
    duration,
    exporter_logs,
    allow_disabled,
    acquisition_timeout,
    retry_timeout,
    dial_timeout,
    tls_grpc_address,
    tls_grpc_insecure,
    passphrase,
    lease_template=None,
    without=(),
    member_entries=(),
    same_label_entries=(),
    forward_entries=(),
):
    """
    Spawns a shell (or custom command) connecting to a local or remote exporter

    COMMAND is the custom command to run instead of shell.

    Example:

    .. code-block:: bash

        $ jmp shell --exporter foo -- python bar.py
        $ jmp shell --tls-grpc exporter.host.name:1234

    With a lease template (-t), or with --member, the lease has one exporter
    for each role, and each role is a top-level name of the j command:

    .. code-block:: bash

        $ jmp shell -t ivi --without phone
        $$ j headunit power on

    A forward connects a port on one member to a port on a different member.
    A template has its own forwards; --forward adds one to a request with
    --member. In the shell, ``j-forward status`` shows the forwards:

    .. code-block:: bash

        $ jmp shell --member peer=device-type=bt-peer --member headunit=device-type=aaos-headunit \\
            --forward bt=headunit.rootcanal,peer.controller
        $$ j-forward status
    """

    request = parse_member_request(
        lease_template=lease_template,
        without=without,
        member_entries=member_entries,
        same_label_entries=same_label_entries,
        selector=selector,
        exporter_name=exporter_name,
        allow_disabled=allow_disabled,
        forward_entries=forward_entries,
    )
    if request is not None and tls_grpc_address is not None:
        raise click.UsageError("--lease-template/-t and --member cannot be used with --tls-grpc")

    if tls_grpc_address is not None:
        exit_code = anyio.run(
            _shell_direct_async,
            tls_grpc_address,
            tls_grpc_insecure,
            exporter_logs,
            command,
            passphrase,
        )
        sys.exit(exit_code)

    if config is None or isinstance(config, tuple):
        raise click.UsageError(
            "Specify one of: --client / --client-config, --exporter / --exporter-config, or --tls-grpc HOST:PORT"
        )

    match config:
        case ClientConfigV1Alpha1():
            if request is not None:
                if lease_name:
                    raise click.UsageError("--lease attaches to a lease that exists: it cannot be used with "
                                           "--lease-template/-t or --member")
                sys.exit(_members_shell(config, request, None, duration, exporter_logs, command,
                                        acquisition_timeout, retry_timeout, dial_timeout))
            has_existing_lease = bool(lease_name or os.environ.get(JMP_LEASE))
            if not selector and not exporter_name and not has_existing_lease:
                lease_name = anyio.run(_resolve_lease_from_active_async, config)
            existing_name = lease_name or os.environ.get(JMP_LEASE)
            if not selector and not exporter_name and existing_name and _is_member_form_lease(config, existing_name):
                sys.exit(_members_shell(config, None, existing_name, None, exporter_logs, command,
                                        acquisition_timeout, retry_timeout, dial_timeout))
            exit_code = anyio.run(
                _shell_with_signal_handling,
                config,
                selector,
                exporter_name,
                lease_name,
                duration,
                exporter_logs,
                command,
                acquisition_timeout,
                retry_timeout,
                dial_timeout,
                allow_disabled,
            )
            sys.exit(exit_code)

        case ExporterConfigV1Alpha1():
            # Only bash without profiles registers completion; nothing else needs the client
            with config.serve_unix() as path, _local_client(path, connect=not command and shell_is_bash()) as client:
                # SAFETY: the exporter config is local thus considered trusted
                exit_code = launch_shell(
                    path,
                    "local",
                    allow=[],
                    unsafe=True,
                    use_profiles=False,
                    command=command,
                    motd=config.motd,
                    client=client,
                )
            # Exit once the serve context has torn down.
            sys.exit(exit_code)
