"""Connections to exporters, shared by every library instance in a Robot run.

A session is one connected driver tree: the ``jmp shell`` the run is inside, a
lease acquired from a controller, or a local exporter config served in this
process. Sessions are named so a run can hold several (``android`` and
``ios``, or a DUT and a simulator). Library instances find them here by name,
which is why the registry is module level rather than per library instance.

A session is usually opened lazily: the ``Jumpstarter`` library registers how
to open it, and the first keyword that needs it opens it.

A lease with members (a lease template) is one `MemberLease`: it holds the
lease, and each of its roles is a session of its own, named after the role.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import shlex
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from anyio.from_thread import start_blocking_portal

from .configs import load_client_config, load_exporter_config
from .errors import JumpstarterRobotError
from jumpstarter.client import DriverClient, client_from_path
from jumpstarter.client.exceptions import LeaseError, LeaseMemberLostError
from jumpstarter.client.lease import LostMember
from jumpstarter.client.selectors import parse_label_selector
from jumpstarter.config.env import JMP_LEASE, JMP_LEASE_MEMBERS, JUMPSTARTER_HOST
from jumpstarter.utils.env import env_members, env_with_metadata

logger = logging.getLogger(__name__)

DEFAULT_SESSION = "default"


class LeaseEnded(JumpstarterRobotError):
    """The session's lease ended, was transferred, or was revoked."""

    def __init__(self, message: str, session: str | None = None):
        super().__init__(message)
        self.session = session


class NoSession(JumpstarterRobotError):
    """No Jumpstarter session is open or configured."""


class MemberLost(JumpstarterRobotError):
    """The role of a lease with members lost its exporter; the other roles stay usable."""

    def __init__(self, message: str, role: str, reason: str | None = None):
        super().__init__(message)
        self.role = role
        self.reason = reason


