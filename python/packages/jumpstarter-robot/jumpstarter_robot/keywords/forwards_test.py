"""The forward keywords: each state of a forward, and how a suite waits for one."""

from __future__ import annotations

import pytest
from anyio.from_thread import start_blocking_portal
from jumpstarter_driver_power.driver import MockPower
from robot.api import Failure, SkipExecution

from .. import sessions
from ..conftest import write
from ..library import Jumpstarter
from ..testing import use_members
from jumpstarter.client.grpc import ForwardEndpoint, LeaseForwardEndStatus, LeaseForwardStatus
from jumpstarter.client.lease import Forward, _ForwardStatusSource
from jumpstarter.common.utils import serve

ENDPOINTS = [
    ForwardEndpoint(member_name="phone", port_name="bluetooth"),
    ForwardEndpoint(member_name="headunit", port_name="bluetooth"),
]


@pytest.fixture(scope="module")
def device():
    with serve(MockPower()) as client:
        yield client


def forward(state, message=None, name="bt"):
    return Forward(name, ENDPOINTS, state=state, message=message)


@pytest.fixture
def lease(device):
    """A lease whose forwards are named after the state they are in."""
    forwards = [
        forward("Pending", name="pending"),
        forward("Listening", name="listening"),
        forward("Connected", name="connected"),
        forward("Failed", "phone: the port 'bluetooth' refused the connection", name="failed"),
        forward("Failed", name="broken"),
        forward("Disabled", "member 'camera' is not in the lease", name="disabled"),
    ]
    with use_members({"phone": device, "headunit": device}, forwards=forwards) as group:
        yield group


class TestReading:
    def test_get_forward(self, lease):
        library = Jumpstarter()
        found = library.get_forward("failed")
        assert (found.name, found.state) == ("failed", "Failed")
        assert found.message == "phone: the port 'bluetooth' refused the connection"
        assert found.endpoints == ["phone.bluetooth", "headunit.bluetooth"]
        assert found.ends == []
        assert library.get_forward("listening").message == ""

    def test_state_message_and_endpoints(self, lease):
        library = Jumpstarter()
        assert library.get_forward_state("connected") == "Connected"
        assert library.get_forward_state("disabled", lease="lease") == "Disabled"
        assert library.get_forward_message("disabled") == "member 'camera' is not in the lease"
        assert library.get_forward_message("pending") == ""
        assert library.get_forward_endpoints("pending") == ["phone.bluetooth", "headunit.bluetooth"]

    def test_list_forwards(self, lease):
        found = Jumpstarter().list_forwards()
        assert [f.name for f in found] == ["pending", "listening", "connected", "failed", "broken", "disabled"]
        assert [f.state for f in found] == ["Pending", "Listening", "Connected", "Failed", "Failed", "Disabled"]

    def test_an_unknown_forward_names_the_ones_there_are(self, lease):
        with pytest.raises(Failure, match=r"lease lease-members has no forward 'wifi' \(forwards: pending, listening"):
            Jumpstarter().get_forward_state("wifi")

    def test_without_a_lease_with_members(self, device):
        with pytest.raises(Failure, match="Get Forward State: no lease with members is open"):
            Jumpstarter().get_forward_state("bt")

    def test_the_ends_of_a_forward(self, device):
        status = LeaseForwardStatus(
            name="bt",
            state="Failed",
            message="headunit: no such port",
            ends=[
                LeaseForwardEndStatus(member_name="phone", state="Ready"),
                LeaseForwardEndStatus(member_name="headunit", state="Failed", message="no such port"),
            ],
        )
        source = _ForwardStatusSource("lease-members", None, None, [status])
        with use_members({"phone": device}, forwards=[Forward("bt", ENDPOINTS, source=source)]):
            found = Jumpstarter().get_forward("bt")
        assert [(end.member, end.state, end.message) for end in found.ends] == [
            ("phone", "Ready", ""),
            ("headunit", "Failed", "no such port"),
        ]


class TestShouldBeListening:
    def test_listening_and_connected_pass(self, lease):
        library = Jumpstarter()
        library.forward_should_be_listening("listening")
        library.forward_should_be_listening("connected")

    def test_pending_fails_with_its_state(self, lease):
        with pytest.raises(Failure, match="forward 'pending' of lease lease-members is Pending, not Listening"):
            Jumpstarter().forward_should_be_listening("pending")

    def test_failed_fails_with_the_cause(self, lease):
        library = Jumpstarter()
        with pytest.raises(Failure, match="forward 'failed' of lease lease-members failed: phone: the port"):
            library.forward_should_be_listening("failed")
        with pytest.raises(Failure, match="forward 'broken' of lease lease-members failed$"):
            library.forward_should_be_listening("broken")

    def test_disabled_is_not_a_failure_of_the_forward(self, lease):
        library = Jumpstarter()
        with pytest.raises(Failure, match="forward 'disabled' of lease lease-members is disabled: member 'camera'"):
            library.forward_should_be_listening("disabled")
        with pytest.raises(SkipExecution, match="forward 'disabled' of lease lease-members is disabled"):
            library.forward_should_be_listening("disabled", on_disabled="skip")
        library.forward_should_be_listening("disabled", on_disabled="pass")
        with pytest.raises(ValueError, match="on_disabled must be one of fail, skip, pass"):
            library.forward_should_be_listening("disabled", on_disabled="ignore")

    def test_should_be_disabled(self, lease):
        library = Jumpstarter()
        assert library.forward_should_be_disabled("disabled") == "member 'camera' is not in the lease"
        with pytest.raises(Failure, match="forward 'listening' of lease lease-members is Listening, not Disabled"):
            library.forward_should_be_disabled("listening")


