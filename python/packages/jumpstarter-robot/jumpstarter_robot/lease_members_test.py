"""Leases with members: one lease, a session for each role."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from jumpstarter_driver_composite.driver import Composite
from jumpstarter_driver_power.client import PowerClient
from jumpstarter_driver_power.driver import MockPower
from robot.api import Failure, FatalError

from . import sessions
from .conftest import write
from .errors import JumpstarterRobotError
from .lease_library import Lease, LeaseConfig, lease_config, role_list, role_selectors
from .library import Jumpstarter
from .sessions import MemberLease, MemberLost, NoSession, matching_member_lease
from .testing import lease_members, use_client, use_members, use_session_factory
from jumpstarter.client.exceptions import LeaseMemberLostError
from jumpstarter.client.grpc import ForwardEndpoint, LeaseList, LeaseMember, LeaseMemberStatus, LeaseTemplateUse
from jumpstarter.client.grpc import Lease as ListedLease
from jumpstarter.client.lease import Forward, LostMember
from jumpstarter.common import ExporterStatus
from jumpstarter.common.utils import serve
from jumpstarter.config.env import JMP_DRIVERS_ALLOW, JMP_LEASE, JMP_LEASE_MEMBERS, JUMPSTARTER_HOST
from jumpstarter.exporter import Session as ExporterSession
from jumpstarter.utils.env import JMP_LEASE_FORWARDS

POWER = "jumpstarter_driver_power.client.PowerClient"
STARTED = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def phone():
    with serve(Composite(children={"power": MockPower()})) as client:
        yield client


@pytest.fixture(scope="module")
def headunit():
    with serve(Composite(children={"power": MockPower(), "dut": Composite(children={"power": MockPower()})})) as c:
        yield c


def lost(role="phone", reason="ExporterOffline"):
    return LostMember(role, f"member '{role}' lost its exporter cf-{role} ({reason}): no heartbeat", reason)


def bluetooth(state="Listening", message=None):
    endpoints = [
        ForwardEndpoint(member_name="phone", port_name="bluetooth"),
        ForwardEndpoint(member_name="headunit", port_name="bluetooth"),
    ]
    return Forward("bt", endpoints, state=state, message=message)


@dataclass
class FakeLease:
    """What a session reads of its lease: the flags, and the roles lost since it was opened."""

    lease_ended: bool = False
    lease_transferred: bool = False
    lease_revoked: bool = False
    lost: dict = field(default_factory=dict)
    reasons: dict = field(default_factory=dict)

    def lost_member(self, role):
        return SimpleNamespace(reason=self.reasons[role]) if role in self.reasons else None

    def lose(self, role, reason="ExporterOffline"):
        self.lost[role] = f"member '{role}' lost its exporter ({reason})"
        self.reasons[role] = reason


class MembersFactory:
    """Stands in for MemberLease.from_lease: hands out the served trees as the roles of a lease."""

    def __init__(self, clients, forwards=(), held=None):
        self.clients = dict(clients)
        self.forwards = list(forwards)
        self.held = held  # the lease of this client an attach finds, if any
        self.calls = []

    def __call__(self, name, **kwargs):
        self.calls.append((name, kwargs))
        acquire = kwargs.get("acquire", True)
        attached = kwargs.get("lease_name") or self.held
        if not attached and not acquire:
            raise NoSession(f"lease '{name}': no active lease is from the template '{kwargs.get('template')}'")
        lease_name = attached or f"lease-{len(self.calls)}"
        clients = {**self.clients, **dict.fromkeys(kwargs.get("without") or (), None)}
        return MemberLease.from_members(
            name,
            lease_members(clients, forwards=self.forwards, lease_name=lease_name),
            kind="lease",
            template=kwargs.get("template"),
            lease_name=lease_name,
            owns_lease=not attached,
            lease=FakeLease(),
        )


@pytest.fixture
def leases(phone, headunit):
    factory = MembersFactory({"phone": phone, "headunit": headunit}, forwards=[bluetooth()])
    with use_session_factory(members=factory):
        yield factory


def listed(name, template="headunit-phone", *, client="me", began=STARTED, ended=False, members=None):
    """A lease with members as the controller lists it."""
    return ListedLease(
        namespace="default",
        name=name,
        selector="",
        duration=timedelta(hours=1),
        client=client,
        exporter="",
        conditions=[],
        effective_begin_time=began,
        effective_end_time=datetime.now(UTC) if ended else None,
        members=members
        if members is not None
        else [LeaseMember(name="phone", selector="type=phone"), LeaseMember(name="headunit", selector="type=ivi")],
        template=LeaseTemplateUse(template=template) if template else None,
    )


class TestMatchingMemberLease:
    def match(self, leases, template="headunit-phone", without=(), selectors=None):
        found = matching_member_lease(leases, "me", template, without, selectors)
        return found.name if found is not None else None

    def test_same_template(self):
        assert self.match([listed("other", "bench"), listed("mine")]) == "mine"
        assert self.match([listed("other", "bench")]) is None

    def test_a_lease_of_one_exporter_never_matches(self):
        assert self.match([listed("scalar", None, members=[])]) is None

    def test_the_same_roles_are_left_out(self):
        with_camera = [LeaseMember(name="phone"), LeaseMember(name="camera", optional=True)]
        without_camera = [LeaseMember(name="phone"), LeaseMember(name="camera", optional=True, excluded=True)]
        leases = [listed("full", members=with_camera), listed("small", members=without_camera)]
        assert self.match(leases) == "full"
        assert self.match(leases, without=["camera"]) == "small"

    def test_a_narrowed_role_has_those_labels(self):
        pixel = [LeaseMember(name="phone", selector="type=phone,model=pixel-9"), LeaseMember(name="headunit")]
        leases = [listed("any"), listed("pixel", members=pixel)]
        assert self.match(leases, selectors={"phone": "model=pixel-9"}) == "pixel"
        assert self.match(leases, selectors={"phone": "model=pixel-8"}) is None
        assert self.match(leases, selectors={"camera": "x=y"}) is None

    def test_only_started_leases_this_client_may_use(self):
        assert self.match([listed("theirs", client="you")]) is None
        assert self.match([listed("waiting", began=None)]) is None
        assert self.match([listed("over", ended=True)]) is None

    def test_the_latest_of_several(self):
        leases = [listed("a"), listed("b", began=STARTED + timedelta(minutes=5))]
        assert self.match(leases) == "b"


class FakeMembersLease:
    """Stands in for jumpstarter.client.lease.MembersLease."""

    def __init__(self, members, name, release, portal):
        self.members = members
        self.name = name
        self.release = release
        self.portal = portal
        self.lease_ended = self.lease_transferred = False
        self.lost = {}
        self.losing = {}  # what the controller would say on the next read
        self.events = []

    @contextmanager
    def monitor(self):
        self.events.append("monitor")
        yield
        self.events.append("monitor-exit")

    @contextmanager
    def connect(self):
        self.events.append("connect")
        yield self.members
        self.events.append("disconnect")

    def lost_member(self, role):
        return LeaseMemberStatus(name=role, state="Lost", reason=self.losing[role]) if role in self.lost else None

    async def refresh_lost(self, role):
        for name, reason in self.losing.items():
            self.lost[name] = f"member '{name}' lost its exporter ({reason})"
        if role in self.lost:
            raise LeaseMemberLostError(self.lost[role], role=role, reason=self.losing[role])


class FakeMembersConfig:
    def __init__(self, members, listed=()):
        self.members = members
        self.metadata = SimpleNamespace(name="me")
        self.listed = list(listed)
        self.calls = []
        self.lease = None

    async def list_leases(self, only_active=True):
        return LeaseList(leases=self.listed, next_page_token=None)

    @asynccontextmanager
    async def lease_members_async(self, *, portal, lease_name=None, **kwargs):
        self.calls.append({"lease_name": lease_name, **kwargs})
        self.lease = FakeMembersLease(self.members, lease_name or "lease-new", not lease_name, portal)
        yield self.lease
        self.lease.events.append("released")


class TestFromLease:
    @pytest.fixture
    def config(self, phone, headunit, monkeypatch):
        members = lease_members({"phone": phone, "headunit": headunit, "camera": None}, forwards=[bluetooth()])
        config = FakeMembersConfig(members)
        monkeypatch.setattr(sessions, "load_client_config", lambda value, base_dir=None: config)
        return config

    def test_requests_the_template_and_makes_a_session_for_each_role(self, config, phone, headunit):
        group = MemberLease.from_lease(
            "bench",
            template="headunit-phone",
            without=["camera"],
            member_selectors={"phone": "model=pixel-9"},
            duration=timedelta(hours=1),
            release_grace=0,
        )
        assert config.calls == [
            {
                "lease_name": None,
                "template": "headunit-phone",
                "member_selectors": {"phone": "model=pixel-9"},
                "excluded_members": ["camera"],
                "duration": timedelta(hours=1),
                "acquisition_timeout": None,
            }
        ]
        assert (group.kind, group.lease_name, group.owns_lease) == ("lease", "lease-new", True)
        assert list(group.roles) == ["phone", "headunit"]
        assert group.absent == ["camera"]
        assert group.role_names == ["phone", "headunit", "camera"]
        assert list(group.forwards) == ["bt"]
        phone_session = group.roles["phone"]
        assert (phone_session.name, phone_session.kind, phone_session.role) == ("phone", "member", "phone")
        assert (phone_session.exporter, phone_session.lease_name) == ("phone-exporter", "lease-new")
        assert phone_session.client is phone and group.roles["headunit"].client is headunit
        assert isinstance(group.roles["headunit"].resolve("dut.power"), PowerClient)
        group.close()
        assert config.lease.events == ["monitor", "connect", "disconnect", "monitor-exit", "released"]
        assert not phone_session.alive

    def test_a_held_lease_of_the_template_is_used_and_kept(self, config, monkeypatch, caplog):
        caplog.set_level("INFO")
        slept = []
        monkeypatch.setattr(sessions.time, "sleep", slept.append)
        config.listed = [listed("other", "bench"), listed("mine")]
        group = MemberLease.from_lease("bench", template="headunit-phone", release_grace=1.0)
        # an attach names the lease only: the lease's own request chose the template and the roles
        assert config.calls[0]["lease_name"] == "mine"
        assert config.calls[0]["template"] is None and config.calls[0]["excluded_members"] is None
        assert group.owns_lease is False
        assert "reusing lease mine" in caplog.text
        group.close()
        assert slept == []

    def test_a_lease_this_run_already_holds_is_not_shared(self, config):
        config.listed = [listed("mine")]
        first = sessions.install_members(MemberLease.from_lease("a", template="headunit-phone", release_grace=0))
        assert first.lease_name == "mine"
        config.calls.clear()
        # the only lease of the template is taken, so a second one is requested
        second = MemberLease.from_lease("b", template="headunit-phone", release_grace=0)
        assert config.calls[0]["lease_name"] is None and second.owns_lease is True
        second.close()
        sessions.close_members("a")

    def test_attach_only_never_acquires(self, config):
        with pytest.raises(NoSession, match="no active lease of client 'me' is from the template 'headunit-phone'"):
            MemberLease.from_lease("bench", template="headunit-phone", acquire=False)
        assert config.calls == []
        with pytest.raises(NoSession, match="lease reuse is off"):
            MemberLease.from_lease("bench", template="headunit-phone", acquire=False, reuse_lease=False)

    def test_a_named_lease_or_jmp_lease_is_attached_to(self, config, monkeypatch):
        group = MemberLease.from_lease("bench", template="headunit-phone", lease_name="given", acquire=False)
        assert config.calls[0]["lease_name"] == "given" and group.owns_lease is False
        group.close()
        monkeypatch.setenv(JMP_LEASE, "from-env")
        group = MemberLease.from_lease("bench", template="headunit-phone", release_grace=0)
        # the controller client reads JMP_LEASE itself; nothing is requested
        assert config.calls[1]["lease_name"] is None and config.calls[1]["template"] is None
        group.close()

    def test_a_degraded_lease_keeps_its_bound_roles(self, config, headunit):
        config.members = lease_members({"phone": lost(), "headunit": headunit})
        group = MemberLease.from_lease("bench", lease_name="degraded")
        assert list(group.lost()) == ["phone"]
        assert group.roles["phone"].bound is False
        assert group.roles["phone"].exporter == "phone-exporter"  # the exporter it had
        with pytest.raises(MemberLost, match=r"role 'phone' of lease degraded lost its exporter.*ExporterOffline") as e:
            group.roles["phone"].check_alive()
        assert (e.value.role, e.value.reason) == ("phone", "ExporterOffline")
        group.roles["headunit"].check_alive()
        group.roles["headunit"].resolve("power").call("on")
        group.close()

    def test_a_role_lost_during_the_run(self, config):
        group = MemberLease.from_lease("bench", template="headunit-phone", release_grace=0)
        group.roles["headunit"].check_alive()
        config.lease.losing["headunit"] = "ExporterOffline"
        group.refresh()  # reads the lease again
        assert list(group.lost()) == ["headunit"]
        with pytest.raises(MemberLost, match="headunit"):
            group.roles["headunit"].check_alive()
        group.roles["phone"].check_alive()
        group.close()


class TestRegistry:
    def test_each_role_is_a_session(self, phone, headunit):
        with use_members({"phone": phone, "headunit": headunit, "camera": None}) as group:
            assert sessions.get("phone") is group.roles["phone"]
            assert sessions.get("headunit").client is headunit
            assert sessions.opened_members("lease") is group
            assert sessions.members() is group
            assert sessions.opened("camera") is None
        assert sessions.opened("phone") is None and sessions.opened_members("lease") is None

    def test_closing_a_role_closes_the_lease(self, phone, headunit):
        closed = []
        group = sessions.install_members(MemberLease.from_members("bench", lease_members({"p": phone, "h": headunit})))
        group.roles["p"].on_close(lambda: closed.append("p"))
        group.roles["h"].on_close(lambda: closed.append("h"))
        assert sessions.close("h") is True
        assert closed == ["h", "p"]
        assert sessions.opened("p") is None and sessions.opened_members("bench") is None
        assert sessions.close("p") is False

    def test_a_role_cannot_take_the_name_of_an_open_session(self, phone, headunit):
        with use_client(phone, "phone"):
            group = MemberLease.from_members("bench", lease_members({"phone": phone, "headunit": headunit}))
            with pytest.raises(JumpstarterRobotError, match="a session named 'phone' is already open"):
                sessions.install_members(group)
            assert group._closed
            assert sessions.opened("headunit") is None

    def test_a_role_opens_its_declared_lease(self, leases):
        Lease("headunit-phone")
        assert leases.calls == []
        leases.held = "mine"
        session = sessions.get("phone")
        assert (session.role, session.lease_name, session.owns_lease) == ("phone", "mine", False)
        assert leases.calls[0][1]["acquire"] is False  # opening on its own only attaches
        assert sessions.get("headunit").group is session.group
        assert len(leases.calls) == 1

    def test_a_role_never_acquires(self, leases):
        Lease("headunit-phone")
        with pytest.raises(NoSession, match=r"no Jumpstarter session 'phone' \(a role of lease 'headunit-phone'\?\)"):
            sessions.get("phone")

    def test_another_name_is_no_role(self, leases):
        Lease("headunit-phone")
        leases.held = "mine"
        with pytest.raises(NoSession, match="no Jumpstarter session 'default'"):
            sessions.get()
        leases.calls.clear()
        with pytest.raises(NoSession, match="no Jumpstarter session 'tablet'"):
            sessions.get("tablet")
        assert leases.calls == []  # the roles are known now: the lease is not asked again

    def test_a_role_without_an_exporter(self, phone):
        with use_members({"phone": phone, "camera": None}):
            lease = Lease("x", name="lease")  # declared, and open under the same name
            with pytest.raises(NoSession, match="role 'camera' of lease 'lease' has no exporter"):
                sessions.get("camera")
            lease.close()

    def test_which_lease_a_keyword_means(self, phone, headunit, leases):
        with pytest.raises(NoSession, match="no lease with members is open"):
            sessions.members()
        with pytest.raises(NoSession, match="no lease with members 'bench'"):
            sessions.members("bench")
        Lease("headunit-phone", name="bench")
        leases.held = "mine"
        assert sessions.members().name == "bench"  # the only one declared
        with use_members({"tablet": phone}, "other"):
            with pytest.raises(JumpstarterRobotError, match=r"several leases with members are known \(bench, other\)"):
                sessions.members()
            assert sessions.members("other").name == "other"

    def test_another_declaration_closes_the_open_lease(self, leases):
        first = Lease("headunit-phone", name="bench")
        leases.held = "mine"
        opened = sessions.open_declared("bench")
        first.start_suite(None, None)  # the same declaration again keeps it
        assert sessions.opened_members("bench") is opened
        Lease("other-template", name="bench")
        assert opened._closed and sessions.opened("phone") is None


class TestLeaseLibrary:
    def test_arguments(self):
        config = lease_config(
            "headunit-phone",
            without="camera, mic",
            member_selectors={"phone": "model=pixel-9", "headunit": " "},
            selectors={"name": "a=b"},
            duration="2 hours",
            release_grace="0",
        )
        assert (config.name, config.template) == ("headunit-phone", "headunit-phone")
        assert config.without == ("camera", "mic")
        assert config.selectors == {"name": "a=b", "phone": "model=pixel-9"}
        assert config.duration == timedelta(hours=2) and config.release_grace == 0
        assert lease_config("t").duration is None  # the template's own

    def test_helpers(self):
        assert role_list(None) == () and role_list("") == ()
        assert role_list(["a", " b "]) == ("a", "b") and role_list("a b,c") == ("a", "b", "c")
        assert role_selectors(None, {}) == {} and role_selectors("", {"a": "x=y"}) == {"a": "x=y"}
        with pytest.raises(JumpstarterRobotError, match="selectors must be a dictionary"):
            role_selectors("phone:x=y", {})

    def test_needs_a_template_or_a_lease(self):
        with pytest.raises(JumpstarterRobotError, match="needs a template"):
            Lease()
        assert Lease(lease_name="held").name == "held"

    def test_declares_and_has_its_keywords(self, leases):
        library = Lease("headunit-phone", phone="model=pixel-9")
        assert vars(library)["_jumpstarter_lease_name"] == "headunit-phone"
        assert sessions.registered_lease("headunit-phone") is library.config
        assert library.config.selectors == {"phone": "model=pixel-9"}
        assert library.get_keyword_names() == ["Connect Headunit Phone Lease", "Release Headunit Phone Lease"]
        assert library.get_keyword_arguments("Connect Headunit Phone Lease") == []
        assert "never acquires" in library.get_keyword_documentation("Connect Headunit Phone Lease")
        with pytest.raises(Failure, match="Connect Headunit Phone Lease: .*no active lease"):
            library.run_keyword("Connect Headunit Phone Lease", [])
        leases.held = "mine"
        assert library.run_keyword("Connect Headunit Phone Lease", []) == "mine"
        assert library.config.roles == ["phone", "headunit"]
        library.run_keyword("Release Headunit Phone Lease", [])
        assert sessions.opened("phone") is None
        library.close()
        assert sessions.registered_lease("headunit-phone") is None

    def test_lease_end_policy_for_every_role(self, leases):
        with pytest.raises(ValueError, match="on_lease_end"):
            Lease("t", on_lease_end="explode")
        Lease("headunit-phone", on_lease_end="fail")
        leases.held = "mine"
        sessions.get("phone")
        assert sessions.lease_end_policy("phone") == sessions.lease_end_policy("headunit") == "fail"
        assert sessions.lease_end_policy() == "fatal"

    def test_inside_a_shell_on_one_exporter(self, monkeypatch):
        monkeypatch.setenv(JUMPSTARTER_HOST, "/tmp/nothing.sock")
        with pytest.raises(NoSession, match="this jmp shell holds one exporter"):
            LeaseConfig(name="bench", template="t").open()


class TestAcquireLease:
    def test_a_template_makes_each_role_a_session(self, leases, phone, headunit):
        library = Jumpstarter()
        name = library.acquire_lease(
            template="headunit-phone", without="camera", duration="1 hour", phone="model=pixel-9", reuse=False
        )
        assert name == "lease-1"
        lease, kwargs = leases.calls[0]
        assert lease == "headunit-phone"
        assert kwargs["template"] == "headunit-phone"
        assert kwargs["without"] == ("camera",)
        assert kwargs["member_selectors"] == {"phone": "model=pixel-9"}
        assert kwargs["duration"] == timedelta(hours=1)
        assert kwargs["reuse_lease"] is False
        assert "acquire" not in kwargs  # this keyword is the one that acquires
        assert library.get_driver("power", session="phone") is phone.children["power"]
        assert library.get_exporter_name(session="headunit") == "headunit-exporter"
        assert library.get_lease_name(session="phone") == library.get_lease_name(session="headunit") == "lease-1"
        library.lease_should_be_active(session="phone")
        assert library.call_driver("dut.power", "status", session="headunit") in ("on", "off")
        # asked again, it is connected already
        assert library.acquire_lease(template="headunit-phone") == "lease-1"
        assert len(leases.calls) == 1
        library.release_lease(session="phone")  # one role releases the lease
        assert sessions.opened("headunit") is None

    def test_a_declared_lease_gives_the_arguments(self, leases):
        Lease("headunit-phone", name="bench", without="camera", duration="2 hours", release_grace="0", config="lab")
        library = Jumpstarter()
        assert library.acquire_lease() == "lease-1"  # the only declaration of the suite
        lease, kwargs = leases.calls[0]
        assert lease == "bench"
        assert (kwargs["without"], kwargs["config"], kwargs["release_grace"]) == (("camera",), "lab", 0)
        assert kwargs["duration"] == timedelta(hours=2)
        library.release_lease()  # and the only lease to release
        assert sessions.open_leases() == []
        library.acquire_lease(lease="bench", duration="5 min", without="mic")  # the keyword's arguments win
        assert leases.calls[1][1]["duration"] == timedelta(minutes=5)
        assert leases.calls[1][1]["without"] == ("mic",)
        library.release_lease(lease="bench")
        assert library.acquire_lease(template="headunit-phone") == "lease-3"  # by its template
        assert leases.calls[2][0] == "bench"

    def test_a_role_names_its_lease(self, leases):
        Lease("headunit-phone", name="bench")
        library = Jumpstarter()
        assert library.acquire_lease(session="phone") == "lease-1"
        assert library.acquire_lease(session="headunit") == "lease-1"  # connected with the first
        assert len(leases.calls) == 1
        library.release_lease(session="headunit")
        with pytest.raises(Failure, match=r"'tablet' is not a role of lease lease-2 \(roles: phone, headunit"):
            library.acquire_lease(lease="bench", session="tablet")

    def test_a_role_of_one_of_several_leases(self, leases):
        Lease("headunit-phone", name="a")
        Lease("headunit-phone", name="b", phone="model=pixel-9")
        library = Jumpstarter()
        with pytest.raises(JumpstarterRobotError, match=r"may be a role of several leases \(a, b\)"):
            library.acquire_lease(session="headunit")
        assert library.acquire_lease(session="phone") == "lease-1"  # b names the role phone
        assert leases.calls[0][0] == "b"

    def test_an_undeclared_lease(self, leases):
        with pytest.raises(JumpstarterRobotError, match=r"no Lease library declares the lease 'bench' \(declared"):
            Jumpstarter().acquire_lease(lease="bench")
        assert Jumpstarter().acquire_lease(lease="bench", template="headunit-phone") == "lease-1"
        assert leases.calls[0][0] == "bench"

    def test_arguments_that_do_not_go_together(self, leases):
        library = Jumpstarter()
        with pytest.raises(JumpstarterRobotError, match="cannot be used with a lease template"):
            library.acquire_lease(template="headunit-phone", selector="board=rpi4")
        with pytest.raises(JumpstarterRobotError, match="allow_disabled cannot be used with a lease template"):
            library.acquire_lease(template="headunit-phone", allow_disabled=True)
        with pytest.raises(JumpstarterRobotError, match="phone, without: roles are narrowed"):
            library.acquire_lease(selector="board=rpi4", phone="model=pixel-9", without="camera")
        assert leases.calls == []

    def test_a_failed_request_is_a_test_failure(self, phone):
        from jumpstarter.client.exceptions import ForwardError

        def refuse(name, **kwargs):
            raise ForwardError("lease l: forward 'bt' failed: no route", forward="bt", state="Failed", cause="no route")

        with (
            use_session_factory(members=refuse),
            pytest.raises(Failure, match="Acquire Lease: lease l: forward 'bt' failed: no route"),
        ):
            Jumpstarter().acquire_lease(template="headunit-phone")
        assert sessions.open_leases() == []

    def test_a_lease_of_one_exporter_is_unchanged(self, phone, leases):
        def scalar(name="default", **kwargs):
            return sessions.Session(name=name, kind="lease", client=phone, exporter="one", lease_name="scalar-1")

        with use_session_factory(lease=scalar):
            Lease("headunit-phone")  # declared, and not what a selector asks for
            library = Jumpstarter()
            assert library.acquire_lease(selector="board=rpi4") == "scalar-1"
            assert library.get_exporter_name() == "one"
            library.release_lease()
            assert leases.calls == []


class TestMemberKeywords:
    def test_roles_and_members(self, phone, headunit):
        library = Jumpstarter()
        clients = {"phone": lost(), "headunit": headunit, "camera": None}
        with use_members(clients, exporters={"headunit": "cf-ivi-1"}, labels={"headunit": {"type": "ivi"}}):
            assert library.get_lease_roles() == ["phone", "headunit", "camera"]
            members = {m.role: m for m in library.get_lease_members()}
            assert (members["headunit"].state, members["headunit"].exporter) == ("Bound", "cf-ivi-1")
            assert members["headunit"].labels.type == "ivi"
            assert (members["phone"].state, members["phone"].reason) == ("Lost", "ExporterOffline")
            assert "no heartbeat" in members["phone"].message
            assert (members["camera"].state, members["camera"].exporter) == ("Omitted", "")
            assert library.get_lost_roles() == ["phone"]
            # the metadata of a lost role stays readable
            assert library.get_exporter_name(session="phone") == "phone-exporter"

    def test_a_lost_role_fails_with_the_role_and_the_reason(self, headunit):
        library = Jumpstarter()
        with use_members({"phone": lost(), "headunit": headunit, "camera": None}):
            library.role_should_be_bound("headunit")
            with pytest.raises(Failure, match=r"Role Should Be Bound: role 'phone' of lease lease-members lost its "
                               r"exporter: member 'phone' lost its exporter cf-phone \(ExporterOffline\)"):
                library.role_should_be_bound("phone")
            with pytest.raises(JumpstarterRobotError, match="role 'camera' of lease lease-members has no exporter"):
                library.role_should_be_bound("camera")
            with pytest.raises(JumpstarterRobotError, match="'tablet' is not a role"):
                library.role_should_be_bound("tablet")
            with pytest.raises(JumpstarterRobotError, match="role 'phone' of lease lease-members lost its exporter"):
                library.lease_should_have_no_lost_roles()
            # the keywords of the lost role fail, and those of the other roles work
            with pytest.raises(Failure, match="role 'phone' of lease lease-members lost its exporter"):
                library.get_driver("power", session="phone")
            with pytest.raises(Failure, match="role 'phone'"):
                library.list_drivers(session="phone")
            assert library.call_driver("power", "status", session="headunit") in ("on", "off")

    def test_a_role_lost_during_the_run(self, phone, headunit):
        library = Jumpstarter()
        with use_members({"phone": phone, "headunit": headunit}) as group:
            group.lease = lease = FakeLease()
            for session in group.roles.values():
                session.lease = lease
            library.lease_should_have_no_lost_roles()
            assert library.get_lost_roles() == []
            lease.lose("headunit", "ExporterOffline")
            assert library.get_lost_roles() == ["headunit"]
            with pytest.raises(Failure, match="role 'headunit'.*ExporterOffline"):
                library.call_driver("power", "status", session="headunit")
            library.call_driver("power", "status", session="phone")
            # a lost member is not the end of the lease: the run goes on, whatever on_lease_end says
            assert sessions.lease_end_policy("headunit") == "fatal"
            lease.lease_ended = True
            with pytest.raises(FatalError, match="has ended"):
                library.lease_should_be_active(session="phone")

    def test_without_a_lease_with_members(self):
        with pytest.raises(Failure, match="no lease with members is open"):
            Jumpstarter().get_lease_roles()


def members_environment(monkeypatch, entries, forwards=None, lease="shell-lease"):
    monkeypatch.setenv(JMP_LEASE_MEMBERS, json.dumps(entries))
    monkeypatch.setenv(JMP_LEASE, lease)
    monkeypatch.setenv(JMP_DRIVERS_ALLOW, "UNSAFE")
    if forwards is not None:
        monkeypatch.setenv(JMP_LEASE_FORWARDS, json.dumps(forwards))


@pytest.fixture
def shell(monkeypatch):
    """A ``jmp shell`` on a lease with members: two served exporters, a lost role and one without an exporter."""
    # no client config: the forwards keep the state the shell gave, and nothing asks a controller
    monkeypatch.setattr("jumpstarter.utils.env._current_client_config", lambda: None)
    with (
        ExporterSession(root_device=Composite(children={"power": MockPower()})) as phone,
        phone.serve_unix() as phone_path,
        ExporterSession(root_device=Composite(children={"power": MockPower()})) as headunit,
        headunit.serve_unix() as headunit_path,
    ):
        phone.update_status(ExporterStatus.LEASE_READY)
        headunit.update_status(ExporterStatus.LEASE_READY)
        members_environment(
            monkeypatch,
            {
                "phone": {"exporter": "cf-phone-1", "labels": {"type": "phone"}, "socket": str(phone_path)},
                "headunit": {"exporter": "cf-ivi-1", "labels": {"type": "ivi"}, "socket": str(headunit_path)},
                "tablet": {
                    "exporter": "ipad-1",
                    "labels": {},
                    "socket": None,
                    "lost": {"reason": "ExporterOffline", "message": "no heartbeat"},
                },
                "camera": None,
            },
            forwards=[
                {
                    "name": "bt",
                    "endpoints": [{"member": "phone", "port": "bt"}, {"member": "headunit", "port": "bt"}],
                    "state": "Listening",
                },
                {"name": "wifi", "endpoints": [], "state": "Disabled", "message": "member 'camera' is not there"},
            ],
        )
        yield
        sessions.close_all()


class TestMemberShell:
    def test_each_role_attaches_to_the_shell(self, shell):
        session = sessions.get("phone")
        assert (session.kind, session.role, session.exporter) == ("member", "phone", "cf-phone-1")
        assert (session.lease_name, session.owns_lease, session.labels) == ("shell-lease", False, {"type": "phone"})
        group = session.group
        assert group is not None and group.kind == "shell"
        power = session.resolve("power")
        power.call("on")
        assert power.call("status") == "on"
        assert sessions.get("headunit").group is group
        assert list(group.forwards) == ["bt", "wifi"]

    def test_a_declaration_opens_the_shell(self, shell, leases):
        Lease("headunit-phone", name="bench")
        library = Jumpstarter()
        # whatever is asked for, the shell's lease is used and kept, as inside a shell on one exporter
        assert library.acquire_lease(template="headunit-phone", duration="1 hour") == "shell-lease"
        assert library.acquire_lease(session="phone", selector="type=phone") == "shell-lease"
        assert library.acquire_lease() == "shell-lease"
        assert leases.calls == []
        assert sessions.members("bench").kind == "shell"
        assert library.get_exporter_name(session="headunit") == "cf-ivi-1"
        assert library.get_lease_roles() == ["phone", "headunit", "tablet", "camera"]
        library.release_lease(session="phone")
        assert sessions.opened("phone") is None  # disconnected: the shell keeps its lease

    def test_a_lost_role_and_a_role_without_an_exporter(self, shell):
        library = Jumpstarter()
        assert library.get_lost_roles() == ["tablet"]
        with pytest.raises(Failure, match=r"role 'tablet' of lease shell-lease lost its exporter: role 'tablet' is "
                           r"lost: ExporterOffline: no heartbeat \(exporter ipad-1\)"):
            library.role_should_be_bound("tablet")
        library.role_should_be_bound("phone")
        with pytest.raises(NoSession, match="role 'camera' of the lease of this jmp shell has no exporter"):
            sessions.get("camera")

    def test_another_session_name_names_the_roles(self, shell):
        with pytest.raises(NoSession, match=r"its sessions\s+are its roles \(phone, headunit, tablet\)"):
            sessions.get("default")
        with pytest.raises(Failure, match="'default' is not a role of lease shell-lease"):
            Jumpstarter().acquire_lease(session="default")

    def test_a_bare_import_does_not_attach_to_jmp_lease_as_one_exporter(self, shell):
        library = Jumpstarter()
        assert library._attach_env_lease is False
        assert sessions.names() == []


# the Driver libraries of the two roles, as lines of a Settings section of the suites below
ROLE_LIBRARIES = "\n            ".join(
    f"Library    jumpstarter_robot.Driver    power    client={POWER}    prefix={prefix}    session={role}"
    f"    AS    {role}.power"
    for role, prefix in (("phone", "Phone Power"), ("headunit", "Head Unit Power"))
)


class TestInRobot:
    def test_one_lease_and_a_session_for_each_role(self, tmp_path, leases, run_robot):
        suite = write(
            tmp_path,
            "bench.robot",
            f"""
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    auto_import=False
            Library    jumpstarter_robot.Lease    headunit-phone    without=camera    duration=1 hour    AS    bench
            {ROLE_LIBRARIES}
            Suite Setup       Acquire Lease
            Suite Teardown    Release Lease

            *** Test Cases ***
            Both Roles Answer
                Phone Power On
                Head Unit Power Off
                ${{phone}}=    Phone Power Status
                ${{headunit}}=    Head Unit Power Status
                Should Be Equal    ${{phone}}    on
                Should Be Equal    ${{headunit}}    off
                Call Driver    dut.power    on    session=headunit
                ${{driver}}=    Get Driver    power    session=phone
                ${{name}}=    Get Exporter Name    session=headunit
                Should Be Equal    ${{name}}    headunit-exporter
                ${{lease}}=    Get Lease Name    session=phone
                Should Be Equal    ${{lease}}    lease-1

            The Lease Has Its Roles And Forwards
                ${{roles}}=    Get Lease Roles
                Should Be Equal    ${{roles}}    ${{{{['phone', 'headunit', 'camera']}}}}
                Role Should Be Bound    phone
                Lease Should Have No Lost Roles
                ${{lost}}=    Get Lost Roles
                Should Be Empty    ${{lost}}
                Wait Until Forward Is Listening    bt    timeout=5 s
                ${{bt}}=    Get Forward    bt
                Should Be Equal    ${{bt.endpoints}}[0]    phone.bluetooth
            """,
        )
        run_robot(suite).assert_passed()
        assert len(leases.calls) == 1
        name, kwargs = leases.calls[0]
        assert (name, kwargs["template"], kwargs["without"]) == ("headunit-phone", "headunit-phone", ("camera",))
        assert kwargs["duration"] == timedelta(hours=1)
        assert sessions.open_leases() == []

    def test_a_held_lease_is_used_without_acquire_lease(self, tmp_path, leases, run_robot):
        leases.held = "mine"
        suite = write(
            tmp_path,
            "held.robot",
            f"""
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    auto_import=False
            Library    jumpstarter_robot.Lease    headunit-phone
            {ROLE_LIBRARIES}

            *** Test Cases ***
            The First Keyword Attaches
                Phone Power On
                ${{lease}}=    Get Lease Name    session=headunit
                Should Be Equal    ${{lease}}    mine
                ${{lease}}=    Connect Headunit Phone Lease
                Should Be Equal    ${{lease}}    mine
                Release Headunit Phone Lease
            """,
        )
        run_robot(suite).assert_passed()
        assert [kwargs["acquire"] for _, kwargs in leases.calls] == [False]

    def test_without_a_lease_the_role_fails_and_names_acquire_lease(self, tmp_path, leases, run_robot):
        suite = write(
            tmp_path,
            "none.robot",
            f"""
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    auto_import=False
            Library    jumpstarter_robot.Lease    headunit-phone
            {ROLE_LIBRARIES}

            *** Test Cases ***
            Nothing Is Acquired
                Run Keyword And Expect Error    *no Jumpstarter session 'phone'*headunit-phone*    Phone Power On
            """,
        )
        run_robot(suite).assert_passed()

    def test_zero_configuration_imports_each_role_under_its_name(self, tmp_path, leases, run_robot):
        suite = write(
            tmp_path,
            "zero.robot",
            """
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter

            *** Test Cases ***
            Acquire And Drive
                ${lease}=    Acquire Lease    template=headunit-phone    phone=model=pixel-9
                Should Be Equal    ${lease}    lease-1
                Phone Power On
                Headunit Power Off
                Headunit Dut Power On
                ${status}=    phone.power.Phone Power Status
                Should Be Equal    ${status}    on
                ${keywords}=    List Driver Keywords    power    session=headunit
                Should Contain    ${keywords}    Headunit Power On

            Still Leased In The Next Test
                Phone Power Off
                Release Lease    session=headunit
                Run Keyword And Expect Error    *no Jumpstarter session 'phone'*    Phone Power On
            """,
        )
        run_robot(suite).assert_passed()
        assert leases.calls[0][1]["member_selectors"] == {"phone": "model=pixel-9"}

    def test_a_degraded_lease_keeps_the_bound_roles_usable(self, tmp_path, headunit, run_robot):
        factory = MembersFactory({"phone": lost(), "headunit": headunit}, held="degraded")
        suite = write(
            tmp_path,
            "degraded.robot",
            f"""
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    auto_import=False
            Library    jumpstarter_robot.Lease    headunit-phone
            {ROLE_LIBRARIES}

            *** Test Cases ***
            The Lost Role Fails With Its Reason
                Phone Power On

            The Other Role Works
                Head Unit Power On
                ${{lost}}=    Get Lost Roles
                Should Be Equal    ${{lost}}    ${{{{['phone']}}}}
                Run Keyword And Expect Error    *role 'phone'*ExporterOffline*    Role Should Be Bound    phone
            """,
        )
        with use_session_factory(members=factory):
            run = run_robot(suite)
        assert run.status("The Lost Role Fails With Its Reason") == "FAIL"
        assert "role 'phone' of lease degraded lost its exporter" in run.message("The Lost Role Fails With Its Reason")
        assert "ExporterOffline" in run.message("The Lost Role Fails With Its Reason")
        assert run.status("The Other Role Works") == "PASS"

    def test_inside_a_shell_on_a_lease_with_members(self, tmp_path, shell, run_robot):
        suite = write(
            tmp_path,
            "shell.robot",
            """
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter
            Library    jumpstarter_robot.Lease    headunit-phone
            Suite Setup       Acquire Lease
            Suite Teardown    Release Lease

            *** Test Cases ***
            The Roles Of The Shell
                Phone Power On
                ${status}=    Phone Power Status
                Should Be Equal    ${status}    on
                Headunit Power Off
                ${lease}=    Get Lease Name    session=phone
                Should Be Equal    ${lease}    shell-lease
                Forward Should Be Listening    bt
                ${why}=    Forward Should Be Disabled    wifi
                Should Contain    ${why}    camera
                Run Keyword And Expect Error    *role 'tablet'*ExporterOffline*    Role Should Be Bound    tablet
            """,
        )
        run_robot(suite).assert_passed()

    def test_a_suite_of_two_sessions_runs_in_the_shell_unchanged(self, tmp_path, shell, run_robot):
        suite = write(
            tmp_path,
            "two.robot",
            """
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    selector=type=phone    session=phone
            Library    jumpstarter_robot.Session    headunit    selector=type=ivi    AS    session.headunit

            *** Test Cases ***
            Each Session Is A Role Of The Shell
                Acquire Lease    session=phone
                Acquire Lease    session=headunit
                ${phone}=    Get Exporter Name    session=phone
                ${headunit}=    Get Exporter Name    session=headunit
                Should Be Equal    ${phone}    cf-phone-1
                Should Be Equal    ${headunit}    cf-ivi-1
                Call Driver    power    on    session=headunit
                Release Lease    session=headunit
            """,
        )
        run_robot(suite).assert_passed()