@dataclass(eq=False)
class Session:
    """One connected driver tree and everything that keeps it open."""

    name: str
    kind: str  # shell | lease | local | client
    client: DriverClient
    exporter: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    lease_name: str | None = None
    # the controller endpoint and namespace of the lease; None when unknown
    lease_scope: tuple[Any, Any] | None = None
    owns_lease: bool = False
    release_grace: float = 0.0
    lease: Any = None
    # the declaration in effect when this session opened, what it connects to,
    # and the suite that opened it (see register_factory)
    declared: Any = None
    target: Any = None
    suite: str | None = None
    # for a role of a lease with members: the role, and the lease it belongs to
    role: str | None = None
    group: MemberLease | None = None
    _stack: ExitStack = field(default_factory=ExitStack)
    _closers: list[Callable[[], None]] = field(default_factory=list)
    _closed: bool = False

    @classmethod
    def from_shell(cls, name: str = DEFAULT_SESSION) -> Session:
        """Use the ``jmp shell`` this run was started from (``JUMPSTARTER_HOST``)."""
        stack = ExitStack()
        try:
            client, metadata = stack.enter_context(env_with_metadata())
        except BaseException:
            stack.close()
            raise
        return cls(
            name=name,
            kind="shell",
            client=client,
            exporter=metadata.name,
            labels=dict(metadata.labels),
            lease_name=metadata.lease,
            _stack=stack,
        )

    @classmethod
    def from_lease(
        cls,
        name: str = DEFAULT_SESSION,
        *,
        config: str | None = None,
        config_dir: Path | None = None,
        selector: str | None = None,
        exporter_name: str | None = None,
        lease_name: str | None = None,
        duration: timedelta = timedelta(minutes=30),
        acquisition_timeout: timedelta | None = None,
        allow_disabled: bool = False,
        release_grace: float = 1.0,
        reuse_lease: bool = True,
        acquire: bool = True,
    ) -> Session:
        """Acquire a lease (or attach to ``lease_name``) and connect to its exporter.

        Attaching to an existing lease never releases it; a lease this session
        created is released when the session closes. Note that a ``JMP_LEASE``
        environment variable makes the controller client attach to that lease.

        With ``reuse_lease`` and no ``lease_name``, an active lease of this
        client for exactly the same ``selector`` (and ``exporter_name``) is
        attached to instead of acquiring a new one, so a lease created with
        ``jmp create lease`` serves run after run.

        Without ``acquire`` the session only attaches: to ``lease_name``,
        ``JMP_LEASE`` or a matching active lease, and fails when there is none.
        """
        client_config = load_client_config(config, base_dir=config_dir)
        # JMP_LEASE already names the lease to attach to
        named = bool(lease_name or os.environ.get(JMP_LEASE))
        reuse = reuse_lease and not named and bool(selector or exporter_name)
        stack = ExitStack()
        try:
            portal = stack.enter_context(start_blocking_portal())
            reused = _reusable_lease(portal, client_config, selector, exporter_name) if reuse else None
            if reused is None and not named and not acquire:
                raise NoSession(_no_lease(name, client_config.metadata.name, selector, exporter_name, reuse))
            if reused is not None:
                _announce(f"Jumpstarter: reusing lease {reused} for session '{name}'")

            # A named lease is attached to as it is. Given a selector as well, the
            # client creates a new lease when the two differ as text, and then
            # never releases it, because a name was given.
            def enter(selector: str | None, exporter_name: str | None, lease_name: str | None) -> Any:
                return stack.enter_context(
                    portal.wrap_async_context_manager(
                        client_config.lease_async(
                            selector or None,
                            exporter_name or None,
                            lease_name or None,
                            duration,
                            portal,
                            acquisition_timeout=acquisition_timeout,
                            allow_disabled=allow_disabled,
                        )
                    )
                )

            if named:
                lease = enter(None, None, lease_name)
            elif reused is None:
                lease = enter(selector, exporter_name, None)
            else:
                try:
                    lease = enter(None, None, reused)
                except LeaseError as e:
                    if not acquire:
                        raise
                    # it ended after it was listed, so no existing lease fits any more
                    logger.warning("cannot reuse lease %s, acquiring a new one: %s", reused, e)
                    lease = enter(selector, exporter_name, None)
            stack.enter_context(lease.monitor())
            client = stack.enter_context(lease.connect())
        except BaseException:
            _abandon(stack)
            raise
        return cls(
            name=name,
            kind="lease",
            client=client,
            exporter=lease.exporter_name,
            labels=dict(lease.exporter_labels),
            lease_name=lease.name,
            lease_scope=_lease_scope(client_config),
            owns_lease=bool(lease.release),
            release_grace=release_grace,
            lease=lease,
            _stack=stack,
        )

    @classmethod
    def from_exporter_config(
        cls, name: str = DEFAULT_SESSION, *, config: str, config_dir: Path | None = None
    ) -> Session:
        """Serve a local exporter config in this process, like ``jmp shell --exporter-config``.

        The config is local and therefore trusted, as it is for ``jmp shell``,
        so every driver client it names may be loaded.
        """
        exporter = load_exporter_config(config, base_dir=config_dir)
        stack = ExitStack()
        try:
            portal = stack.enter_context(start_blocking_portal())
            path = stack.enter_context(portal.wrap_async_context_manager(exporter.serve_unix_async()))
            client = stack.enter_context(
                portal.wrap_async_context_manager(client_from_path(path, portal, stack, allow=[], unsafe=True))
            )
        except BaseException:
            _abandon(stack)
            raise
        return cls(
            name=name,
            kind="local",
            client=client,
            exporter=exporter.metadata.name or getattr(exporter, "alias", None) or "local",
            labels={},
            _stack=stack,
        )

    @classmethod
    def from_client(
        cls, client: DriverClient, name: str = DEFAULT_SESSION, *, exporter: str = "test", labels=None
    ) -> Session:
        """Wrap an already connected client; used by tests and embedding code."""
        return cls(name=name, kind="client", client=client, exporter=exporter, labels=dict(labels or {}))

    @property
    def bound(self) -> bool:
        """Whether there is a driver tree to use; a role that was lost when its lease was opened has none."""
        return not isinstance(self.client, LostMember)

    @property
    def alive(self) -> bool:
        lease = self.lease
        if lease is None:
            return not self._closed
        revoked = getattr(lease, "lease_revoked", False)
        return not (self._closed or lease.lease_ended or lease.lease_transferred or revoked)

    def _check_lease(self) -> None:
        if self._closed:
            raise LeaseEnded(f"session '{self.name}' is closed", self.name)
        lease = self.lease
        if lease is None:
            return
        if lease.lease_transferred:
            raise LeaseEnded(f"lease {self.lease_name} was transferred to another client", self.name)
        if getattr(lease, "lease_revoked", False):
            raise LeaseEnded(f"lease {self.lease_name} was revoked", self.name)
        if lease.lease_ended:
            raise LeaseEnded(f"lease {self.lease_name} has ended", self.name)

    def check_alive(self) -> None:
        """Fail when the session is closed, its lease is over, or its role lost its exporter."""
        self._check_lease()
        if self.group is not None and self.role is not None:
            self.group.check_role(self.role)

    def resolve(self, path: str) -> DriverClient:
        """Find the driver at a dotted tree path, positionally through ``children``."""
        segments = [s for s in path.split(".") if s]
        if not segments:
            return self.client
        try:
            node = resolve_root_child(self.client, segments[0])
        except KeyError:
            raise KeyError(_missing(path, segments[0], self.client)) from None
        walked = [segments[0]]
        for segment in segments[1:]:
            children = getattr(node, "children", {})
            if segment not in children:
                raise KeyError(_missing(path, ".".join(walked + [segment]), node))
            node = children[segment]
            walked.append(segment)
        return node

    def on_close(self, closer: Callable[[], None]) -> None:
        """Run ``closer`` before the session's connection goes away."""
        self._closers.append(closer)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        while self._closers:
            closer = self._closers.pop()
            try:
                closer()
            except Exception:
                logger.warning("error while closing a resource of session %s", self.name, exc_info=True)
        try:
            self._stack.close()
        finally:
            if self.owns_lease and self.release_grace > 0:
                # The exporter needs a moment to see the release before the
                # next lease of the same board; jumpstarter-testing does the same.
                time.sleep(self.release_grace)


def resolve_root_child(root: DriverClient, name: str) -> DriverClient:
    """Resolve the first segment of a driver tree path against the client root.

    The named export entry is either a child of the root composite (the
    exporter's tree), the root client itself (a config-served single entry),
    or, for a bare single-driver ``serve()`` whose root carries no name label
    and no children, the root unambiguously.
    """
    if name in root.children:
        return root.children[name]
    root_name = root.labels.get("jumpstarter.dev/name")
    if root_name == name:
        return root
    if root_name is None and not root.children:
        return root
    raise KeyError(f"driver {name!r} not found under the exporter root")


