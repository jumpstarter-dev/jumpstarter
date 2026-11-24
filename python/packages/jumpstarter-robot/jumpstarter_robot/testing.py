"""Helpers for testing Robot Framework suites without a controller.

Run suites in-process with ``robot.run()`` against a client served by
``jumpstarter.common.utils.serve()``::

    with serve(MockPower()) as client, use_client(client):
        robot.run("tests/power.robot")

A lease with members is a client for each role, and its forwards::

    with serve(Phone()) as phone, serve(HeadUnit()) as headunit:
        with use_members({"phone": phone, "headunit": headunit}, forwards=[Forward("bt", state="Listening")]):
            robot.run("tests/pairing.robot")
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from typing import Any

from . import context, sessions
from jumpstarter.client import DriverClient
from jumpstarter.client.lease import LeaseMembers, LostMember
from jumpstarter.utils.env import ExporterMetadata


def reset() -> None:
    """Return the module-level state to a fresh run: no sessions, factories or scoped resources.

    Sessions and scoped resources are shared by every library instance of a
    run, so tests that run several suites in one process call this between them.
    """
    context.end_run()
    sessions.reset()


@contextmanager
def use_client(
    client: DriverClient,
    session: str = sessions.DEFAULT_SESSION,
    *,
    exporter: str = "test",
    labels: dict[str, str] | None = None,
) -> Generator[sessions.Session]:
    """Make ``client`` the connected session ``session`` while the block runs."""
    opened = sessions.install(sessions.Session.from_client(client, session, exporter=exporter, labels=labels))
    try:
        yield opened
    finally:
        sessions.close(session)


def lease_members(
    clients: Mapping[str, DriverClient | LostMember | None],
    *,
    forwards: Iterable[Any] = (),
    exporters: Mapping[str, str] | None = None,
    labels: Mapping[str, Mapping[str, str]] | None = None,
    lease_name: str | None = "lease-members",
) -> LeaseMembers:
    """The members of a lease, as ``lease.connect()`` gives them, from a client for each role.

    A role whose client is None has no exporter, and a ``LostMember`` stands
    for a role that lost its exporter. ``forwards`` are ``Forward`` objects
    (``Forward("bt", state="Listening")``). ``exporters`` and ``labels`` name
    the exporter of a role; it is ``<role>-exporter`` otherwise.
    """
    metadata = {
        role: None
        if client is None
        else ExporterMetadata(
            name=(exporters or {}).get(role, f"{role}-exporter"),
            labels=dict((labels or {}).get(role, {})),
            lease=lease_name,
        )
        for role, client in clients.items()
    }
    return LeaseMembers(dict(clients), metadata, {forward.name: forward for forward in forwards})


@contextmanager
def use_members(
    clients: Mapping[str, DriverClient | LostMember | None],
    lease: str = "lease",
    *,
    forwards: Iterable[Any] = (),
    exporters: Mapping[str, str] | None = None,
    labels: Mapping[str, Mapping[str, str]] | None = None,
    lease_name: str | None = "lease-members",
) -> Generator[sessions.MemberLease]:
    """Make ``clients`` the roles of the connected lease with members ``lease`` while the block runs."""
    members = lease_members(clients, forwards=forwards, exporters=exporters, labels=labels, lease_name=lease_name)
    opened = sessions.install_members(sessions.MemberLease.from_members(lease, members, lease_name=lease_name))
    try:
        yield opened
    finally:
        sessions.close_members(lease)


@contextmanager
def use_session_factory(
    *,
    lease: Callable[..., sessions.Session] | None = None,
    local: Callable[..., sessions.Session] | None = None,
    shell: Callable[..., sessions.Session] | None = None,
    members: Callable[..., sessions.MemberLease] | None = None,
    members_shell: Callable[..., sessions.MemberLease] | None = None,
) -> Generator[None]:
    """Replace how leases, local exporters or the shell are opened while the block runs.

    ``members`` opens a lease with members, and ``members_shell`` the ``jmp
    shell`` on one.
    """
    saved = sessions.open_lease, sessions.open_local, sessions.open_shell
    saved_members = sessions.open_members, sessions.open_members_shell
    if lease is not None:
        sessions.open_lease = lease
    if local is not None:
        sessions.open_local = local
    if shell is not None:
        sessions.open_shell = shell
    if members is not None:
        sessions.open_members = members
    if members_shell is not None:
        sessions.open_members_shell = members_shell
    try:
        yield
    finally:
        sessions.open_lease, sessions.open_local, sessions.open_shell = saved
        sessions.open_members, sessions.open_members_shell = saved_members
        sessions.close_all()
