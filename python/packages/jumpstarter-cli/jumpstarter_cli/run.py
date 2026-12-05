import logging
import multiprocessing.connection
import os
import signal
import sys
import threading
import time

import anyio
import click
import grpc
from anyio import create_task_group, open_signal_receiver
from jumpstarter_cli_common.config import opt_config
from jumpstarter_cli_common.exceptions import handle_exceptions

from jumpstarter.metrics import start_metrics_server

logger = logging.getLogger(__name__)

# Phase 2 interim: always expose local HTTP /metrics on ephemeral loopback.
# Phase 3 replaces this with Telemetry reverse-scrape (unix/memory or in-process);
# bind address is intentionally not a user-facing CLI option.
_METRICS_BIND_ADDRESS = ":0"


def _parse_listener_bind(value: str) -> tuple[str, int]:
    """Parse '[host:]port' into (host, port). Default host is 0.0.0.0."""
    if ":" in value:
        host, port_str = value.rsplit(":", 1)
        host = host.strip() or "0.0.0.0"
    else:
        host = "0.0.0.0"
        port_str = value
    try:
        port = int(port_str, 10)
    except ValueError:
        raise click.BadParameter(
            f"port must be an integer, got '{port_str}'", param_hint="'--tls-grpc-listener'"
        ) from None
    if not (1 <= port <= 65535):
        raise click.BadParameter(f"port must be between 1 and 65535, got {port}", param_hint="'--tls-grpc-listener'")
    return host, port


def _tls_server_credentials(cert_path: str, key_path: str) -> grpc.ServerCredentials:
    """Build gRPC server credentials from PEM cert and key files."""
    with open(cert_path, "rb") as f:
        cert_chain = f.read()
    with open(key_path, "rb") as f:
        private_key = f.read()
    return grpc.ssl_server_credentials(((private_key, cert_chain),))


def _handle_exporter_exceptions(excgroup):
    """Handle exceptions from exporter serving."""
    from jumpstarter_cli_common.exceptions import leaf_exceptions
    for exc in leaf_exceptions(excgroup):
        if not isinstance(exc, anyio.get_cancelled_exc_class()):
            click.echo(
                f"Exception while serving on the exporter: {type(exc).__name__}: {exc}",
                err=True,
            )


def _reap_zombie_processes(capture_child=None):
    """Reap zombie processes when running as PID 1."""
    try:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break # No more children
                if capture_child and pid == capture_child['pid']:
                    capture_child['status'] = status
                logger.debug(f"PARENT: Reaped zombie process {pid} with status {status}")
            except ChildProcessError:
                break # No more children
    except Exception as e:  # pragma: no cover  # noqa: BLE001
        logger.warning(f"PARENT: Error during zombie reaping: {e}")


def _handle_child(  # noqa: C901
    config,
    parsed_bind=None,
    tls_insecure=False,
    tls_cert=None,
    tls_key=None,
    passphrase=None,
    token_rotated_callback=None,
):
    """Handle child process with graceful shutdown."""
    async def serve_with_graceful_shutdown():  # noqa: C901
        received_signal = 0
        signal_handled = False
        exporter = None

        async def signal_handler():
            nonlocal received_signal, signal_handled

            with open_signal_receiver(signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT) as signals:
                async for sig in signals:
                    if signal_handled:
                        continue  # Ignore duplicate signals
                    received_signal = sig
                    logger.info("CHILD: Received %d (%s)", received_signal, signal.Signals(received_signal).name)

                    if exporter:
                        # Terminate exporter. SIGHUP waits until current lease is let go. Later SIGTERM still overrides
                        if received_signal != signal.SIGHUP:
                            signal_handled = True
                        exporter.stop(wait_for_lease_exit=received_signal == signal.SIGHUP, should_unregister=True)

                # Start signal handler first, then create exporter
        async with create_task_group() as signal_tg:

            # Start signal handler immediately
            signal_tg.start_soon(signal_handler)

            listen_addr, shutdown_metrics = start_metrics_server(_METRICS_BIND_ADDRESS)
            logger.info("Serving metrics server at http://%s/metrics", listen_addr)

            try:
                if parsed_bind is not None:
                    host, port = parsed_bind
                    tls_credentials = None
                    if tls_insecure:
                        if passphrase:
                            click.echo(
                                "WARNING: --passphrase has no effect without TLS; "
                                "the passphrase will be transmitted in plaintext",
                                err=True,
                            )
                    elif tls_cert and tls_key:
                        tls_credentials = _tls_server_credentials(tls_cert, tls_key)

                    interceptors = None
                    if passphrase:
                        from jumpstarter.exporter.auth import PassphraseInterceptor
                        interceptors = [PassphraseInterceptor(passphrase)]

                    exporter_exit_code = None
                    async with config.create_exporter(standalone=True) as exporter:
                        try:
                            await exporter.serve_standalone_tcp(
                                host, port,
                                tls_credentials=tls_credentials,
                                interceptors=interceptors,
                            )
                        except* Exception as excgroup:  # noqa: BLE001
                            _handle_exporter_exceptions(excgroup)
                        exporter_exit_code = exporter.exit_code
                else:
                    # Create exporter and run it (controller mode)
                    exporter_exit_code = None
                    async with config.create_exporter(on_token_rotated=token_rotated_callback) as exporter:
                        try:
                            await exporter.serve()
                        except* Exception as excgroup:  # noqa: BLE001
                            _handle_exporter_exceptions(excgroup)

                        # Check if exporter set an exit code (e.g., from hook failure with on_failure='exit')
                        exporter_exit_code = exporter.exit_code
            finally:
                if shutdown_metrics is not None:
                    shutdown_metrics()

            # Cancel the signal handler after exporter completes
            signal_tg.cancel_scope.cancel()

        # Return exit code in priority order:
        # 1. Signal number if received (for signal-based termination)
        # 2. Exporter's exit code if set (hook or controller stream failure)
        # 3. 0 for immediate restart (normal exit without signal or explicit exit code)
        if received_signal:
            return 128 + received_signal
        elif exporter_exit_code is not None:
            return exporter_exit_code
        else:
            return 0

    sys.exit(anyio.run(serve_with_graceful_shutdown))