@dataclass(frozen=True)
class LostRole:
    """Why a role of a lease has no exporter any more."""

    role: str
    reason: str | None
    message: str


@dataclass(eq=False)
class MemberLease:
    """One lease with members: a session for each role that has an exporter, and the forwards.

    The sessions are named after their roles, so everything that takes a
    session name takes a role. They share the lease: closing one closes the
    lease and every other role with it.
    """

    name: str
    kind: str  # lease | shell | client
    roles: dict[str, Session] = field(default_factory=dict)
    # roles of the lease without an exporter: optional ones left out or not filled
    absent: list[str] = field(default_factory=list)
    forwards: Mapping[str, Any] = field(default_factory=dict)
    template: str | None = None
    lease_name: str | None = None
    owns_lease: bool = False
    release_grace: float = 0.0
    lease: Any = None
    declared: Any = None
    _lost: dict[str, LostRole] = field(default_factory=dict)
    _stack: ExitStack = field(default_factory=ExitStack)
    _closed: bool = False

    @classmethod
    def from_members(
        cls,
        name: str,
        members: Any,
        *,
        kind: str = "client",
        template: str | None = None,
        lease_name: str | None = None,
        owns_lease: bool = False,
        release_grace: float = 0.0,
        lease: Any = None,
        stack: ExitStack | None = None,
    ) -> MemberLease:
        """Wrap connected members (a ``LeaseMembers`` object): one session for each role."""
        group = cls(
            name=name,
            kind=kind,
            forwards=dict(members.forwards),
            template=template,
            lease_name=lease_name,
            owns_lease=owns_lease,
            release_grace=release_grace,
            lease=lease,
            _stack=stack or ExitStack(),
        )
        for role, client in members.by_role.items():
            if client is None:
                group.absent.append(role)
                continue
            if isinstance(client, LostMember):
                group._lost[role] = _lost_role(role, client)
            metadata = members.metadata.get(role)
            group.roles[role] = Session(
                name=role,
                kind="member",
                client=client,  # a LostMember stands in for a lost role
                exporter=metadata.name if metadata is not None else "",
                labels=dict(metadata.labels) if metadata is not None else {},
                lease_name=lease_name,
                owns_lease=owns_lease,
                lease=lease,
                role=role,
                group=group,
            )
        return group

    @classmethod
    def from_lease(
        cls,
        name: str,
        *,
        config: str | None = None,
        config_dir: Path | None = None,
        template: str | None = None,
        without: Iterable[str] = (),
        member_selectors: Mapping[str, str] | None = None,
        lease_name: str | None = None,
        duration: timedelta | None = None,
        acquisition_timeout: timedelta | None = None,
        release_grace: float = 1.0,
        reuse_lease: bool = True,
        acquire: bool = True,
    ) -> MemberLease:
        """Request a lease from ``template`` (or attach to ``lease_name``) and connect to every role.

        As for a lease of one exporter: an attached lease is never released,
        and one this call created is released when it closes. With
        ``reuse_lease`` and no ``lease_name``, an active lease of this client
        from the same template, without the same roles, is attached to
        instead. Without ``acquire`` this only attaches.

        A lease this call attaches to may be degraded: the roles that still
        have an exporter are connected, and a lost role is a session whose
        keywords fail with the role and the reason. A request for a new lease
        fails instead, with the lost member or the failed forward.
        """
        client_config = load_client_config(config, base_dir=config_dir)
        without = [role for role in without if role]
        selectors = dict(member_selectors or {})
        named = bool(lease_name or os.environ.get(JMP_LEASE))
        reuse = reuse_lease and not named and bool(template)
        stack = ExitStack()
        try:
            portal = stack.enter_context(start_blocking_portal())
            reused = _reusable_member_lease(portal, client_config, template, without, selectors) if reuse else None
            if reused is None and not named and not acquire:
                raise NoSession(_no_member_lease(name, client_config.metadata.name, template, reuse))
            if reused is not None:
                _announce(f"Jumpstarter: reusing lease {reused} for the roles of '{name}'")
                lease_name = reused
            # a named lease is attached to as it is: its own request chose the template and the roles
            attach = named or reused is not None
            lease = stack.enter_context(
                portal.wrap_async_context_manager(
                    client_config.lease_members_async(
                        portal=portal,
                        template=None if attach else template,
                        member_selectors=None if attach else selectors or None,
                        excluded_members=None if attach else without or None,
                        lease_name=lease_name or None,
                        duration=None if attach else duration,
                        acquisition_timeout=acquisition_timeout,
                    )
                )
            )
            stack.enter_context(lease.monitor())
            members = stack.enter_context(lease.connect())
        except BaseException:
            _abandon(stack)
            raise
        return cls.from_members(
            name,
            members,
            kind="lease",
            template=template,
            lease_name=lease.name,
            owns_lease=bool(lease.release),
            release_grace=release_grace,
            lease=lease,
            stack=stack,
        )

    @classmethod
    def from_shell(cls, name: str = "shell") -> MemberLease:
        """Use the ``jmp shell`` on a lease with members this run was started from (``JMP_LEASE_MEMBERS``)."""
        stack = ExitStack()
        try:
            members = stack.enter_context(env_members())
        except BaseException:
            stack.close()
            raise
        return cls.from_members(
            name, members, kind="shell", lease_name=os.environ.get(JMP_LEASE) or None, stack=stack
        )

    @property
    def role_names(self) -> list[str]:
        """Every role of the lease, with or without an exporter."""
        return [*self.roles, *self.absent]

    def lost(self) -> dict[str, LostRole]:
        """The roles that lost their exporter, as far as this run knows."""
        found = dict(self._lost)
        lease = self.lease
        for role, description in dict(getattr(lease, "lost", None) or {}).items():
            status = lease.lost_member(role)
            found[role] = LostRole(role, status.reason if status is not None else None, description)
        return found

    def refresh(self) -> None:
        """Read the lease again, so `lost` also names a role that was lost since the last call to it."""
        lease = self.lease
        if lease is None or self._closed:
            return
        refresh, portal = getattr(lease, "refresh_lost", None), getattr(lease, "portal", None)
        if refresh is None or portal is None or not self.roles:
            return
        try:
            portal.call(refresh, next(iter(self.roles)))
        except LeaseMemberLostError:
            pass  # recorded in lease.lost, which is what this is for

    def check_role(self, role: str) -> None:
        lost = self.lost().get(role)
        if lost is not None:
            raise MemberLost(self.describe_lost(lost), role, lost.reason)

    def describe_lost(self, lost: LostRole) -> str:
        lease = f" of lease {self.lease_name}" if self.lease_name else ""
        return f"role '{lost.role}'{lease} lost its exporter: {lost.message}"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for session in reversed(list(self.roles.values())):
            session.close()
        try:
            self._stack.close()
        finally:
            if self.owns_lease and self.release_grace > 0:
                time.sleep(self.release_grace)


