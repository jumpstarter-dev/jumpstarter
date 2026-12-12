import json
import logging
import os
import shlex
import signal
import sys
from collections.abc import Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from subprocess import Popen
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from anyio.from_thread import BlockingPortal, start_blocking_portal

from jumpstarter.client import client_from_path
from jumpstarter.common.completion import bash_completion_script
from jumpstarter.common.display import display_options
from jumpstarter.config.env import (
    JMP_DRIVERS_ALLOW,
    JMP_EXPORTER,
    JMP_EXPORTER_LABELS,
    JMP_GRPC_INSECURE,
    JMP_GRPC_PASSPHRASE,
    JMP_LEASE,
    JMP_LEASE_MEMBERS,
    JUMPSTARTER_HOST,
)
from jumpstarter.exporter import Session
from jumpstarter.utils.env import ExporterMetadata, env, env_members, env_with_metadata

if TYPE_CHECKING:
    from jumpstarter.driver import Driver

__all__ = ["ExporterMetadata", "env", "env_members", "env_with_metadata"]

logger = logging.getLogger(__name__)


@asynccontextmanager
async def serve_async(root_device: "Driver", portal: BlockingPortal, stack: ExitStack):
    from jumpstarter.common import ExporterStatus

    with Session(root_device=root_device) as session:
        async with session.serve_unix_async() as path:
            # For local testing, set status to LEASE_READY since there's no lease/hook flow
            session.update_status(ExporterStatus.LEASE_READY)
            # SAFETY: the root_device instance is constructed locally thus considered trusted
            async with client_from_path(path, portal, stack, allow=[], unsafe=True) as client:
                try:
                    yield client
                finally:
                    if hasattr(client, "close"):
                        client.close()


@contextmanager
def serve(root_device: "Driver"):
    with (
        start_blocking_portal() as portal,
        ExitStack() as stack,
        portal.wrap_async_context_manager(serve_async(root_device, portal, stack)) as client,
    ):
        try:
            yield client
        finally:
            if hasattr(client, "close"):
                client.close()


ANSI_GRAY = "\\[\\e[90m\\]"
ANSI_YELLOW = "\\[\\e[93m\\]"
ANSI_WHITE = "\\[\\e[97m\\]"
ANSI_RESET = "\\[\\e[0m\\]"
PROMPT_CWD = "\\W"


def lease_ending_handler(process: Popen, lease, remaining_time) -> None:
    """Lease ending handler to terminate a process when lease ends.

    Args:
        process: The process to terminate
        lease: The lease instance
        remaining_time: Time remaining until lease expiration
    """

    if remaining_time <= timedelta(0):
        try:
            process.send_signal(signal.SIGHUP)
        except (ProcessLookupError, OSError):
            pass  # Process already terminated


def _run_process(
    cmd: list[str],
    env: dict[str, str],
    lease=None,
) -> int:
    """Helper to run a process with an option to set a lease ending callback."""
    try:
        process = Popen(cmd, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, env=env)
    except FileNotFoundError:
        print(f"Error: command not found: {cmd[0]}", file=sys.stderr)
        return 127
    except PermissionError:
        print(f"Error: permission denied: {cmd[0]}", file=sys.stderr)
        return 126
    except OSError as exc:
        print(f"Error: cannot execute {cmd[0]}: {exc}", file=sys.stderr)
        return 126
    if lease is not None:
        lease.lease_ending_callback = partial(lease_ending_handler, process)
        # Access was lost before the shell started, so nothing signalled it
        if getattr(lease, "lease_revoked", False):
            lease_ending_handler(process, lease, timedelta(0))
    returncode = process.wait()
    if returncode < 0:
        # wait() reports signal deaths as -N; report them as a shell does. Log
        # the signal too: 137 alone cannot be told from a command exiting 137.
        signum = -returncode
        returncode = 128 + signum
        logger.debug("command %s killed by signal %d, reporting %d", cmd[0], signum, returncode)
    else:
        logger.debug("command %s exited with %d", cmd[0], returncode)
    return returncode


