"""``Lease``: declare one lease with members, whose roles are sessions.

A lease template names several exporters by role (a phone and a head unit)
and what connects them (its forwards). One import declares the lease, and
each role is then a session named after it::

    Library    jumpstarter_robot.Jumpstarter
    Library    jumpstarter_robot.Lease    headunit-phone    AS    lease.bench
    Library    jumpstarter_robot.Driver    power    session=phone    AS    phone.power
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import context, sessions
from .errors import JumpstarterRobotError, mapped_errors
from .naming import title
from .session_library import duration_of, in_run, text
from jumpstarter.config.env import JMP_LEASE, JUMPSTARTER_HOST


def role_list(value: Any) -> tuple[str, ...]:
    """Role names from a list or from text separated by commas or spaces."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    return tuple(role for role in (str(item).strip() for item in value) if role)


def role_selectors(selectors: Any, named: Mapping[str, Any]) -> dict[str, str]:
    """Selectors by role, from a dictionary (``selectors=``) and from ``role=selector`` arguments."""
    found: dict[str, str] = {}
    if selectors is not None and not isinstance(selectors, Mapping):
        if text(selectors) is not None:
            raise JumpstarterRobotError(
                "selectors must be a dictionary of role and selector (&{SELECTORS}); "
                "for one role, give role=selector, such as phone=device=pixel"
            )
        selectors = None
    for role, selector in {**(selectors or {}), **named}.items():
        if (selector := text(selector)) is not None:
            found[str(role)] = selector
    return found


@dataclass
class LeaseConfig:
    """How to open one lease with members; the first source that applies wins.

    Inside ``jmp shell`` on a lease with members the shell's lease is always
    used; then an existing lease: the lease name (or ``JMP_LEASE``), else the
    active lease of this client from the same template. Opening on its own
    never acquires a lease: ``Acquire Lease`` does.
    """

    name: str
    template: str | None = None
    without: tuple[str, ...] = ()
    selectors: dict[str, str] = field(default_factory=dict)
    lease_name: str | None = None
    config: str | None = None
    duration: timedelta | None = None
    acquisition_timeout: timedelta | None = None
    release_grace: float = 1.0
    reuse_lease: bool = True
    config_dir: Path | None = None
    on_lease_end: str | None = None
    # the roles of the lease, once it has been opened: what `sessions.get` looks a session name up in
    roles: list[str] | None = None

    @property
    def declaration(self) -> tuple:
        """What this config connects to; two configs for the same target compare equal."""
        return (
            self.template,
            self.without,
            tuple(sorted(self.selectors.items())),
            self.lease_name,
            self.config,
            str(self.config_dir) if self.config_dir else None,
        )

    def open(self) -> sessions.MemberLease:
        """Connect when a keyword first needs a role; this attaches to a lease, never acquires one."""
        return self.open_lease(acquire=False)

    def open_lease(self, **overrides: Any) -> sessions.MemberLease:
        if sessions.in_member_shell():
            group = sessions.open_members_shell(sessions.SHELL_LEASE)
        elif os.environ.get(JUMPSTARTER_HOST):
            raise sessions.NoSession(
                f"lease '{self.name}': this jmp shell holds one exporter, not a lease with members; "
                "start the shell on the lease template, or run outside it"
            )
        else:
            values = {
                "config": self.config,
                "config_dir": self.config_dir,
                "template": self.template,
                "without": self.without,
                "member_selectors": self.selectors,
                "lease_name": self.lease_name,
                "duration": self.duration,
                "acquisition_timeout": self.acquisition_timeout,
                "release_grace": self.release_grace,
                "reuse_lease": self.reuse_lease,
            }
            values.update({k: v for k, v in overrides.items() if v is not None})
            if in_run():
                from robot.api import logger

                target = values["lease_name"] or os.environ.get(JMP_LEASE) or f"the template {values['template']}"
                verb = "leasing" if values.get("acquire", True) else "attaching to a lease for"
                logger.console(f"Jumpstarter: {verb} {target} ...")
            group = sessions.open_members(self.name, **values)
        self.roles = group.role_names
        if self.on_lease_end:
            for role in group.roles:
                sessions.set_lease_end_policy(self.on_lease_end, session=role)
        return group


def lease_config(
    template: Any = None,
    *,
    name: Any = None,
    without: Any = None,
    selectors: Any = None,
    member_selectors: Mapping[str, Any] | None = None,
    lease_name: Any = None,
    config: Any = None,
    duration: Any = None,
    acquisition_timeout: Any = None,
    release_grace: Any = "1 s",
    reuse_lease: bool = True,
) -> LeaseConfig:
    from robot.utils import timestr_to_secs

    template = text(template)
    lease = text(name) or template or text(lease_name)
    if lease is None:
        raise JumpstarterRobotError("a lease with members needs a template, or the lease_name of a lease to attach to")
    return LeaseConfig(
        name=lease,
        template=template,
        without=role_list(without),
        selectors=role_selectors(selectors, member_selectors or {}),
        lease_name=text(lease_name),
        config=text(config),
        duration=duration_of(duration),
        acquisition_timeout=duration_of(acquisition_timeout),
        release_grace=timestr_to_secs(release_grace),
        reuse_lease=reuse_lease,
    )