def _lost_role(role: str, client: Any) -> LostRole:
    """What a `LostMember` says about its role: every use of it raises the error that has it."""
    try:
        client.children  # noqa: B018
    except LeaseMemberLostError as e:
        return LostRole(role, e.reason, str(e))
    return LostRole(role, None, "the role has no exporter")


def _abandon(stack: ExitStack) -> None:
    """Unwind a session that failed or was interrupted (an RF timeout, Ctrl-C) while opening.

    The exception goes to the stack so the blocking portal cancels its
    remaining tasks: an interrupted enter leaves its task running in the
    portal (still acquiring the lease, or starting the exporter), and a portal
    stopped without cancelling waits for that task forever.

    The exception goes back to the caller as it is. A context it passes
    through on the way out, such as the lease monitor's task group, wraps it
    in an exception group, whose message says nothing ("unhandled errors in a
    TaskGroup"): a group of only that exception is dropped for it.
    """
    error = sys.exc_info()[1]
    try:
        stack.__exit__(*sys.exc_info())
    except BaseExceptionGroup as group:
        if error is None or not _only(group, error):
            raise


def _only(group: BaseExceptionGroup, error: BaseException) -> bool:
    """Whether ``error`` is the one exception in ``group`` and the groups it holds."""
    return all(
        _only(member, error) if isinstance(member, BaseExceptionGroup) else member is error
        for member in group.exceptions
    )


def _announce(message: str) -> None:
    """Log ``message``, and show it on the Robot console during a run."""
    from robot.running.context import EXECUTION_CONTEXTS

    logger.info(message)
    if EXECUTION_CONTEXTS.current is not None:
        from robot.api import logger as robot_logger

        robot_logger.console(message)


_SELECTOR_PARTS = re.compile(r",(?![^()]*\))")
# ``key=`` and ``key!=`` compare with the empty value, which parse_label_selector drops
_EMPTY_VALUE = re.compile(r"([a-zA-Z0-9_./-]+)\s*(==?|!=)")


def selector_key(selector: str | None) -> frozenset[tuple[str, str, frozenset[str]]] | None:
    """A label selector in a form where equivalent selectors compare equal; None if it cannot be read in full.

    Requirement order and value order do not matter, and ``a!=x,a!=y`` is
    ``a notin (x,y)``, which is how the controller reports it. It reports an
    empty selector as ``<none>``.
    """
    if (selector or "").strip() in ("", "<none>"):
        return frozenset()
    excluded: dict[str, set[str]] = {}
    requirements: set[tuple[str, str, frozenset[str]]] = set()
    for part in map(str.strip, _SELECTOR_PARTS.split(selector or "")):
        if empty := _EMPTY_VALUE.fullmatch(part):
            expressions = [(empty[1], "!=" if empty[2] == "!=" else "=", [""])]
        else:
            labels, expressions = parse_label_selector(part)
            expressions = [*((key, "=", [value]) for key, value in labels.items()), *expressions]
        if not expressions:
            return None
        for key, operator, values in expressions:
            if operator in ("!=", "notin"):
                excluded.setdefault(key, set()).update(values)
            else:
                requirements.add((key, operator, frozenset(values)))
    requirements.update((key, "notin", frozenset(values)) for key, values in excluded.items())
    return frozenset(requirements)