def _wait_for_child(pid, child_info):
    """Wait for child process, get status from signal handler if reaped."""
    try:
        _, status = os.waitpid(pid, 0)
    except ChildProcessError:
        status = child_info['status']
    return status


def _handle_parent(pid):
    """Handle parent process waiting for child and signal forwarding."""
    child_info = {'pid': pid, 'status': None}

    def parent_signal_handler(signum, _):
        if signum == signal.SIGCHLD and os.getpid() == 1:
            _reap_zombie_processes(capture_child=child_info) # capture our own direct child if reaped
        elif signum != signal.SIGCHLD:
            logger.info("PARENT: Got %d (%s), forwarding to child PG %d", signum, signal.Signals(signum).name, pid)
            if pid > 0:
                try:
                    os.killpg(pid, signum)
                except (ProcessLookupError, OSError):
                    pass

    # Set up signal handlers after fork
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGCHLD):
        signal.signal(sig, parent_signal_handler)

    status = _wait_for_child(pid, child_info)
    if status is None:
        return None

    if os.WIFEXITED(status):
        child_exit_code = os.WEXITSTATUS(status)
        if child_exit_code == 0:
            return None  # restart child (unexpected exit/exception)
        else:
            # Child already encodes signals as 128+N; pass through directly
            return child_exit_code
    else:
        # Child killed by unhandled signal - terminate
        child_exit_signal = os.WTERMSIG(status) if os.WIFSIGNALED(status) else 0
        click.echo(f"Child killed by unhandled signal: {child_exit_signal}", err=True)
        return 128 + child_exit_signal


def _handle_parent_with_token_updates(pid, config, token_reader):
    stop_reader, stop_writer = multiprocessing.Pipe(duplex=False)

    def receive_tokens():
        # Tokens already in the pipe are read before the stop signal ends the loop,
        # which also covers a writer inherited by a grandchild that outlives the child.
        while token_reader in multiprocessing.connection.wait([token_reader, stop_reader]):
            try:
                config.token = token_reader.recv()
            except EOFError:
                return

    # Drain while the child runs so repeated rotations cannot fill the pipe.
    receiver = threading.Thread(target=receive_tokens)
    receiver.start()
    try:
        return _handle_parent(pid)
    finally:
        stop_writer.close()
        receiver.join()
        stop_reader.close()
        token_reader.close()


def _forked_child_on_macos():
    """Keeps the forked child off what macOS does not let a forked process use.

    The exporter serves in a child that is forked and not exec'd. On macOS a process like that may not use
    the frameworks that talk to system services. urllib asks one of them (SystemConfiguration) for the
    system's proxies when the environment names none, and the child is killed in it: an exporter does that
    as soon as a driver reads a resource a client gave by URL, a disk image to flash for one. The child
    takes its proxies from the environment only.

    (Its DNS is the other thing: see GRPC_DNS_RESOLVER in the package's __init__.)
    """
    if sys.platform != "darwin":
        return
    import urllib.request

    # (these two exist on macOS only: urllib looks them up by name at each call)
    setattr(urllib.request, "getproxies_macosx_sysconf", dict)  # noqa: B010
    setattr(urllib.request, "proxy_bypass_macosx_sysconf", lambda host, proxy_settings=None: False)  # noqa: B010


#: On macOS the exporter child is spawned (a fresh interpreter) and not forked. A child forked from a multithreaded
#: process may not initialize an Objective-C class there, and the runtime kills it when it tries: a driver that uses a
#: system framework (VideoToolbox to encode a display, for one) takes the exporter down on its first call, with
#: "+[NSNumber initialize] may have been in progress in another thread when fork() was called". A spawned child has
#: none of fork's limits. Elsewhere the child is forked, as it always was.
SPAWN_CHILD = sys.platform == "darwin"


def _spawned_child(target, args, token_writer):
    """The spawned child's entry: what the forked child does after fork()."""
    os.setsid()  # Become group leader so all spawned subprocesses are reached by parent's signals
    target(*args, token_rotated_callback=token_writer.send)
    sys.exit(1)  # should never happen