class Lease:
    """Declares one lease with members: several exporters leased together, by role.

    ``template`` is the lease template to lease from. It names the roles, the
    exporters each role may get, and the forwards between them. Each role
    that has an exporter is a session named after the role, so every keyword
    and library that takes ``session`` takes a role: ``session=phone`` on a
    `Driver` library, ``Get Driver``, ``Open ADB Device``, ``Start Appium``.

    | Library | jumpstarter_robot.Lease | headunit-phone | AS | lease.bench |
    | Library | jumpstarter_robot.Lease | headunit-phone | without=camera | phone=model=pixel-9 | duration=1 hour |

    ``without`` leaves optional roles out (a list, or names separated by
    commas). ``role=selector`` narrows one role to exporters that also match
    that selector; ``selectors`` takes the same as a dictionary, for a role
    whose name is an argument of this library. ``duration`` defaults to the
    template's. ``name`` is how keywords name this lease (``lease=``) when a
    suite has several; it defaults to the template.

    The lease opens the first time a keyword needs one of its roles, from the
    first of: the ``jmp shell`` on a lease with members the run is inside, an
    existing lease (``lease_name`` or ``JMP_LEASE``, else the active lease of
    client config ``config`` from the same template, without the same
    roles). It never acquires a lease: ``Acquire Lease`` does, for the whole
    lease at once, and ``Release Lease`` releases it. A lease that was
    attached to is kept.

    A lease that is attached to may be degraded: a role that lost its
    exporter is still a session, and its keywords fail with the role and the
    reason, while the other roles stay usable. See ``Role Should Be Bound``
    and ``Get Lost Roles``. The forwards of the lease are read with the
    forward keywords, such as ``Wait Until Forward Is Listening``.

    ``on_lease_end`` is ``fatal`` (stop the run) or ``fail`` (fail the
    keyword) when the lease ends; it defaults to the run's policy.
    """

    ROBOT_LIBRARY_SCOPE = "GLOBAL"
    ROBOT_LISTENER_API_VERSION = 3

    def __init__(
        self,
        template: str | None = None,
        name: str | None = None,
        without: Any = None,
        lease_name: str | None = None,
        config: str | None = None,
        duration: str | None = None,
        acquisition_timeout: str | None = None,
        release_grace: str = "1 s",
        reuse_lease: bool = True,
        on_lease_end: str | None = None,
        selectors: Any = None,
        **member_selectors: str,
    ):
        self.ROBOT_LIBRARY_LISTENER = self
        self.config = lease_config(
            template,
            name=name,
            without=without,
            selectors=selectors,
            member_selectors=member_selectors,
            lease_name=lease_name,
            config=config,
            duration=duration,
            acquisition_timeout=acquisition_timeout,
            release_grace=release_grace,
            reuse_lease=reuse_lease,
        )
        self.name = self.config.name
        self.on_lease_end = text(on_lease_end)
        if self.on_lease_end and self.on_lease_end.lower() not in sessions.LEASE_END_POLICIES:
            raise ValueError(f"on_lease_end must be 'fatal' or 'fail', not '{self.on_lease_end}'")
        self.config.on_lease_end = self.on_lease_end
        setattr(self, context.LEASE_MARKER, self.name)
        self._declare()
        words = title(self.name)
        self._keywords = {
            f"Connect {words} Lease": self._connect,
            f"Release {words} Lease": self._release,
        }

    def get_keyword_names(self) -> list[str]:
        return list(self._keywords)

    def get_keyword_arguments(self, name: str) -> list[str]:
        return []

    def get_keyword_documentation(self, name: str) -> str:
        if name.startswith("Connect"):
            return (
                f"Attach to the ``{self.name}`` lease now and return its name; it otherwise opens when a "
                "keyword first needs one of its roles. This never acquires a lease: ``Acquire Lease`` does."
            )
        if name.startswith("Release"):
            return f"Disconnect every role of the ``{self.name}`` lease, releasing the lease if it was acquired here."
        return Lease.__doc__ or ""

    def run_keyword(self, name: str, args: list[Any], named: dict[str, Any] | None = None) -> Any:
        return self._keywords[name]()

    def _connect(self) -> str | None:
        with sessions.lock(), mapped_errors(f"Connect {title(self.name)} Lease"):
            return sessions.open_declared(self.name).lease_name

    def _release(self) -> None:
        sessions.close_members(self.name)

    def _declare(self) -> None:
        sessions.register_lease(self.name, self.config)

    def start_suite(self, data, result) -> None:
        # this instance serves a later suite with the same import too; see Session.start_suite
        self._declare()

    def end_test(self, data, result) -> None:
        context.end_test()

    def end_suite(self, data, result) -> None:
        context.end_suite(data.id)

    def close(self) -> None:
        context.end_run()
        sessions.unregister_lease(self.name, self.config)
        sessions.close_members(self.name)