def matching_lease(leases: Iterable[Any], client: str, selector: str | None, exporter_name: str | None) -> Any | None:
    """The active lease ``client`` may use for exactly ``selector`` and ``exporter_name``, if any.

    A lease for a narrower or wider selector never matches, and neither does
    one that has not started (scheduled for later, or still waiting for an
    exporter): attaching to it would wait instead of running. Of several, the
    most recently started wins, then the first by name. A selector that cannot
    be read in full matches nothing.
    """
    wanted = selector_key(selector)
    if wanted is None:
        return None
    candidates = [
        lease
        for lease in leases
        if lease.is_accessible_by(client)
        and lease.effective_begin_time
        and not lease.effective_end_time
        and selector_key(lease.selector) == wanted
        and (not exporter_name or lease.exporter_name == exporter_name)
    ]
    if not candidates:
        return None
    chosen = min(candidates, key=lambda lease: (-_begin(lease), lease.name))
    if len(candidates) > 1:
        others = ", ".join(sorted(lease.name for lease in candidates if lease is not chosen))
        _announce(f"Jumpstarter: several leases match; using {chosen.name}, not {others}")
    return chosen


def _begin(lease: Any) -> float:
    return lease.effective_begin_time.timestamp()


def _lease_scope(client_config: Any) -> tuple[Any, Any]:
    """Where a lease name is unique: the controller and the namespace."""
    return getattr(client_config, "endpoint", None), getattr(client_config.metadata, "namespace", None)


def _reusable_lease(portal: Any, client_config: Any, selector: str | None, exporter_name: str | None) -> str | None:
    """The name of an active lease of this client to attach to instead of acquiring one."""
    try:
        # list_leases runs its own event loop unless called inside one, so it runs in the portal
        listed = portal.call(partial(client_config.list_leases, only_active=True))
    except Exception as e:  # noqa: BLE001 - reuse only saves a lease; acquiring one still works
        logger.warning("cannot list active leases to find one to reuse: %s", e)
        return None
    # A lease another session of this run already uses is not free to share:
    # both sessions would drive one board, and the one that acquired it would
    # release it from under the other. The same name in another namespace, or
    # on another controller, is another lease.
    scope = _lease_scope(client_config)
    with _lock:
        held = {
            s.lease_name
            for s in _sessions.values()
            if not s._closed and s.lease_name and s.lease_scope in (None, scope)
        }
    free = [lease for lease in listed.leases if lease.name not in held]
    lease = matching_lease(free, client_config.metadata.name, selector, exporter_name)
    return lease.name if lease is not None else None


def _no_lease(name: str, client: str, selector: str | None, exporter_name: str | None, looked: bool) -> str:
    """Why session ``name`` found no lease to attach to, and the three ways to get one."""
    create = f"jmp create lease -l {shlex.quote(selector)} --duration 1h" if selector else "jmp create lease"
    ways = f"create one (`{create}`), run inside `jmp shell`, or call `Acquire Lease`"
    if not looked:
        return f"session '{name}' does not look for a lease (lease reuse is off): name one, or call `Acquire Lease`"
    wanted = selector or f"exporter {exporter_name}"
    return f"session '{name}': no active lease of client '{client}' matches {wanted}; {ways}"


def _contains_selector(held: str | None, wanted: str | None) -> bool:
    """Whether every requirement of ``wanted`` is one of ``held``. A selector that cannot be read contains nothing."""
    held_requirements, requirements = selector_key(held), selector_key(wanted)
    return held_requirements is not None and requirements is not None and requirements <= held_requirements


def matching_member_lease(
    leases: Iterable[Any],
    client: str,
    template: str | None,
    without: Iterable[str] = (),
    member_selectors: Mapping[str, str] | None = None,
) -> Any | None:
    """The active lease with members that ``client`` may use for ``template``, if any.

    It was made from the same template and leaves out the same optional
    roles, and a role that ``member_selectors`` narrows has those labels in
    its selector. A lease that has not started does not match. A degraded
    lease does: its other roles stay usable.
    """
    left_out = set(without)
    selectors = dict(member_selectors or {})

    def fits(lease: Any) -> bool:
        used = getattr(lease, "template", None)
        if not lease.members or used is None or used.template != template:
            return False
        members = {member.name: member for member in lease.members}
        if {name for name, member in members.items() if member.excluded} != left_out:
            return False
        return all(
            role in members and _contains_selector(members[role].selector, selector)
            for role, selector in selectors.items()
        )

    candidates = [
        lease
        for lease in leases
        if lease.is_accessible_by(client)
        and lease.effective_begin_time
        and not lease.effective_end_time
        and fits(lease)
    ]
    if not candidates:
        return None
    chosen = min(candidates, key=lambda lease: (-_begin(lease), lease.name))
    if len(candidates) > 1:
        others = ", ".join(sorted(lease.name for lease in candidates if lease is not chosen))
        _announce(f"Jumpstarter: several leases match; using {chosen.name}, not {others}")
    return chosen


