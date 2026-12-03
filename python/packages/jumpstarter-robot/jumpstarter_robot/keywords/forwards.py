"""Keywords for the forwards of a lease with members.

A forward connects a port on one member of a lease to a port on another: the
Bluetooth radios of a phone and a head unit, or a TCP port of a gateway and a
port inside a device. The lease template has them, the exporters carry the
bytes, and a suite only checks that a forward is up before it relies on it.

A forward is ``Pending``, ``Listening``, ``Connected``, ``Failed`` or
``Disabled``. ``Listening`` and ``Connected`` are the states a test can use.
``Failed`` has a cause. ``Disabled`` is not a failure of the lab: one of the
forward's members is not in this lease, so there is nothing to connect.
"""

from __future__ import annotations

from html import escape
from typing import Any

from robot.api import Failure, SkipExecution, logger
from robot.api.deco import keyword
from robot.utils import DotDict, timestr_to_secs

from .. import sessions
from ..errors import mapped_errors
from jumpstarter.client.exceptions import ForwardError

USABLE = ("Listening", "Connected")
ON_DISABLED = ("fail", "skip", "pass")


def find_forward(name: str, lease: str | None = None) -> tuple[sessions.MemberLease, Any]:
    """The lease and its forward ``name``; call inside ``mapped_errors``."""
    group = sessions.members(lease or None)
    forward = group.forwards.get(name)
    if forward is None:
        known = ", ".join(group.forwards) or "none"
        raise Failure(f"lease {group.lease_name or group.name} has no forward '{name}' (forwards: {known})")
    return group, forward


def describe(forward: Any) -> DotDict:
    """A forward as Robot Framework data, read once."""
    state = forward.state
    return DotDict(
        name=forward.name,
        state=state,
        message=forward.message or "",
        endpoints=[str(endpoint) for endpoint in forward.endpoints],
        ends=[DotDict(member=end.member_name, state=end.state, message=end.message or "") for end in forward.ends],
    )


def _where(group: sessions.MemberLease) -> str:
    return f" of lease {group.lease_name}" if group.lease_name else ""


def _check_on_disabled(on_disabled: str) -> str:
    normal = str(on_disabled).lower()
    if normal not in ON_DISABLED:
        raise ValueError(f"on_disabled must be one of {', '.join(ON_DISABLED)}, not '{on_disabled}'")
    return normal


def _disabled(name: str, group: sessions.MemberLease, message: str | None, on_disabled: str) -> None:
    """A Disabled forward: fail, skip the test, or pass, as the keyword was told."""
    text = f"forward '{name}'{_where(group)} is disabled"
    if message:
        text += f": {message}"
    if on_disabled == "skip":
        raise SkipExecution(text)
    if on_disabled == "fail":
        raise Failure(text)
    logger.info(text)


def _failed(name: str, group: sessions.MemberLease, message: str | None) -> Failure:
    text = f"forward '{name}'{_where(group)} failed"
    return Failure(f"{text}: {message}" if message else text)


