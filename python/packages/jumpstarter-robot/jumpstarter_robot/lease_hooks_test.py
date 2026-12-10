"""Acquire Lease against exporters with a slow beforeLease hook, for a lease with members.

The client code under test is the real one: `Lease` and `MembersLease` poll,
dial, serve the lease on a local socket and connect with gRPC to exporter
sessions served in this process. Only the controller and the router are a
stand-in, `HookLab`, which does what they and the exporters do during a
beforeLease hook:

- a lease of one exporter is Ready when it is bound, before the hook ends;
- a lease with members is Ready once the hooks of its members are complete;
- the exporter reports ``BEFORE_LEASE_HOOK`` and holds each connection of the
  lease until the hook ends, and gRPC gives up on a connection that gets no
  answer in its connect timeout (20 s; here shortened, see `short_connect_timeout`);
- the exporter takes the instructions of its forwards only after its hook, so
  the controller fails a forward whose end sends no report in its report time
  limit, and the report after the hook removes the failure (JEP-0016);
- a hook that fails with ``onFailure: endLease`` reports
  ``BEFORE_LEASE_HOOK_FAILED`` and the exporter releases the lease a moment later.

The library's waits are scaled down (`fast_client`), and the lab's hooks
outlast every one of them: the polls, the Dial backoff, the connect timeout and
the report time limit.

The lab also serves a lease of one exporter (`Lease Of One Exporter`). Its
cases are not run here yet: such a lease waits for the hook only once
`Lease.connect_async` does, as `jmp shell` does since #1448.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import grpc
import pytest
from anyio.from_thread import start_blocking_portal
from google.protobuf import duration_pb2
from jumpstarter_driver_composite.driver import Composite
from jumpstarter_driver_power.driver import MockPower
from jumpstarter_protocol import client_pb2, kubernetes_pb2

from . import sessions
from .conftest import write
from jumpstarter.client import lease as core_lease
from jumpstarter.client._members_testing import forward_pb, forward_status_pb, members_lease_pb
from jumpstarter.client.grpc import Lease as LeaseModel
from jumpstarter.client.grpc import LeaseList, LeaseTemplate
from jumpstarter.client.lease import Lease, LeaseMembers, MembersLease
from jumpstarter.common import ExporterStatus
from jumpstarter.exporter import Session as ExporterSession
from jumpstarter.streams.common import forward_stream

# The library's own waits run this much faster: a 5 s poll takes 0.05 s.
SCALE = 0.01
# Stand-ins for the controller's report time limit of a forward (60 s) and the moment that an
# exporter takes to report its forward once its hook has ended, less than a poll as it is for real.
REPORT_TIME_LIMIT = 0.5
REPORT_DELAY = 0.02
# A hook outlasts all of them, and the connect timeout of about a second (`short_connect_timeout`).
HOOK = 4.0
# The exporter releases the lease this long after a hook that failed with onFailure: endLease.
RELEASE_DELAY = 0.2
HEADUNIT, PHONE = "rack3-hu-2", "rack3-phone-4"
# The statuses of an exporter that holds the connections of a lease: it has not started it yet, or its hook runs.
HOLDING = (ExporterStatus.AVAILABLE, ExporterStatus.BEFORE_LEASE_HOOK)


def condition(type, status, reason="", message=""):
    return kubernetes_pb2.Condition(type=type, status=status, reason=reason, message=message)


@dataclass
class Hook:
    """The beforeLease hook of one exporter: how long it runs, and whether it fails (``onFailure: endLease``)."""

    seconds: float = HOOK
    fails: bool = False


@dataclass
class LabLease:
    name: str
    members: bool
    exporter: str | None
    created: float
    deleted: float | None = None
    ended: float | None = None


@dataclass
class HookLab:
    """The controller, the router and what the exporters report, for leases whose exporters run a hook."""

    hooks: dict[str, Hook]
    paths: dict[str, str]
    leases: dict[str, LabLease] = field(default_factory=dict)
    events: list[str] = field(default_factory=list)
    held: int = 0  # connections that an exporter held during its hook

    def log(self, lease: LabLease, text: str) -> None:
        self.events.append(f"{time.monotonic() - lease.created:6.2f}s {lease.name}: {text}")

    # ---- what the exporters report ----

    def since(self, lease: LabLease) -> float:
        return time.monotonic() - lease.created

    def status(self, lease: LabLease, exporter: str) -> ExporterStatus:
        """The status of ``exporter`` in ``lease``; it starts the lease a moment after the bind."""
        t, hook = self.since(lease), self.hooks.get(exporter)
        if lease.deleted is not None or lease.ended is not None:
            return ExporterStatus.AVAILABLE
        if t < 0.05:
            return ExporterStatus.AVAILABLE
        if hook is None or t >= 0.05 + hook.seconds:
            if hook is not None and hook.fails:
                return ExporterStatus.BEFORE_LEASE_HOOK_FAILED
            return ExporterStatus.LEASE_READY
        return ExporterStatus.BEFORE_LEASE_HOOK

    def hook_end(self, exporter: str) -> float:
        hook = self.hooks.get(exporter)
        return 0.05 + (hook.seconds if hook is not None else 0.0)

    def released(self, lease: LabLease, exporter: str) -> bool:
        hook = self.hooks.get(exporter)
        return hook is not None and hook.fails and self.since(lease) >= self.hook_end(exporter) + RELEASE_DELAY

    # ---- the controller ----

    def create(self, *, members: bool, exporter: str | None = None) -> LabLease:
        lease = LabLease(f"lease-{len(self.leases) + 1}", members, exporter, time.monotonic())
        self.leases[lease.name] = lease
        self.log(lease, "created")
        return lease

    def read(self, name: str) -> LeaseModel:
        lease = self.leases[name]
        if not lease.members:
            assert lease.exporter is not None
            if lease.ended is None and self.released(lease, lease.exporter):
                lease.ended = time.monotonic()
                self.log(lease, "released by its exporter (onFailure: endLease)")
            pb = client_pb2.Lease(
                name=f"namespaces/default/leases/{name}",
                client="namespaces/default/clients/me",
                exporter=f"namespaces/default/exporters/{lease.exporter}",
                selector="board=hu",
                duration=duration_pb2.Duration(seconds=1800),  # ty: ignore[missing-attribute]
                # A lease of one exporter is Ready at the bind, before the hook has ended.
                conditions=[condition("Pending", "False", "Bound"), condition("Ready", "True", "Ready")],
            )
            if lease.ended is not None:
                pb.effective_end_time.GetCurrentTime()
            return LeaseModel.from_protobuf(pb)
        return LeaseModel.from_protobuf(self._members_pb(lease))

    def _members_pb(self, lease: LabLease):
        t = self.since(lease)
        statuses = []
        lost = []
        for role, exporter in (("phone", PHONE), ("headunit", HEADUNIT)):
            if self.released(lease, exporter):
                lost.append(role)
                statuses.append(
                    client_pb2.LeaseMemberStatus(
                        name=role,
                        state=client_pb2.LEASE_MEMBER_STATE_LOST,
                        exporter=f"namespaces/default/exporters/{exporter}",
                        reason="ExporterReleased",
                        message=f"exporter {exporter} released the lease",
                    )
                )
            else:
                statuses.append(
                    client_pb2.LeaseMemberStatus(
                        name=role,
                        state=client_pb2.LEASE_MEMBER_STATE_BOUND,
                        exporter=f"namespaces/default/exporters/{exporter}",
                    )
                )
        waiting = [role for role, e in (("phone", PHONE), ("headunit", HEADUNIT)) if self.status(lease, e) in (
            ExporterStatus.AVAILABLE, ExporterStatus.BEFORE_LEASE_HOOK)]
        failed_hooks = [role for role, e in (("phone", PHONE), ("headunit", HEADUNIT)) if self.status(lease, e) ==
                        ExporterStatus.BEFORE_LEASE_HOOK_FAILED]
        # The ends: each exporter reports a moment after its hook ended, not before.
        reported = {role: t >= self.hook_end(e) + REPORT_DELAY and not self.hooks.get(e, Hook()).fails
                    for role, e in (("phone", PHONE), ("headunit", HEADUNIT))}
        ends = [(role, "Ready" if reported[role] else "Pending") for role in ("headunit", "phone")]
        if all(reported.values()):
            forward = forward_status_pb("bt", "Listening", ends=ends)
            forwards_ready = condition("ForwardsReady", "True", "ForwardsReady")
        elif t >= REPORT_TIME_LIMIT:
            silent = " and ".join(f"`{role}`" for role, done in reported.items() if not done)
            message = f"Role {silent} sent no report in 1m0s after the setup instruction"
            forward = forward_status_pb("bt", "Failed", message, ends=ends)
            forwards_ready = condition("ForwardsReady", "False", "ForwardFailed", f"Failed forwards: `bt` ({message})")
        else:
            forward = forward_status_pb("bt", "Pending", "Waiting for the setup of roles", ends=ends)
            forwards_ready = condition("ForwardsReady", "False", "ForwardsPending", "Waiting for forwards: `bt`")
        conditions = [condition("Pending", "False", "Bound"), forwards_ready]
        if lost:
            names = ", ".join(f"`{role}` (ExporterReleased)" for role in lost)
            conditions += [
                condition("Degraded", "True", "MemberLost", f"Lost roles: {names}"),
                condition("Ready", "False", "MemberLost", f"Lost roles: {names}"),
            ]
        elif failed_hooks:
            roles = ", ".join(f"`{role}`" for role in failed_hooks)
            conditions.append(condition("Ready", "False", "BeforeLeaseHookFailed",
                                        f"The beforeLease hook failed for roles: {roles}"))
        elif waiting:
            roles = ", ".join(f"`{role}`" for role in waiting)
            conditions.append(condition("Ready", "False", "BeforeLeaseHook",
                                        f"Waiting for the beforeLease hook of roles: {roles}"))
        elif forward.state == client_pb2.LEASE_FORWARD_STATE_FAILED:
            conditions.append(condition("Ready", "False", "ForwardFailed", forwards_ready.message))
        else:
            conditions.append(condition("Ready", "True", "Ready", "The exporters of all members are ready"))
        if forward.state == client_pb2.LEASE_FORWARD_STATE_FAILED and not lost:
            conditions.append(condition("Degraded", "True", "ForwardFailed", forwards_ready.message))
        return members_lease_pb(
            name=lease.name,
            template="headunit-phone",
            statuses=statuses,
            conditions=conditions,
            forwards=[forward_pb()],
            forward_statuses=[forward],
        )

    def exporter_of(self, token: str) -> tuple[LabLease, str]:
        name, _, exporter = token.partition("/")
        return self.leases[name], exporter

    # ---- the client's view of all of it: the fake services that a real Lease calls ----

    def wire(self, lease: Lease, *, exporter: str | None = None) -> None:
        lab = self

        class Service:
            async def CreateLease(self, **kwargs):
                created = lab.create(members=isinstance(lease, MembersLease), exporter=exporter)
                return SimpleNamespace(name=created.name, deprecated_labels={})

            async def GetLeaseTemplate(self, *, name):
                return LeaseTemplate.from_protobuf(template_pb())

            async def GetExporter(self, *, name, timeout=None, **kwargs):
                held = lab.leases.get(lease.name or "")
                status = lab.status(held, name) if held is not None else ExporterStatus.AVAILABLE
                return SimpleNamespace(status=status, labels={"board": "hu"}, ports=[])

            async def DeleteLease(self, *, name, timeout=None):
                deleted = lab.leases[name]
                if deleted.deleted is None:
                    deleted.deleted = time.monotonic()
                    lab.log(deleted, "deleted by the client")

        class Controller:
            async def Dial(self, request, timeout=None):
                exporter_name = (
                    {"phone": PHONE, "headunit": HEADUNIT}[request.member_name]
                    if request.member_name
                    else lease.exporter_name
                )
                return SimpleNamespace(router_endpoint="lab", router_token=f"{request.lease_name}/{exporter_name}")

        async def get(*, timeout=None):
            return lab.read(lease.name or "")

        lease.svc = Service()  # ty: ignore[invalid-assignment]
        lease.controller = Controller()  # ty: ignore[invalid-assignment]
        lease.get = get


def template_pb():
    return client_pb2.LeaseTemplate(
        name="namespaces/default/leasetemplates/headunit-phone",
        members=[
            client_pb2.LeaseTemplateMember(member=client_pb2.LeaseMember(name="phone", selector="device-type=phone")),
            client_pb2.LeaseTemplateMember(
                member=client_pb2.LeaseMember(name="headunit", selector="device-type=headunit")
            ),
        ],
        forwards=[forward_pb()],
        default_duration=duration_pb2.Duration(seconds=1800),  # ty: ignore[missing-attribute]
    )


class LabConfig:
    """A client config whose leases are real `Lease` objects on `HookLab`."""

    def __init__(self, lab: HookLab):
        self.lab = lab
        self.metadata = SimpleNamespace(name="me", namespace="default")
        self.endpoint = "lab.example.com:443"

    async def list_leases(self, only_active=True):
        return LeaseList(leases=[], next_page_token=None)

    @staticmethod
    def _seconds(acquisition_timeout: timedelta | None) -> int:
        return int(acquisition_timeout.total_seconds()) if acquisition_timeout is not None else 7200

    @asynccontextmanager
    async def lease_async(
        self, selector, exporter_name, lease_name, duration, portal, acquisition_timeout=None, **kwargs
    ):
        lease = Lease(
            channel=Mock(),
            namespace="default",
            name=lease_name or None,
            selector=selector,
            duration=duration,
            portal=portal,
            allow=[],
            unsafe=True,
            release=not lease_name,
            client_name="me",
            acquisition_timeout=self._seconds(acquisition_timeout),
        )
        self.lab.wire(lease, exporter=HEADUNIT)
        async with lease:
            yield lease

    @asynccontextmanager
    async def lease_members_async(self, *, portal, template=None, lease_name=None, acquisition_timeout=None, **kw):
        lease = MembersLease(
            channel=Mock(),
            namespace="default",
            name=lease_name or None,
            template=template,
            duration=kw.get("duration"),
            members_class=LeaseMembers,
            portal=portal,
            allow=[],
            unsafe=True,
            release=not lease_name,
            client_name="me",
            acquisition_timeout=self._seconds(acquisition_timeout),
        )
        self.lab.wire(lease)
        async with lease:
            yield lease


@contextmanager
def served_exporters():
    """One exporter session for each exporter of the lab, on a Unix socket, as the router reaches it."""

    @asynccontextmanager
    async def serve(name):
        with ExporterSession(root_device=Composite(children={"power": MockPower()})) as session:
            async with session.serve_unix_async() as path:
                session.update_status(ExporterStatus.LEASE_READY)
                yield path

    with (
        start_blocking_portal() as portal, portal.wrap_async_context_manager(serve(HEADUNIT)) as headunit,
        portal.wrap_async_context_manager(serve(PHONE)) as phone,
    ):
        yield {HEADUNIT: headunit, PHONE: phone}


@pytest.fixture
def short_connect_timeout(monkeypatch):
    """gRPC gives up on a connection that gets no answer after its connect timeout: 20 s, here about 1 s.

    `grpc.min_reconnect_backoff_ms` is the floor of that timeout. Only the Unix socket
    of a lease is affected, which is the connection an exporter holds during its hook.
    """
    original = grpc.aio.secure_channel

    def secure_channel(target, credentials, options=None, *args, **kwargs):
        if str(target).startswith("unix://"):
            options = [*(options or []), ("grpc.min_reconnect_backoff_ms", 200)]
        return original(target, credentials, options, *args, **kwargs)

    monkeypatch.setattr(grpc.aio, "secure_channel", secure_channel)


@pytest.fixture
def fast_client(monkeypatch):
    """The library's polls and backoffs, scaled down. The lab's time and the acquisition timeout are not."""
    real_sleep = anyio.sleep
    monkeypatch.setattr(core_lease, "sleep", lambda seconds: real_sleep(seconds * SCALE))


@pytest.fixture
def lab(monkeypatch, short_connect_timeout, fast_client):
    with served_exporters() as paths:
        lab = HookLab(hooks={}, paths=paths)
        config = LabConfig(lab)
        monkeypatch.setattr(sessions, "load_client_config", lambda value, base_dir=None: config)

        @asynccontextmanager
        async def connect_router_stream(endpoint, token, stream, tls_config, grpc_options):
            # The router joins the client's stream to the exporter's. The exporter takes it only
            # once its beforeLease hook has ended: until then the client gets no answer at all.
            lease, exporter = lab.exporter_of(token)

            def holding():
                active = lease.deleted is None and lease.ended is None
                return active and lab.status(lease, exporter) in HOLDING

            if holding():
                lab.held += 1
                lab.log(lease, f"{exporter} holds a connection until its hook ends")
            while holding():
                await anyio.sleep(0.02)
            if lease.deleted is not None or lease.ended is not None:
                raise ConnectionError(f"lease {lease.name} is over")
            exporter_stream = await anyio.connect_unix(lab.paths[exporter])
            async with exporter_stream, forward_stream(stream, exporter_stream):
                yield

        monkeypatch.setattr(core_lease, "connect_router_stream", connect_router_stream)
        yield lab


SUITE = """
*** Settings ***
Library    jumpstarter_robot.Jumpstarter    release_grace=0 s