def _reusable_member_lease(
    portal: Any, client_config: Any, template: str | None, without: list[str], member_selectors: dict[str, str]
) -> str | None:
    """The name of an active lease from ``template`` to attach to instead of requesting one."""
    try:
        listed = portal.call(partial(client_config.list_leases, only_active=True))
    except Exception as e:  # noqa: BLE001 - reuse only saves a lease; requesting one still works
        logger.warning("cannot list active leases to find one to reuse: %s", e)
        return None
    with _lock:
        held = {s.lease_name for s in _sessions.values() if not s._closed and s.lease_name}
        held |= {g.lease_name for g in _groups.values() if not g._closed and g.lease_name}
    free = [lease for lease in listed.leases if lease.name not in held]
    lease = matching_member_lease(free, client_config.metadata.name, template, without, member_selectors)
    return lease.name if lease is not None else None


def _no_member_lease(name: str, client: str, template: str | None, looked: bool) -> str:
    """Why lease ``name`` found nothing to attach to, and the ways to get a lease."""
    create = f"jmp create lease -t {template}" if template else "jmp create lease -t TEMPLATE"
    ways = f"create one (`{create}`), run inside `jmp shell`, or call `Acquire Lease`"
    if not template:
        return f"lease '{name}' names no template and no lease: give template= or lease_name="
    if not looked:
        return f"lease '{name}' does not look for a lease (lease reuse is off): name one, or call `Acquire Lease`"
    return f"lease '{name}': no active lease of client '{client}' is from the template '{template}'; {ways}"


def _missing(path: str, at: str, node: Any) -> str:
    available = sorted(getattr(node, "children", {}))
    return f"driver '{at}' (from path '{path}') is not present on this exporter; available: {available}"


SessionFactory = Callable[[], Session]

# How leases and local exporters are opened; tests replace these
# (see jumpstarter_robot.testing) to run without a controller.
open_lease: Callable[..., Session] = Session.from_lease
open_local: Callable[..., Session] = Session.from_exporter_config
open_shell: Callable[..., Session] = Session.from_shell
open_members: Callable[..., MemberLease] = MemberLease.from_lease
open_members_shell: Callable[..., MemberLease] = MemberLease.from_shell

SHELL_LEASE = "shell"

_lock = threading.RLock()
_sessions: dict[str, Session] = {}
# leases with members: the open ones, and how the declared ones open (see register_lease)
_groups: dict[str, MemberLease] = {}
_lease_configs: dict[str, Any] = {}
_factories: dict[str, SessionFactory] = {}
_declarations: dict[str, Any] = {}
_default = DEFAULT_SESSION


def lock() -> threading.RLock:
    """The lock every keyword holds while it talks to a session."""
    return _lock


def register_factory(name: str, factory: SessionFactory, declaration: Any = None) -> None:
    """Record how to open session ``name`` the first time a keyword needs it.

    ``declaration`` is what the factory connects to, in a form that compares
    equal for the same target. Sessions outlive the suite that opened them, so
    a later suite that declares the same name for another exporter would
    otherwise keep driving the first one: a session opened for another target
    is closed here, and reopens from this declaration when next needed. A
    session a keyword opened (``Acquire Lease    selector=...``) stays for the
    suite that opened it and its children while its declaration does, whatever
    the keyword's arguments were; any other suite gets what it declares.
    """
    with _lock:
        _factories[name] = factory
        _declarations[name] = declaration
        current = opened(name)
        stale = False
        # every declaration opens the shell inside `jmp shell`
        if current is not None and current.kind != "shell" and declaration is not None:
            connected = current.declared if _suite_within(current.suite) else current.target
            stale = connected is not None and declaration not in (connected, current.target)
    if current is not None and stale:
        _announce(f"Jumpstarter: session '{name}' is declared for another target; closing {current.exporter}")
        close(name)


def _running_suite() -> str | None:
    from robot.running.context import EXECUTION_CONTEXTS

    current = EXECUTION_CONTEXTS.current
    return current.suite.id if current is not None else None


def _suite_within(opener: str | None) -> bool:
    """Whether the running suite is ``opener`` or below it."""
    running = _running_suite()
    if opener is None or running is None:
        return True
    return running == opener or running.startswith(f"{opener}-")


def unregister_factory(name: str, factory: SessionFactory | None = None) -> None:
    with _lock:
        # == rather than is: a bound method such as ``config.open`` is a new object on every access
        if factory is None or _factories.get(name) == factory:
            _factories.pop(name, None)
            _declarations.pop(name, None)


def install(session: Session, target: Any = None) -> Session:
    """Make an opened session available by its name, replacing a closed one.

    ``target`` is what it connects to, in the form of its declaration.
    """
    with _lock:
        current = _sessions.get(session.name)
        if current is not None and current is not session and not current._closed:
            raise JumpstarterRobotError(f"session '{session.name}' is already open; release it first")
        session.declared = _declarations.get(session.name)
        session.target = target
        session.suite = _running_suite()
        _sessions[session.name] = session
        return session


def opened(name: str | None = None) -> Session | None:
    with _lock:
        session = _sessions.get(name or _default)
        return session if session is not None and not session._closed else None


def get(name: str | None = None) -> Session:
    """Return session ``name``, opening it from its registered factory if needed.

    With nothing registered, a run started from ``jmp shell`` uses the shell.
    """
    name = name or _default
    with _lock:
        session = opened(name)
        if session is not None:
            return session
        if in_member_shell():
            # every role is the shell's, whatever a declaration says, as for a shell on one exporter
            return _shell_role(name)
        factory = _factories.get(name)
        if factory is None and (session := _declared_role(name)) is not None:
            return session
        if factory is None:
            if os.environ.get(JUMPSTARTER_HOST):
                factory = lambda: open_shell(name)  # noqa: E731
            else:
                raise NoSession(
                    f"no Jumpstarter session '{name}': run inside `jmp shell`, attach to a lease you created "
                    "(JMP_LEASE), call Acquire Lease, or serve an exporter config (Start Local Exporter)"
                )
        return install(factory(), target=_declarations.get(name))