class TestWaitUntilListening:
    def test_up_already(self, lease):
        library = Jumpstarter()
        assert library.wait_until_forward_is_listening("listening") == "Listening"
        assert library.wait_until_forward_is_listening("connected", timeout="1 s") == "Connected"

    def test_failed_stops_the_wait_with_the_cause(self, lease):
        with pytest.raises(Failure, match="forward 'failed' of lease lease-members failed: phone: the port"):
            Jumpstarter().wait_until_forward_is_listening("failed", timeout="1 min")

    def test_disabled_stops_the_wait(self, lease):
        library = Jumpstarter()
        with pytest.raises(Failure, match="forward 'disabled' of lease lease-members is disabled: member 'camera'"):
            library.wait_until_forward_is_listening("disabled", timeout="1 min")
        with pytest.raises(SkipExecution, match="is disabled"):
            library.wait_until_forward_is_listening("disabled", on_disabled="skip")
        assert library.wait_until_forward_is_listening("disabled", on_disabled="pass") == "Disabled"

    def test_still_pending_after_the_timeout(self, lease):
        with pytest.raises(Failure, match="forward 'pending' of lease lease-members is still Pending after 0.1s"):
            Jumpstarter().wait_until_forward_is_listening("pending", timeout="0.1 s")

    @pytest.mark.parametrize(
        ("states", "expected"),
        [
            (["Pending", "Pending", "Listening"], "Listening"),
            (["Pending", "Connected"], "Connected"),
        ],
    )
    def test_waits_while_the_lease_says_pending(self, device, monkeypatch, states, expected):
        monkeypatch.setattr("jumpstarter.client.lease._FORWARD_POLL_SECONDS", 0.01)
        reads = iter(states)
        seen = []

        async def read():
            state = next(reads, states[-1])
            seen.append(state)
            return [LeaseForwardStatus(name="bt", state=state)]

        with start_blocking_portal() as portal:
            source = _ForwardStatusSource("lease-members", read, portal)
            with use_members({"phone": device}, forwards=[Forward("bt", ENDPOINTS, source=source)]):
                assert Jumpstarter().wait_until_forward_is_listening("bt", timeout="10 s") == expected
        assert seen[: len(states)] == states

    def test_a_forward_that_fails_while_waiting(self, device, monkeypatch):
        monkeypatch.setattr("jumpstarter.client.lease._FORWARD_POLL_SECONDS", 0.01)
        reads = iter([("Pending", None), ("Failed", "headunit: the exporter went offline")])

        async def read():
            state, message = next(reads, ("Failed", "headunit: the exporter went offline"))
            return [LeaseForwardStatus(name="bt", state=state, message=message)]

        with start_blocking_portal() as portal:
            source = _ForwardStatusSource("lease-members", read, portal)
            with (
                use_members({"phone": device}, forwards=[Forward("bt", ENDPOINTS, source=source)]),
                pytest.raises(Failure, match="forward 'bt' of lease lease-members failed: headunit: the exporter"),
            ):
                Jumpstarter().wait_until_forward_is_listening("bt", timeout="10 s")


class TestInRobot:
    def test_a_suite_checks_its_forwards(self, tmp_path, lease, run_robot):
        suite = write(
            tmp_path,
            "forwards.robot",
            """
            *** Settings ***
            Library    jumpstarter_robot.Jumpstarter    auto_import=False

            *** Test Cases ***
            A Forward That Is Up
                ${state}=    Wait Until Forward Is Listening    listening    timeout=5 s
                Should Be Equal    ${state}    Listening
                Forward Should Be Listening    connected
                ${forwards}=    List Forwards
                Length Should Be    ${forwards}    6

            A Failed Forward Fails With Its Cause
                Wait Until Forward Is Listening    failed

            A Disabled Forward Skips The Test
                Wait Until Forward Is Listening    disabled    on_disabled=skip
                Fail    not reached

            A Disabled Forward Is Checked For
                ${why}=    Forward Should Be Disabled    disabled
                Should Contain    ${why}    camera
            """,
        )
        run = run_robot(suite)
        assert run.status("A Forward That Is Up") == "PASS"
        assert run.status("A Failed Forward Fails With Its Cause") == "FAIL"
        assert "failed: phone: the port 'bluetooth' refused the connection" in run.message(
            "A Failed Forward Fails With Its Cause"
        )
        assert run.status("A Disabled Forward Skips The Test") == "SKIP"
        assert "is disabled: member 'camera' is not in the lease" in run.message("A Disabled Forward Skips The Test")
        assert run.status("A Disabled Forward Is Checked For") == "PASS"
        assert sessions.opened_members("lease") is not None