def _lease_env_vars(lease) -> dict[str, str]:
    """Extract environment variables from a lease object."""
    env_vars: dict[str, str] = {}
    env_vars[JMP_EXPORTER] = lease.exporter_name
    if lease.name:
        env_vars[JMP_LEASE] = lease.name
    if lease.exporter_labels:
        env_vars[JMP_EXPORTER_LABELS] = ",".join(
            f"{k}={v}" for k, v in sorted(lease.exporter_labels.items())
        )
    return env_vars


def _build_common_env(
    host: str,
    allow: list[str],
    unsafe: bool,
    *,
    lease=None,
    insecure: bool = False,
    passphrase: str | None = None,
) -> dict[str, str]:
    """Build the base environment dict for shell/command processes."""
    env = os.environ | {
        JUMPSTARTER_HOST: host,
        JMP_DRIVERS_ALLOW: "UNSAFE" if unsafe else ",".join(allow),
        "_JMP_SUPPRESS_DRIVER_WARNINGS": "1",  # Already warned during client initialization
    }
    if insecure:
        env = env | {JMP_GRPC_INSECURE: "1"}
    if passphrase:
        env = env | {JMP_GRPC_PASSPHRASE: passphrase}
    if lease is not None:
        env.update(_lease_env_vars(lease))
    return env