def close(name: str | None = None) -> bool:
    """Close session ``name`` if open; returns whether one was closed.

    A role of a lease with members closes that lease, and so its other roles.
    """
    with _lock:
        session = _sessions.get(name or _default)
        group = session.group if session is not None else None
        if group is None:
            _sessions.pop(name or _default, None)
    if group is not None:
        return close_members(group.name)
    if session is None or session._closed:
        return False
    session.close()
    return True


def close_each(names: Iterable[str]) -> None:
    """Close every session in ``names``, then report the ones that failed to close."""
    errors = []
    for name in names:
        try:
            close(name)
        except Exception as e:
            logger.warning("error while closing session %s", name, exc_info=True)
            errors.append(e)
    if len(errors) > 1:
        raise ExceptionGroup("some Jumpstarter sessions failed to close", errors)
    if errors:
        raise errors[0]


def close_all() -> None:
    with _lock:
        names = list(_sessions)
        leases = list(_groups)
    try:
        close_each(names)
    finally:
        for name in leases:
            close_members(name)


# ---- leases with members ----


def in_member_shell() -> bool:
    """Whether the run is inside a ``jmp shell`` on a lease with members."""
    return not os.environ.get(JUMPSTARTER_HOST) and bool(os.environ.get(JMP_LEASE_MEMBERS))


def register_lease(name: str, config: Any) -> None:
    """Record how the lease with members ``name`` opens the first time one of its roles is needed.

    As for `register_factory`, a lease opened from another declaration of the
    name is closed, and reopens from this one.
    """
    with _lock:
        _lease_configs[name] = config
        current = opened_members(name)
        stale = (
            current is not None
            and current.kind == "lease"
            and current.declared is not None
            and current.declared != config.declaration
        )
    if stale:
        _announce(f"Jumpstarter: lease '{name}' is declared for another target; closing {current.lease_name}")
        close_members(name)


def unregister_lease(name: str, config: Any) -> None:
    with _lock:
        if _lease_configs.get(name) is config:
            _lease_configs.pop(name, None)


def registered_lease(name: str) -> Any | None:
    """The config the lease ``name`` was declared with, if any."""
    with _lock:
        return _lease_configs.get(name)


def registered_leases() -> dict[str, Any]:
    with _lock:
        return dict(_lease_configs)


def install_members(group: MemberLease) -> MemberLease:
    """Make an opened lease available by its name, and each of its roles as a session.

    A role whose name another open session has cannot be installed: the lease
    is closed again, and so released if it was acquired for this.
    """
    with _lock:
        current = _groups.get(group.name)
        taken = [
            role
            for role, session in group.roles.items()
            if (other := _sessions.get(role)) is not None and other is not session and not other._closed
        ]
        conflict = None
        if current is not None and current is not group and not current._closed:
            conflict = f"lease '{group.name}' is already open; release it first"
        elif taken:
            conflict = (
                f"lease '{group.name}': a session named '{taken[0]}' is already open, so the role "
                f"'{taken[0]}' cannot be a session; release that session first"
            )
        if conflict is None:
            _groups[group.name] = group
            _sessions.update(group.roles)
            return group
    group.close()
    raise JumpstarterRobotError(conflict)


def opened_members(name: str) -> MemberLease | None:
    with _lock:
        group = _groups.get(name)
        return group if group is not None and not group._closed else None


def open_leases() -> list[MemberLease]:
    with _lock:
        return [group for group in _groups.values() if not group._closed]


def close_members(name: str) -> bool:
    """Close the lease with members ``name`` and the sessions of its roles; returns whether one was closed."""
    with _lock:
        group = _groups.pop(name, None)
        if group is not None:
            for role, session in group.roles.items():
                if _sessions.get(role) is session:
                    del _sessions[role]
    if group is None or group._closed:
        return False
    group.close()
    return True


def shell_members() -> MemberLease:
    """The lease of the ``jmp shell`` the run is inside, opened on first use."""
    with _lock:
        for group in _groups.values():
            if group.kind == "shell" and not group._closed:
                return group
        return install_members(open_members_shell(SHELL_LEASE))


def _shell_role(name: str) -> Session:
    group = shell_members()
    if name in group.roles:
        return group.roles[name]
    if name in group.absent:
        raise NoSession(f"role '{name}' of the lease of this jmp shell has no exporter")
    roles = ", ".join(group.roles) or "none"
    raise NoSession(
        f"no Jumpstarter session '{name}': this jmp shell holds a lease with members, and its sessions "
        f"are its roles ({roles}); name one with session="
    )


def open_declared(name: str) -> MemberLease:
    """Open the declared lease ``name`` by attaching, as a session opens on its own; never acquires."""
    with _lock:
        group = opened_members(name)
        if group is not None:
            return group
        config = _lease_configs.get(name)
        if config is None:
            raise NoSession(f"no lease with members '{name}' is open or declared")
        group = config.open()
        group.declared = config.declaration
        return install_members(group)