*** Test Cases ***
Lease Of One Exporter
    ${name}=    Acquire Lease    selector=board=hu    {options}
    Call Driver    power    on
    Release Lease

Lease With Members
    ${name}=    Acquire Lease    template=headunit-phone    {options}
    Call Driver    power    on    session=headunit
    Call Driver    power    on    session=phone
    Release Lease    lease=headunit-phone
"""


def run_one(tmp_path, run_robot, test: str, options: str = ""):
    path = write(tmp_path, "hooks.robot", SUITE.replace("{options}", options))
    return run_robot(path, test=test)


class TestSlowBeforeLeaseHook:
    """A beforeLease hook that outlasts every wait of the library ends in a usable lease."""

    @pytest.mark.parametrize(
        "test, hooks",
        [
            # One member with a slow hook, as a bench that powers its device on and waits for it to boot.
            ("Lease With Members", {HEADUNIT: Hook()}),
            ("Lease With Members", {HEADUNIT: Hook(), PHONE: Hook(HOOK / 2)}),
        ],
    )
    def test_the_lease_is_usable_after_the_hook(self, lab, tmp_path, run_robot, test, hooks):
        lab.hooks.update(hooks)
        started = time.monotonic()
        result = run_one(tmp_path, run_robot, test)
        events = "\n".join(lab.events)
        assert result.status(test) == "PASS", f"{result.message(test)}\n{events}"
        # One lease, used, and given back by the suite only after the hook.
        (lease,) = lab.leases.values()
        assert lease.deleted is not None and lease.deleted - lease.created >= HOOK, events
        assert time.monotonic() - started >= HOOK

    @pytest.mark.parametrize("test", ["Lease With Members"])
    def test_the_acquisition_timeout_bounds_the_wait(self, lab, tmp_path, run_robot, test):
        lab.hooks[HEADUNIT] = Hook(seconds=60.0)
        started = time.monotonic()
        result = run_one(tmp_path, run_robot, test, options="acquisition_timeout=2 s")
        elapsed = time.monotonic() - started
        assert result.status(test) == "FAIL"
        assert "acquisition time" in result.message(test), result.message(test)
        assert 2 <= elapsed < 10
        # The lease was given back: a lease that never became usable is not kept.
        (lease,) = lab.leases.values()
        assert lease.deleted is not None

    @pytest.mark.parametrize(
        "test, expected",
        [
            # The client sees the failed hook, or a moment later the member that its exporter released.
            ("Lease With Members", "beforeLease hook"),
        ],
    )
    def test_a_hook_that_ends_the_lease_is_a_clear_error_and_one_lease(self, lab, tmp_path, run_robot, test,
                                                                       expected):
        lab.hooks[HEADUNIT] = Hook(fails=True)
        result = run_one(tmp_path, run_robot, test)
        assert result.status(test) == "FAIL"
        assert expected in result.message(test), result.message(test)
        assert "unreachable" not in result.message(test) and "did not respond" not in result.message(test)
        assert len(lab.leases) == 1