class ForwardKeywords:
    """Read and wait for the forwards of a lease with members."""

    @keyword
    def get_forward(self, name: str, lease: str | None = None) -> DotDict:
        """Return the forward ``name`` of the lease: its state, message, endpoints and ends.

        ``state`` is ``Pending``, ``Listening``, ``Connected``, ``Failed``
        or ``Disabled``; ``message`` is the cause of ``Failed`` or
        ``Disabled``, else empty. ``endpoints`` are the ports the forward
        connects, as ``role.port``. ``ends`` is what each exporter reported
        last: ``member``, ``state`` and ``message``.

        ``lease`` names the lease when the suite has several.

        | ${bt}= | Get Forward | bt |
        | Log | ${bt.state} between ${bt.endpoints}[0] and ${bt.endpoints}[1] |
        """
        with sessions.lock(), mapped_errors("Get Forward"):
            return describe(find_forward(name, lease)[1])

    @keyword
    def get_forward_state(self, name: str, lease: str | None = None) -> str:
        """Return the state of the forward ``name``, read from the lease now."""
        with sessions.lock(), mapped_errors("Get Forward State"):
            return find_forward(name, lease)[1].state

    @keyword
    def get_forward_message(self, name: str, lease: str | None = None) -> str:
        """Return why the forward ``name`` is ``Failed`` or ``Disabled``; empty when there is no cause."""
        with sessions.lock(), mapped_errors("Get Forward Message"):
            return find_forward(name, lease)[1].message or ""

    @keyword
    def get_forward_endpoints(self, name: str, lease: str | None = None) -> list[str]:
        """Return the ports the forward ``name`` connects, each as ``role.port``."""
        with sessions.lock(), mapped_errors("Get Forward Endpoints"):
            return [str(endpoint) for endpoint in find_forward(name, lease)[1].endpoints]

    @keyword
    def list_forwards(self, lease: str | None = None) -> list[DotDict]:
        """List the forwards of the lease, as `Get Forward` returns them, and log them as a table."""
        with sessions.lock(), mapped_errors("List Forwards"):
            found = [describe(forward) for forward in sessions.members(lease or None).forwards.values()]
        rows = "".join(
            f"<tr><td>{escape(f.name)}</td><td>{escape(' - '.join(f.endpoints))}</td>"
            f"<td>{escape(f.state)}</td><td>{escape(f.message)}</td></tr>"
            for f in found
        )
        logger.info(f"<table><tr><th>forward</th><th>endpoints</th><th>state</th><th>message</th></tr>{rows}</table>",
                    html=True)
        return found

    @keyword
    def forward_should_be_listening(self, name: str, lease: str | None = None, on_disabled: str = "fail") -> None:
        """Fail unless the forward ``name`` is up: ``Listening`` or ``Connected``.

        A ``Failed`` forward fails with its cause, and a ``Pending`` one
        with its state: use `Wait Until Forward Is Listening` to give it
        time. ``on_disabled`` says what a ``Disabled`` forward does:
        ``fail`` (the default), ``skip`` the test, or ``pass``.

        | Forward Should Be Listening | bt |
        | Forward Should Be Listening | wifi | on_disabled=skip |
        """
        on_disabled = _check_on_disabled(on_disabled)
        with sessions.lock(), mapped_errors("Forward Should Be Listening"):
            group, forward = find_forward(name, lease)
            state, message = forward.state, forward.message
        if state in USABLE:
            return
        if state == "Disabled":
            return _disabled(name, group, message, on_disabled)
        if state == "Failed":
            raise _failed(name, group, message)
        raise Failure(f"forward '{name}'{_where(group)} is {state}, not Listening")

    @keyword
    def wait_until_forward_is_listening(
        self, name: str, timeout: str = "60 s", lease: str | None = None, on_disabled: str = "fail"
    ) -> str:
        """Wait until the forward ``name`` is ``Listening`` or ``Connected``; returns the state.

        Call it before a test relies on the connection, and again after
        something that interrupts it, such as a device that restarts.

        It stops at once for a forward that cannot come up: a ``Failed``
        forward fails with its cause, and a ``Disabled`` one does what
        ``on_disabled`` says: ``fail`` (the default), ``skip`` the test, or
        ``pass``, which returns ``Disabled``. A forward that is still
        ``Pending`` after ``timeout`` fails.

        | Wait Until Forward Is Listening | bt | timeout=2 min |
        """
        on_disabled = _check_on_disabled(on_disabled)
        seconds = timestr_to_secs(timeout)
        # not under sessions.lock(): a wait must not hold up keywords of other threads
        with mapped_errors("Wait Until Forward Is Listening"):
            group, forward = find_forward(name, lease)
            try:
                forward.wait_listening(timeout=seconds)
            except ForwardError as e:
                if e.state == "Disabled":
                    _disabled(name, group, e.cause, on_disabled)
                    return "Disabled"
                raise _failed(name, group, e.cause) from e
            except TimeoutError as e:
                # a forward without a lease to read does not name its lease
                text = str(e).replace(f"forward '{name}' is", f"forward '{name}'{_where(group)} is", 1)
                raise Failure(text) from e
            return forward.state

    @keyword
    def forward_should_be_disabled(self, name: str, lease: str | None = None) -> str:
        """Fail unless the forward ``name`` is ``Disabled``; returns why it is.

        A forward is disabled when one of its members is not in this lease,
        for example an optional role that was left out with ``without``.
        """
        with sessions.lock(), mapped_errors("Forward Should Be Disabled"):
            group, forward = find_forward(name, lease)
            state, message = forward.state, forward.message
        if state != "Disabled":
            raise Failure(f"forward '{name}'{_where(group)} is {state}, not Disabled")
        return message or ""