def _declared_role(name: str) -> Session | None:
    """Session ``name`` as a role of a declared lease that is not open yet, opening that lease."""
    failure: NoSession | None = None
    for lease_name, config in list(_lease_configs.items()):
        group = opened_members(lease_name)
        if group is None:
            known = getattr(config, "roles", None)
            if known is not None and name not in known:
                continue
            try:
                group = open_declared(lease_name)
            except NoSession as e:
                failure = failure or NoSession(
                    f"no Jumpstarter session '{name}' (a role of lease '{lease_name}'?): {e}"
                )
                continue
        if name in group.roles:
            return group.roles[name]
        if name in group.absent:
            raise NoSession(f"role '{name}' of lease '{lease_name}' has no exporter")
    if failure is not None:
        raise failure
    return None


def members(name: str | None = None) -> MemberLease:
    """The lease with members a keyword means: ``name``, else the only one open or declared."""
    with _lock:
        if in_member_shell():
            return shell_members()
        if name:
            return open_declared(name)
        opened_now = open_leases()
        if len(opened_now) == 1:
            return opened_now[0]
        declared = list(_lease_configs)
        if len(opened_now) > 1 or len(declared) > 1:
            known = ", ".join(sorted({g.name for g in opened_now} | set(declared)))
            raise JumpstarterRobotError(f"several leases with members are known ({known}); name one with lease=")
        if len(declared) == 1:
            return open_declared(declared[0])
        raise NoSession(
            "no lease with members is open: call `Acquire Lease    template=...`, declare one with the "
            "Lease library, or run inside `jmp shell` on a lease with members"
        )


def names() -> list[str]:
    with _lock:
        return sorted(set(_sessions) | set(_factories))


def default_name() -> str:
    return _default


# Switch Session lasts for the suite that called it (and its children), like
# Set Library Search Order: (suite id, the default it replaced), innermost last.
_switches: list[tuple[str | None, str]] = []


def default_switched() -> bool:
    """Whether `Switch Session` chose the default session explicitly."""
    return bool(_switches)


def set_default(name: str, suite: str | None = None) -> str:
    """Make ``name`` the session keywords use when none is given; returns the previous one.

    With ``suite``, the switch ends with that suite (see `end_suite`);
    without, it lasts until `reset`.
    """
    global _default
    with _lock:
        previous, _default = _default, name
        _switches.append((suite, previous))
        return previous


def end_suite(suite: str) -> None:
    """Undo the switches ``suite`` made; idempotent, as several listeners call it."""
    global _default
    with _lock:
        for index, (owner, previous) in enumerate(_switches):
            if owner == suite:
                _default = previous
                del _switches[index:]
                return


# Config of declared sessions by name, so Acquire Lease for a session declared
# by a Session library uses its client config, duration and the rest.
_configs: dict[str, Any] = {}


def register_config(name: str, config: Any) -> None:
    with _lock:
        _configs[name] = config


def unregister_config(name: str, config: Any) -> None:
    with _lock:
        if _configs.get(name) is config:
            _configs.pop(name, None)


def registered_config(name: str) -> Any | None:
    """The config session ``name`` was declared with, if any."""
    with _lock:
        return _configs.get(name)


LEASE_END_POLICIES = ("fatal", "fail")
_lease_end_policy = "fatal"
_lease_end_policy_set = False
_session_policies: dict[str, str] = {}


def lease_end_policy(session: str | None = None) -> str:
    """``fatal`` stops the whole run when a lease ends; ``fail`` fails the keyword only.

    A policy declared for ``session`` wins over the run's.
    """
    with _lock:
        return _session_policies.get(session or "", _lease_end_policy)


def set_lease_end_policy(policy: str, session: str | None = None) -> None:
    """Set the run's lease end policy, or with ``session`` that session's.

    Only explicit settings call this, so a later library import without
    ``on_lease_end`` never resets it; a conflicting second setting wins
    with a warning.
    """
    global _lease_end_policy, _lease_end_policy_set
    policy = policy.lower()
    if policy not in LEASE_END_POLICIES:
        raise ValueError(f"on_lease_end must be 'fatal' or 'fail', not '{policy}'")
    with _lock:
        if session is not None:
            previous = _session_policies.get(session)
            _session_policies[session] = policy
            where = f"session '{session}'"
        else:
            previous = _lease_end_policy if _lease_end_policy_set else None
            _lease_end_policy, _lease_end_policy_set = policy, True
            where = "the run"
    if previous is not None and previous != policy:
        logger.warning("on_lease_end for %s changed from '%s' to '%s'", where, previous, policy)


def end_run() -> None:
    """Forget the lease end policies, which last for one Robot run; idempotent."""
    global _lease_end_policy, _lease_end_policy_set
    with _lock:
        _session_policies.clear()
        _lease_end_policy, _lease_end_policy_set = "fatal", False


def reset() -> None:
    """Close every session and forget factories, configs, switches and lease end policies."""
    global _default
    try:
        close_all()
    finally:
        with _lock:
            _groups.clear()
            _lease_configs.clear()
            _factories.clear()
            _declarations.clear()
            _configs.clear()
            _switches.clear()
            _default = DEFAULT_SESSION
            end_run()


atexit.register(close_all)