def _build_members_env(
    members: dict[str, dict | None],
    allow: list[str],
    unsafe: bool,
    *,
    lease=None,
    extra_env: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    """Build the environment of a shell on a lease with members.

    The variables that describe one exporter are removed, also when an outer
    shell set them: no single exporter stands for this lease. extra_env is
    applied last: a value sets the variable and None removes it.
    """
    env = dict(os.environ)
    for name in (JUMPSTARTER_HOST, JMP_EXPORTER, JMP_EXPORTER_LABELS, JMP_GRPC_INSECURE, JMP_GRPC_PASSPHRASE):
        env.pop(name, None)
    env[JMP_LEASE_MEMBERS] = json.dumps(members)
    env[JMP_DRIVERS_ALLOW] = "UNSAFE" if unsafe else ",".join(allow)
    env["_JMP_SUPPRESS_DRIVER_WARNINGS"] = "1"
    if lease is not None and lease.name:
        env[JMP_LEASE] = lease.name
    for name, value in (extra_env or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def _bash_ps1(context: str, bolt: str, arrow: str, no_color: bool) -> str:
    """Build the bash ``PS1`` for the jmp shell prompt."""
    if no_color:
        return f"{PROMPT_CWD} {bolt} {context} {arrow} "
    return (
        f"{ANSI_GRAY}{PROMPT_CWD} "
        f"{ANSI_YELLOW}{bolt}"
        f"{ANSI_WHITE}{context} "
        f"{ANSI_YELLOW}{arrow}"
        f"{ANSI_RESET} "
    )


def _fish_prompt_fn(context: str, bolt: str, arrow: str, no_color: bool) -> str:
    """Build the fish ``fish_prompt`` function for the jmp shell prompt."""
    if no_color:
        return (
            "function fish_prompt; "
            'printf "%s " (basename $PWD); '
            f'printf "{bolt}"; '
            f'printf "{context}"; '
            f'printf "{arrow} "; '
            "end"
        )
    return (
        "function fish_prompt; "
        "set_color grey; "
        'printf "%s " (basename $PWD); '
        "set_color yellow; "
        f'printf "{bolt}"; '
        "set_color white; "
        f'printf "{context}"; '
        "set_color yellow; "
        f'printf "{arrow} "; '
        "set_color normal; "
        "end"
    )


def shell_is_bash() -> bool:
    """Whether ``launch_shell`` starts bash, the shell `j` completion supports."""
    return os.path.basename(os.environ.get("SHELL", "bash")).endswith("bash")


@contextmanager
def _bash_completion(env: dict[str, str], client):
    """Register TAB completion for `j` in a bash started with ``--norc``.

    Not through ``--rcfile``: distributions that build bash with a system rc
    file (Debian, for one) then read ``/etc/bash.bashrc`` as well, which
    replaces our ``PS1``. Instead, ``PROMPT_COMMAND`` sources the script once
    before the first prompt, and the script puts the previous value back.

    Completion is best effort: without a client, if a driver fails to build
    its CLI, or if the script cannot be written, the shell starts without it.
    """
    script = None
    if client is not None:
        try:
            # Inside the try: a stub client, whose driver package is missing,
            # raises ImportError rather than AttributeError for any attribute
            cli = getattr(client, "cli", None)
            if cli is not None:
                script = bash_completion_script(cli())
        except Exception:
            logger.debug("Failed to build bash completion for j", exc_info=True)
    if script is None:
        yield
        return
    # Restore first: the script returns early on a bash too old for it
    original = env.get("PROMPT_COMMAND")
    if original is None:
        restore = "unset PROMPT_COMMAND\n"
    else:
        restore = f'PROMPT_COMMAND={shlex.quote(original)}\neval "$PROMPT_COMMAND"\n'
    script = restore + script
    tmpdir = None
    try:
        tmpdir = TemporaryDirectory(prefix="jmp-bash-")
        path = Path(tmpdir.name) / "j-completion.bash"
        path.write_text(script, encoding="utf-8")
    except (OSError, UnicodeError):
        logger.debug("Failed to write bash completion for j", exc_info=True)
        if tmpdir is not None:
            tmpdir.cleanup()
        yield
        return
    with tmpdir:
        env["PROMPT_COMMAND"] = f". {shlex.quote(str(path))}"
        yield


def _zsh_ps1(context: str, bolt: str, arrow: str, no_color: bool) -> str:
    """Build the zsh ``PS1`` for the jmp shell prompt."""
    if no_color:
        return f"%1~ {bolt} {context} {arrow} "
    return f"%F{{8}}%1~ %F{{yellow}}{bolt}%F{{white}}{context} %F{{yellow}}{arrow}%f "


_ZSH_ZSHENV = "unsetopt GLOBALRCS\n"

_ZSH_ZSHRC = """\
HISTFILE=${HISTFILE-"$HOME/.zsh_history"}
setopt EXTENDED_HISTORY
bindkey '^R' history-incremental-search-backward
"""


@contextmanager
def _zsh_isolated_config(env: dict[str, str]):
    """Run zsh without the user's rc files but with working history."""
    zshrc = _ZSH_ZSHRC
    if "HISTSIZE" not in env:
        zshrc += "HISTSIZE=50000\n"
    # shortcut: zsh has no unlimited SAVEHIST; revisit if billion-entry histories become realistic.
    if "SAVEHIST" not in env:
        zshrc += "SAVEHIST=2147483647\n"
    original = env.get("ZDOTDIR")
    restore = f"export ZDOTDIR={shlex.quote(original)}\n" if original is not None else "unset ZDOTDIR\n"
    with TemporaryDirectory(prefix="jmp-zsh-") as zdotdir:
        (Path(zdotdir) / ".zshenv").write_text(_ZSH_ZSHENV)
        (Path(zdotdir) / ".zshrc").write_text(zshrc + restore)
        env["ZDOTDIR"] = zdotdir
        yield


def launch_shell(
    host: str,
    context: str,
    allow: list[str],
    unsafe: bool,
    use_profiles: bool,
    *,
    command: tuple[str, ...] | None = None,
    lease=None,
    insecure: bool = False,
    passphrase: str | None = None,
    motd: str | None = None,
    client=None,
) -> int:
    """Launch a shell with a custom prompt indicating the exporter type.

    Args:
        host: The jumpstarter host path
        context: The context of the shell (e.g. "local" or exporter name)
        allow: List of allowed drivers
        unsafe: Whether to allow drivers outside of the allow list
        use_profiles: Whether to load shell profile files
        command: Optional command to run instead of launching an interactive shell
        lease: Optional Lease object to set up lease ending callback
        motd: Optional message of the day printed before interactive shells
        client: Optional connected client; in bash, its `j` commands are
            registered for TAB completion

    Returns:
        The exit code of the shell or command process
    """

    common_env = _build_common_env(
        host, allow, unsafe, lease=lease, insecure=insecure, passphrase=passphrase
    )
    return _launch_shell_with_env(
        common_env, context, use_profiles, command=command, lease=lease, motd=motd, client=client
    )


def launch_members_shell(
    members: dict[str, dict | None],
    context: str,
    allow: list[str],
    unsafe: bool,
    use_profiles: bool,
    *,
    command: tuple[str, ...] | None = None,
    lease=None,
    extra_env: Mapping[str, str | None] | None = None,
) -> int:
    """Launch a shell for a lease with members.

    Args:
        members: Each role with its `exporter`, `labels` and `socket`, or None
            for a role without an exporter. A role that lost its exporter has
            `"socket": None` and `lost` with the `reason` and the `message`.
            It becomes JMP_LEASE_MEMBERS.
        context: The context of the shell prompt (the lease name)
        allow: List of allowed drivers
        unsafe: Whether to allow drivers outside of the allow list
        use_profiles: Whether to load shell profile files
        command: Optional command to run instead of launching an interactive shell
        lease: Optional Lease object to set up lease ending callback
        extra_env: More variables for the shell or the command only, such as
            JMP_LEASE_FORWARDS and JMP_CLIENT_CONFIG. A value sets the
            variable; None removes it, also when an outer shell set it. The
            environment of this process does not change.

    Returns:
        The exit code of the shell or command process
    """
    common_env = _build_members_env(members, allow, unsafe, lease=lease, extra_env=extra_env)
    return _launch_shell_with_env(common_env, context, use_profiles, command=command, lease=lease)


def _launch_shell_with_env(
    common_env: dict[str, str],
    context: str,
    use_profiles: bool,
    *,
    command: tuple[str, ...] | None = None,
    lease=None,
    motd: str | None = None,
    client=None,
) -> int:
    shell = os.environ.get("SHELL", "bash")
    shell_name = os.path.basename(shell)

    if command:
        return _run_process(list(command), common_env, lease)

    if motd:
        print(motd, flush=True)

    opts = display_options()
    bolt = "^" if opts.no_icons else "⚡"
    arrow = ">" if opts.no_icons else "➤"

    if shell_is_bash():
        env = common_env | {"PS1": _bash_ps1(context, bolt, arrow, opts.no_color)}
        cmd = [shell]
        if not use_profiles:
            cmd.extend(["--norc", "--noprofile", "-O", "histappend"])
            env.setdefault("HISTSIZE", "50000")
            env.setdefault("HISTFILESIZE", "-1")
            with _bash_completion(env, client):
                return _run_process(cmd, env, lease)
        return _run_process(cmd, env, lease)

    elif shell_name == "fish":
        cmd = [shell, "--init-command", _fish_prompt_fn(context, bolt, arrow, opts.no_color)]
        return _run_process(cmd, common_env, lease)

    elif shell_name == "zsh":
        env = common_env | {"PS1": _zsh_ps1(context, bolt, arrow, opts.no_color)}
        cmd = [shell, "-o", "inc_append_history", "-o", "share_history"]
        if use_profiles:
            if "HISTFILE" not in env:
                env["HISTFILE"] = os.path.join(os.path.expanduser("~"), ".zsh_history")
            return _run_process(cmd, env, lease)
        with _zsh_isolated_config(env):
            return _run_process(cmd, env, lease)

    else:
        return _run_process([shell], common_env, lease)