def _spawn_child(args, token_writer, target=None):
    """Start the exporter child in a fresh interpreter; return its pid, which the parent waits for as a forked one."""
    process = multiprocessing.get_context("spawn").Process(
        target=_spawned_child,
        args=(target or _handle_child, args, token_writer),
        name="jmp-run-exporter",
    )
    process.start()
    return process.pid


def _serve_with_exc_handling(
    config,
    parsed_bind=None,
    tls_insecure=False,
    tls_cert=None,
    tls_key=None,
    passphrase=None,
):
    max_rapid_failures = config.failure_detection.max_rapid_failures
    rapid_failure_window = config.failure_detection.rapid_failure_window

    rapid_failure_count = 0
    while True:
        child_start_time = time.monotonic()
        token_reader, token_writer = multiprocessing.Pipe(duplex=False)
        if SPAWN_CHILD:
            pid = _spawn_child((config, parsed_bind, tls_insecure, tls_cert, tls_key, passphrase), token_writer)
        else:
            pid = os.fork()

        if pid > 0:
            token_writer.close()
            if (exit_code := _handle_parent_with_token_updates(pid, config, token_reader)) is not None:
                return exit_code

            if config.exit_on_lease_end:
                return 0

            # Child exited with code 0 (restart requested).
            # Check if it failed too quickly, indicating a persistent error
            # (e.g., DNS resolution failure) that won't resolve by restarting.
            elapsed = time.monotonic() - child_start_time
            if elapsed < rapid_failure_window:
                rapid_failure_count += 1
                logger.warning(
                    "Child process exited after %.1fs (<%ds), rapid failure %d/%d",
                    elapsed,
                    rapid_failure_window,
                    rapid_failure_count,
                    max_rapid_failures,
                )
                if rapid_failure_count >= max_rapid_failures:
                    click.echo(
                        f"Exporter child process failed {rapid_failure_count} times "
                        f"within {rapid_failure_window}s each. Exiting to allow "
                        f"container/service restart.",
                        err=True,
                    )
                    return 1
            else:
                # Child ran long enough; reset the counter
                if rapid_failure_count > 0:
                    logger.info(
                        "Child ran for %.1fs (>=%ds), resetting rapid failure counter",
                        elapsed,
                        rapid_failure_window,
                    )
                rapid_failure_count = 0
        else:
            token_reader.close()
            _forked_child_on_macos()
            os.setsid() # Become group leader so all spawned subprocesses are reached by parent's signals
            _handle_child(
                config,
                parsed_bind,
                tls_insecure,
                tls_cert,
                tls_key,
                passphrase,
                token_rotated_callback=token_writer.send,
            )
            sys.exit(1) # should never happen


@click.command("run")
@opt_config(client=False)
@click.option(
    "--tls-grpc-listener",
    "listener_bind",
    metavar="[HOST:]PORT",
    help="Listen on TCP (and optional TLS) instead of registering with a controller. E.g. 1234 or 0.0.0.0:1234.",
)
@click.option(
    "--tls-grpc-insecure",
    "tls_insecure",
    is_flag=True,
    help="With --tls-grpc-listener, listen without TLS (insecure, for development only).",
)
@click.option(
    "--tls-cert",
    type=click.Path(exists=True),
    help="Server certificate (PEM) for --tls-grpc-listener.",
)
@click.option(
    "--tls-key",
    type=click.Path(exists=True),
    help="Server private key (PEM) for --tls-grpc-listener.",
)
@click.option(
    "--passphrase",
    "passphrase",
    default=None,
    help="Require this passphrase from clients connecting via --tls-grpc-listener.",
)
@click.option(
    "--exit-on-lease-end",
    "exit_on_lease_end",
    is_flag=True,
    default=False,
    help="Exit after the current lease ends instead of waiting for a new one.",
)
@handle_exceptions
def run(
    config,
    listener_bind,
    tls_insecure,
    tls_cert,
    tls_key,
    passphrase,
    exit_on_lease_end,
):
    """Run an exporter locally."""
    if listener_bind is not None and config is None:
        raise click.UsageError("--exporter-config (or --exporter) is required when using --tls-grpc-listener")
    if listener_bind is None and (tls_insecure or tls_cert or tls_key or passphrase):
        raise click.UsageError(
            "--tls-grpc-insecure, --tls-cert, --tls-key, and --passphrase require --tls-grpc-listener"
        )
    if listener_bind is not None:
        if tls_insecure and (tls_cert or tls_key):
            raise click.UsageError("--tls-grpc-insecure cannot be combined with --tls-cert / --tls-key")
        if not tls_insecure and not (tls_cert and tls_key):
            raise click.UsageError(
                "--tls-grpc-listener requires either --tls-grpc-insecure or --tls-cert and --tls-key"
            )
    if exit_on_lease_end:
        config.exit_on_lease_end = True
    parsed_bind = _parse_listener_bind(listener_bind) if listener_bind is not None else None
    raise SystemExit(
        _serve_with_exc_handling(
            config,
            parsed_bind,
            tls_insecure,
            tls_cert,
            tls_key,
            passphrase,
        )
    )
