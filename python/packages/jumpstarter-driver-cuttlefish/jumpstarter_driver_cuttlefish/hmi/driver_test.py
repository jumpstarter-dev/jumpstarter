"""``CuttlefishHmi`` against a fake operator: the conformance suite of the HMI interface with a fake streamer behind it
(real peer connections on loopback), and what is Cuttlefish's own: the operator's messages a viewer's session becomes,
that a malformed message of a viewer never reaches the operator, the exporter's input connection, several contacts on
several displays, the keyboard and the hard keys.
"""

from __future__ import annotations

import itertools
import socketserver
import threading
import time
from collections.abc import Iterator
from typing import Any, cast

import pytest
from jumpstarter_driver_hmi.client import HmiClient, HmiStreamClosedError
from jumpstarter_driver_hmi.testing import FAKE_CANDIDATE, HmiConformance, fake_answer, fake_offer
from jumpstarter_driver_hmi.testing.conformance import settle, wait_for

from .conftest import make_device
from .driver import CuttlefishHmi
from .fakes import FakeOperator, hmi_events
from .operator import CHANNELS
from .source import CuttlefishSource
from jumpstarter.common.utils import serve


def hmi_of(device: Any) -> CuttlefishHmi:
    return cast("CuttlefishHmi", device.children["hmi"])


def source_of(driver: CuttlefishHmi) -> CuttlefishSource:
    return cast("CuttlefishSource", driver._the_source())


def viewer_messages(operator: FakeOperator, driver: CuttlefishHmi) -> list[Any]:
    """What viewers' sessions forwarded to the operator: everything but the exporter's own input connection."""
    own = source_of(driver).input_connection
    return [payload for connection, payload in list(operator.forwarded) if connection != own]


def signaling_of(operator: FakeOperator, driver: CuttlefishHmi) -> list[tuple]:
    """The viewers' messages as the conformance suite names them."""
    calls: list[tuple] = []
    for payload in viewer_messages(operator, driver):
        if payload["type"] == "request-offer":
            calls.append(("request_offer",))
        elif payload["type"] == "answer":
            calls.append(("answer", payload["sdp"]))
        elif payload["type"] == "ice-candidate":
            inner = payload["candidate"]
            calls.append(("candidate", inner["candidate"], inner["sdpMid"], inner["sdpMLineIndex"]))
    return calls


class CuttlefishConformance(HmiConformance):
    """The suite, on a Cuttlefish HMI in front of a fake operator and streamer."""

    reports = ("pointer", "keyboard")
    options: dict

    @pytest.fixture(autouse=True)
    def _fake(self, streamed: FakeOperator) -> Iterator[None]:
        self.operator = streamed
        yield
        assert streamed.aborted is None, streamed.aborted

    def make_driver(self) -> CuttlefishHmi:
        self.device = make_device(self.operator, **getattr(self, "options", {}))
        return hmi_of(self.device)

    def input_events(self, driver: Any) -> list[tuple]:
        assert self.operator.streamer is not None
        return hmi_events(self.operator.streamer)

    def signaling(self, driver: Any) -> list[tuple]:
        return signaling_of(self.operator, driver)


class TestCuttlefishHmi(CuttlefishConformance):
    """A Cuttlefish device is an HMI: two displays over WebRTC, a touch screen of ten contacts, a keyboard."""


class TestCuttlefishHmiViewOnly(CuttlefishConformance):
    """And a valid view-only one with ``control: false``: it makes no connection of its own at all."""

    options = {"control": False}  # noqa: RUF012 (read, never changed)


# -- what it declares --------------------------------------------------------------------------------------------------


@pytest.fixture
def rig(streamed: FakeOperator) -> Iterator[tuple[FakeOperator, CuttlefishHmi, HmiClient]]:
    """A fake operator with its streamer, the HMI in front of it, and the HMI's client."""
    driver = hmi_of(make_device(streamed))
    try:
        with serve(driver) as client:
            yield streamed, driver, cast("HmiClient", client)
    finally:
        driver.close()
    assert streamed.aborted is None, streamed.aborted


def test_a_cuttlefish_hmi_is_its_streamer_and_has_no_framed_stream(operator: FakeOperator):
    driver = hmi_of(make_device(operator))
    try:
        info = driver.hmi_info()
        assert (info["transports"], info["codecs"], info["codec"], info["recording"]) == (["webrtc"], [], None, False)
        assert info["webrtc"] == {"v": 1, "video": ["vp8"], "audio": True, "relay": True}
        assert info["displays"] == []  # not known until the device has been asked
        pointer = info["input"]["pointer"]
        assert (pointer["kinds"], pointer["max_contacts"], pointer["absolute"]) == (["touch"], 10, True)
        assert "KeyA" in info["input"]["keyboard"]["codes"] and info["input"]["keyboard"]["text"] is False
        assert info["input"]["keys"] == ["BACK", "HOME", "MENU", "VOLUME_DOWN", "VOLUME_UP"]
        assert all(key["presses"] == ["short", "long", "down", "up"] for key in info["input"]["hard_keys"])
        assert operator.connections() == []  # nothing was asked of the device to say this
    finally:
        driver.close()


def test_without_a_turn_port_there_is_no_relay():
    fake = FakeOperator(turn_port=0)
    try:
        driver = hmi_of(make_device(fake))
        assert driver.hmi_info()["webrtc"]["relay"] is False
        assert source_of(driver).webrtc_relay() is None
        driver.close()
    finally:
        fake.close()


def test_the_displays_are_learned_from_the_device_when_the_hmi_starts(rig):
    _, _, client = rig
    client.start()
    info = client.hmi_info()
    assert info["displays"] == [
        {"id": "display_0", "label": "Display 0", "width": 1080, "height": 600},
        {"id": "display_1", "label": "Display 1", "width": 400, "height": 600},
    ]
    assert (info["width"], info["height"]) == (1080, 600)
    status = client.status()
    assert status["state"] == "running" and status["device"]["input"] == "connected"
    assert status["device"]["hard_keys"] is True


def test_the_exporter_s_displays_replace_the_device_s(streamed: FakeOperator):
    cluster = {"id": "display_0", "label": "Cluster", "width": 10, "height": 20}
    driver = hmi_of(make_device(streamed, displays=[cluster]))
    try:
        driver.start()
        assert driver.hmi_info()["displays"] == [cluster]
    finally:
        driver.close()


@pytest.mark.parametrize(
    "options",
    [
        {"codec": "h264"},
        {"max_size": 720},
        {"bit_rate": 1_000_000},
        {"max_fps": 30},
        {"operator_url": "ws://x"},
        {"operator_url": 7},
        {"operator_verify": "no"},
        {"input_relay": 1},
        {"displays": "display_0"},
        {"displays": ["a", "a"]},
        {"displays": [{"name": "a"}]},
        {"scrcpy": True},
        {"device": None},
    ],
)
def test_a_wrong_hmi_option_is_refused_when_the_device_is_built(operator: FakeOperator, options):
    with pytest.raises(Exception, match="hmi|option|must|displays|display|stream"):
        make_device(operator, **options)


def test_the_hmi_option_must_be_a_mapping(operator: FakeOperator):
    from jumpstarter_driver_cuttlefish.driver import Cuttlefish, CuttlefishError

    with pytest.raises(CuttlefishError, match="mapping"):
        Cuttlefish(webui_port=operator.port, hmi=True)  # ty: ignore[invalid-argument-type]
    assert "hmi" not in Cuttlefish(webui_port=operator.port).children


def test_the_operator_is_the_display_vhost_of_a_managed_device_or_the_host_s_own():
    from jumpstarter_driver_cuttlefish.driver import Cuttlefish

    managed = hmi_of(Cuttlefish(webui_port=2090, turn_port=3478, hmi={}))
    assert managed._operator_url() == "http://127.0.0.1:2090"
    standalone = hmi_of(Cuttlefish(host="cf.example", scheme="https", hmi={}))
    assert standalone._operator_url() == "https://cf.example:1080"
    named = hmi_of(Cuttlefish(webrtc_url="https://cf.example:1443", hmi={}))
    assert named._operator_url() == "https://cf.example:1443"
    assert hmi_of(Cuttlefish(hmi={"operator_url": "http://10.0.0.5:1080"}))._operator_url() == "http://10.0.0.5:1080"


# -- a viewer's session ------------------------------------------------------------------------------------------------


def test_a_viewer_s_session_becomes_the_operator_s_messages(operator: FakeOperator):
    driver = hmi_of(make_device(operator, control=False))
    try:
        with serve(driver) as client, cast("HmiClient", client).webrtc() as signal:
            session = signal.session
            relay = {"port": 3478, "transport": "tcp", "username": "cvd", "credential": "cuttlefish"}
            assert session["relay"] == relay
            assert session["ice_servers"] == []
            assert session["channels"] == list(CHANNELS)
            assert [display["id"] for display in session["displays"]] == ["display_0", "display_1"]
            (connection,) = operator.connections()
            assert operator.sent() == []  # the device is asked for nothing until the viewer is ready
            signal.ready()
            wait_for(lambda: operator.sent("request-offer"), what="the request for the offer")
            turn = {"urls": ["turn:127.0.0.1:3478?transport=tcp"], "username": "cvd", "credential": "cuttlefish"}
            assert operator.sent() == [{"type": "request-offer", "ice_servers": [turn]}]  # the device's own side

            offer = fake_offer(session_displays(session), audio=True)
            operator.push(connection, {"type": "offer", "sdp": offer})
            line = "candidate:1 1 udp 2122260223 10.0.2.15 40000 typ host"
            operator.push(connection, {"type": "ice-candidate", "candidate": line, "mid": "1", "mLineIndex": 1})
            got = signal.read(10)
            assert got is not None and got["type"] == "offer" and got["sdp"] == offer
            assert got["tracks"] == [
                {"mid": "0", "kind": "video", "display": "display_0"},
                {"mid": "1", "kind": "video", "display": "display_1"},
                {"mid": "2", "kind": "audio", "display": None},
                {"mid": "3", "kind": "application", "display": None},
            ]
            assert signal.read(10) == {"type": "candidate", "candidate": line, "sdpMid": "1", "sdpMLineIndex": 1}

            signal.answer(fake_answer(offer))
            signal.candidate(FAKE_CANDIDATE, sdp_mid="1")  # only its mid: the index is the offer's
            signal.candidate(FAKE_CANDIDATE, sdp_mline_index=2, username_fragment="abcd")
            signal.candidate("", sdp_mid="0")  # the end of the candidates is not the streamer's business
            wait_for(lambda: len(operator.sent("ice-candidate")) == 2, what="the candidates")
            first = {"candidate": FAKE_CANDIDATE, "sdpMid": "1", "sdpMLineIndex": 1}
            second = {"candidate": FAKE_CANDIDATE, "sdpMid": "2", "sdpMLineIndex": 2}
            assert operator.sent()[1:] == [
                {"type": "answer", "sdp": fake_answer(offer)},
                {"type": "ice-candidate", "candidate": first},
                {"type": "ice-candidate", "candidate": second},
            ]
            assert operator.aborted is None
    finally:
        driver.close()


def session_displays(session: dict) -> tuple:
    from jumpstarter_driver_hmi.webrtc import DisplayCaps

    return tuple(DisplayCaps(d["id"], "", d["width"], d["height"]) for d in session["displays"])


def test_a_malformed_message_of_a_viewer_is_refused_before_it_reaches_the_operator(operator: FakeOperator):
    """The candidate that took three devices down, and everything like it: the fake operator aborts as the real
    streamer does when it is forwarded one, and it is forwarded none.
    """
    driver = hmi_of(make_device(operator, control=False))
    try:
        with serve(driver) as client, cast("HmiClient", client).webrtc() as signal:
            (connection,) = operator.connections()
            signal.ready()
            wait_for(lambda: operator.sent("request-offer"), what="the request for the offer")
            offer = fake_offer(session_displays(signal.session))
            operator.push(connection, {"type": "offer", "sdp": offer})
            assert signal.read(10)["type"] == "offer"  # ty: ignore[not-subscriptable]
            signal.answer(fake_answer(offer))
            whole = {"candidate": FAKE_CANDIDATE, "sdpMid": "0", "sdpMLineIndex": 0}
            wrong: list[Any] = [
                # the device's own shape: the candidate as a bare string beside mid and mLineIndex
                {"type": "ice-candidate", "candidate": FAKE_CANDIDATE, "mid": "0", "mLineIndex": 0},
                {"type": "candidate", "candidate": FAKE_CANDIDATE, "mid": "0", "mLineIndex": 0},
                {"type": "ice-candidate", "candidate": whole},
                {"type": "candidate", "candidate": whole},
                {"type": "candidate", "candidate": FAKE_CANDIDATE},
                {"type": "candidate", "candidate": FAKE_CANDIDATE, "sdpMid": "9"},
                {"type": "candidate", "candidate": FAKE_CANDIDATE, "sdpMLineIndex": "0"},
                {"type": "candidate", "candidate": "not a candidate", "sdpMid": "0"},
                {"type": "candidate", "candidate": None, "sdpMid": "0"},
                {"type": "request-offer", "ice_servers": [{"urls": "turn:evil.example"}]},
                {"type": "answer", "sdp": {"sdp": "v=0"}},
                {"payload": {"type": "ice-candidate", "candidate": FAKE_CANDIDATE}},
                ["ice-candidate"],
            ]
            for message in wrong:
                signal.send(message)
                answer = signal.read(10)
                assert answer is not None and answer["type"] == "error", (message, answer)
            # everything before this has been taken: one good candidate, in the one shape the streamer survives
            signal.candidate(FAKE_CANDIDATE, sdp_mid="0")
            wait_for(lambda: operator.sent("ice-candidate"), what="the good candidate")
            assert operator.sent() == [
                operator.sent("request-offer")[0],
                {"type": "answer", "sdp": fake_answer(offer)},
                {"type": "ice-candidate", "candidate": whole},
            ]
            assert operator.aborted is None
    finally:
        driver.close()


def test_the_fake_operator_aborts_on_the_candidate_shape_the_real_streamer_aborts_on(operator: FakeOperator):
    """The fake is as fragile as the device, or the test above would prove nothing."""
    from .operator import Operator

    api = Operator(operator.url)
    connection, _ = api.connect(operator.device_id)
    api.forward(connection, {"type": "ice-candidate", "candidate": FAKE_CANDIDATE, "mid": "0", "mLineIndex": 0})
    assert operator.aborted is not None and "aborted on the candidate" in operator.aborted
    with pytest.raises(Exception, match="502"):
        api.infra_config()


def test_a_device_that_refuses_the_session_ends_it_with_its_reason(operator: FakeOperator):
    driver = hmi_of(make_device(operator, control=False))
    try:
        with serve(driver) as client, cast("HmiClient", client).webrtc() as signal:
            (connection,) = operator.connections()
            operator.push(connection, {"type": "error", "error": "too many clients"})
            closed = signal.read(10)
            assert closed == {"type": "closed", "reason": "the device refused the session: too many clients"}
    finally:
        driver.close()


def test_a_device_that_is_not_running_refuses_a_session_and_a_start(operator: FakeOperator):
    device = make_device(operator)

    def off() -> str:
        raise RuntimeError("no WebRTC device ID in inventory for cvd/1; power on the CVD first")

    device._webrtc_device_id = off
    driver = hmi_of(device)
    try:
        with serve(driver) as client:
            with pytest.raises(HmiStreamClosedError), cast("HmiClient", client).webrtc(timeout=10):
                pass
            with pytest.raises(Exception, match="power on the CVD first"):
                cast("HmiClient", client).start()
        assert operator.connections() == []
    finally:
        driver.close()


def test_the_relay_stream_is_the_pod_s_turn_listener():
    class Echo(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            while data := self.request.recv(4096):
                self.request.sendall(data)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo) as turn:
        turn.daemon_threads = True
        threading.Thread(target=turn.serve_forever, daemon=True).start()
        fake = FakeOperator(turn_port=turn.server_address[1])
        driver = hmi_of(make_device(fake, control=False))
        try:
            with serve(driver) as client, client.stream("webrtc_relay") as relay:
                relay.send(b"allocate")
                assert relay.receive() == b"allocate"
        finally:
            driver.close()
            fake.close()
            turn.shutdown()


# -- the exporter's own connection, and input --------------------------------------------------------------------------


def test_the_input_connection_takes_no_media_and_makes_the_stock_client_s_channels(rig):
    operator, driver, client = rig
    client.start()
    streamer = operator.streamer
    own = source_of(driver).input_connection
    assert own is not None and operator.connections() == [own]
    (answer,) = streamer.answers
    media = [section for section in answer.split("m=")[1:] if section.startswith(("video", "audio"))]
    # two displays and the sound: nothing of them is encoded for this connection
    assert len(media) == 3 and all("a=inactive" in section for section in media)
    # its candidates are in its SDP: none is sent on its own
    assert [payload["type"] for payload in operator.sent()] == ["request-offer", "answer"]
    assert streamer.errors == []


def test_several_contacts_on_several_displays_reach_the_streamer_as_its_multi_touch(rig):
    operator, _, client = rig
    with client.input() as stream:
        stream.touch("down", 100, 200, id=41)  # the first display, by default
        stream.touch("down", 300, 400, id=42)  # a second finger: another contact number
        stream.display = "display_1"
        stream.touch("down", 50, 60, id=43, size=(400, 600))
        stream.touch("move", 9999, 9999, id=43)  # held to its own display
        stream.display = None
        stream.touch("up", 100, 200, id=41)
        stream.touch("down", 500, 100, id=44)  # the contact number of the finger that left is free again
        assert settle(stream) == []
        inputs = operator.streamer.inputs
        wait_for(lambda: len(inputs) == 6, what="the six touches")
        got = [{k: v for k, v in message.items() if k != "at"} for message in inputs]
        assert got == [
            {"type": "multi-touch", "id": [0], "x": [100], "y": [200], "down": 1, "device_label": "display_0"},
            {"type": "multi-touch", "id": [1], "x": [300], "y": [400], "down": 1, "device_label": "display_0"},
            {"type": "multi-touch", "id": [2], "x": [50], "y": [60], "down": 1, "device_label": "display_1"},
            {"type": "multi-touch", "id": [2], "x": [399], "y": [599], "down": 1, "device_label": "display_1"},
            {"type": "multi-touch", "id": [0], "x": [100], "y": [200], "down": 0, "device_label": "display_0"},
            {"type": "multi-touch", "id": [0], "x": [500], "y": [100], "down": 1, "device_label": "display_0"},
        ]
    # the stream ended with three contacts down: each is lifted on its own display
    wait_for(lambda: len(inputs) == 9, what="the contacts to be lifted")
    lifted = sorted((message["device_label"], message["id"][0], message["down"]) for message in inputs[6:])
    assert lifted == [("display_0", 0, 0), ("display_0", 1, 0), ("display_1", 2, 0)]


def test_a_touch_on_a_display_the_device_does_not_have_is_refused(rig):
    operator, _, client = rig
    with client.input() as stream:
        stream.display = "display_7"
        stream.touch("down", 1, 1)
        stream.display = "display_1"
        stream.touch("down", 1, 1, size=(1080, 600))  # the other display's size
        errors = settle(stream)
        assert len(errors) == 2 and "no display display_7" in errors[0] and "400x600" in errors[1]
        assert operator.streamer.inputs == []


def test_keyboard_keys_go_to_the_streamer_by_their_code(rig):
    operator, _, client = rig
    with client.input() as stream:
        stream.press("KeyA", modifiers=("ShiftLeft",))
        stream.keyboard("Lang1", True)  # a code the streamer has no key for
        errors = settle(stream)
        assert errors == ["this HMI does not take the key Lang1"]
        inputs = operator.streamer.inputs
        wait_for(lambda: len(inputs) == 4, what="the keys")
        assert [(m["type"], m["keycode"], m["event_type"]) for m in inputs] == [
            ("keyboard", "ShiftLeft", "keydown"),
            ("keyboard", "KeyA", "keydown"),
            ("keyboard", "KeyA", "keyup"),
            ("keyboard", "ShiftLeft", "keyup"),
        ]


def test_hard_keys_are_buttons_of_the_device_control_channel(rig):
    operator, _, client = rig
    controls = operator.streamer.controls
    with client.input() as stream:
        stream.key("HOME")
        wait_for(lambda: len(controls) == 2, what="the short press")
        stream.key("VOLUME_UP", "long")
        wait_for(lambda: len(controls) == 4, what="the long press")
        stream.key("BACK", "down")
        stream.key("BACK", "up")
        stream.key("POWER")  # not offered unless the exporter lists it
        stream.key("ASSIST")
        errors = settle(stream)
        assert errors == ["this HMI has no key POWER", "this HMI has no key ASSIST"]
        wait_for(lambda: len(controls) == 6, what="the down and the up")
    assert [(m["command"], m["button_state"]) for m in controls] == [
        ("home", "down"),
        ("home", "up"),
        ("volumeup", "down"),
        ("volumeup", "up"),
        ("back", "down"),
        ("back", "up"),
    ]
    short, long = controls[1]["at"] - controls[0]["at"], controls[3]["at"] - controls[2]["at"]
    assert 0.03 < short < 0.6 < long < 3.0
    assert operator.streamer.inputs == []  # none of it on the input channel


def test_the_power_key_is_taken_once_the_exporter_lists_it(streamed: FakeOperator):
    power = {"key": "POWER", "label": "Sleep", "presses": ["short"]}
    driver = hmi_of(make_device(streamed, hard_keys=["HOME", power]))
    streamer = streamed.streamer
    assert streamer is not None
    try:
        with serve(driver) as client, cast("HmiClient", client).input() as stream:
            assert "POWER" in cast("HmiClient", client).hmi_info()["input"]["keys"]
            stream.key("POWER")
            stream.key("POWER", "long")  # a press the exporter did not give it
            assert len(settle(stream)) == 1
            wait_for(lambda: len(streamer.controls) == 2, what="the press")
        assert [m["command"] for m in streamer.controls] == ["power", "power"]
    finally:
        driver.close()


def test_a_view_only_hmi_makes_no_connection_of_its_own_and_takes_no_input(streamed: FakeOperator):
    driver = hmi_of(make_device(streamed, control=False))
    try:
        with serve(driver) as client:
            hmi = cast("HmiClient", client)
            assert hmi.start()["state"] == "running"
            assert streamed.connections() == [] and source_of(driver).input_connection is None
            with pytest.raises(HmiStreamClosedError), hmi.input():
                pass
            with hmi.webrtc() as signal:  # the picture is there all the same
                signal.ready()
                assert signal.read(15)["type"] == "offer"  # ty: ignore[not-subscriptable]
    finally:
        driver.close()


def test_stop_closes_the_input_connection_and_a_new_start_makes_another(rig):
    operator, driver, client = rig
    client.start()
    first = source_of(driver).input_connection
    assert client.stop()["state"] == "stopped"
    assert source_of(driver).input_connection is None
    client.start()
    second = source_of(driver).input_connection
    assert second is not None and second != first
    with client.input() as stream:
        stream.touch("down", 1, 2)
        assert settle(stream) == []
        wait_for(lambda: operator.streamer.inputs, what="the touch on the new connection")


def test_a_device_that_goes_away_ends_the_hmi_and_says_why(rig, monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_cuttlefish.hmi.operator.POLL_SLOW_S", 0.02)
    operator, _, client = rig
    client.start()
    operator.aborted = "the device was powered off"  # the operator answers nothing more
    wait_for(lambda: client.status()["state"] != "running", what="the HMI to notice", timeout=20)
    status = client.status()
    assert status["state"] in ("error", "stopped") and "signaling is gone" in (status["error"] or "")
    operator.aborted = None


def test_a_streamer_that_never_offers_fails_the_start_in_time_and_leaves_nothing(operator: FakeOperator):
    driver = hmi_of(make_device(operator, start_timeout_s=1.0))
    try:
        began = time.monotonic()
        with pytest.raises(RuntimeError, match="did not connect in time"):
            driver.start()
        assert time.monotonic() - began < 10
        assert driver.status()["state"] == "error"
        wait_for(
            lambda: not [t for t in threading.enumerate() if t.name == "cuttlefish-hmi-poll" and t.is_alive()],
            what="the poll thread to end",
        )
    finally:
        driver.close()


# -- the displays, before anything has connected -----------------------------------------------------------------------


def test_the_displays_and_their_sizes_are_known_from_the_inventory_before_any_viewer(streamed: FakeOperator):
    """Right after power on: nothing has connected to the streamer, and ``hmi info`` says the displays."""
    driver = hmi_of(make_device(streamed, inventory=True))
    try:
        with serve(driver) as client:
            info = cast("HmiClient", client).hmi_info()
            assert info["displays"] == [
                {"id": "display_0", "label": "Display 0", "width": 1080, "height": 600},
                {"id": "display_1", "label": "Display 1", "width": 400, "height": 600},
            ]
            assert (info["width"], info["height"]) == (1080, 600)
            assert streamed.connections() == []  # the streamer was not asked: the inventory was
    finally:
        driver.close()


def test_a_tap_works_with_no_viewer_when_the_streamer_registers_no_sizes(streamed: FakeOperator):
    """What a real device was seen to do: ``j cuttlefish hmi tap`` with no ``w`` and ``h``, on each display."""
    streamed.registers_sizes = False
    driver = hmi_of(make_device(streamed, inventory=True))
    streamer = streamed.streamer
    assert streamer is not None
    try:
        with serve(driver) as client, cast("HmiClient", client).input() as stream:
            stream.tap(792, 334, hold=0)
            stream.display = "display_1"
            stream.tap(9999, 9999, hold=0)  # held to the second display's own size
            assert settle(stream) == []
            wait_for(lambda: len(streamer.inputs) == 4, what="the two taps")
            got = [(m["device_label"], m["x"][0], m["y"][0], m["down"]) for m in streamer.inputs]
            assert got == [
                ("display_0", 792, 334, 1),
                ("display_0", 792, 334, 0),
                ("display_1", 399, 599, 1),
                ("display_1", 399, 599, 0),
            ]
    finally:
        driver.close()


def test_without_an_inventory_a_display_of_no_size_still_wants_the_size_said(streamed: FakeOperator):
    streamed.registers_sizes = False
    driver = hmi_of(make_device(streamed))
    try:
        with serve(driver) as client, cast("HmiClient", client).input() as stream:
            stream.tap(10, 10, hold=0)
            errors = settle(stream)
            assert len(errors) == 2 and all("w and h" in error for error in errors)
            stream.tap(10, 10, hold=0, size=(1080, 600))
            assert settle(stream) == []
    finally:
        driver.close()


def test_the_inventory_is_asked_again_after_a_while_and_at_every_start(streamed: FakeOperator, monkeypatch):
    device = make_device(streamed, inventory=True)
    asked: list[float] = []
    listed = device._backend.get_cvd
    device._backend.get_cvd = lambda group, name: (asked.append(time.monotonic()), listed(group, name))[1]
    driver = hmi_of(device)
    try:
        for _ in range(5):
            driver.hmi_info()
        assert len(asked) == 1  # not at every call
        monkeypatch.setattr("jumpstarter_driver_cuttlefish.hmi.source.INVENTORY_EVERY_S", 0.0)
        streamed.displays = (("display_0", 1920, 1080),)  # the device was made anew, with another display
        assert [d["width"] for d in driver.hmi_info()["displays"]] == [1920]
        monkeypatch.setattr("jumpstarter_driver_cuttlefish.hmi.source.INVENTORY_EVERY_S", 3600.0)
        streamed.displays = (("display_0", 1080, 600), ("display_1", 400, 600))
        driver.start()  # a start asks, whenever it was last asked
        assert [d["width"] for d in driver.hmi_info()["displays"]] == [1080, 400]
    finally:
        driver.close()


def test_the_exporter_s_displays_are_not_replaced_by_the_inventory_s(streamed: FakeOperator):
    cluster = {"id": "display_0", "label": "Cluster", "width": 10, "height": 20}
    driver = hmi_of(make_device(streamed, inventory=True, displays=[cluster]))
    try:
        assert driver.hmi_info()["displays"] == [cluster]
    finally:
        driver.close()


# -- the streamer is not opened and closed in quick succession ---------------------------------------------------------


def test_sessions_opened_and_closed_in_quick_succession_reach_the_device_spaced_out(operator: FakeOperator):
    """What aborted a real streamer: three sessions opened and closed within about three seconds. The exporter makes
    each wait its turn, so the device sees them an interval apart however fast a client asks.
    """
    driver = hmi_of(make_device(operator, control=False, session_interval_s=0.4))
    connected: list[float] = []
    connect = operator.connect
    operator.connect = lambda: (connected.append(time.monotonic()), connect())[1]  # ty: ignore[invalid-assignment]
    try:
        with serve(driver) as client:
            for _ in range(4):
                with cast("HmiClient", client).webrtc(timeout=20):
                    pass
        gaps = [b - a for a, b in itertools.pairwise(connected)]
        assert len(connected) == 4 and all(gap >= 0.38 for gap in gaps), gaps
        assert driver.status()["device"]["spacing"]["waited"] == 3
    finally:
        driver.close()


def test_a_session_that_would_wait_too_long_is_refused_and_never_reaches_the_device(
    operator: FakeOperator, monkeypatch
):
    monkeypatch.setattr("jumpstarter_driver_cuttlefish.hmi.source.SESSION_WAIT_S", 0.2)
    driver = hmi_of(make_device(operator, control=False, session_interval_s=30))
    try:
        with serve(driver) as client:
            hmi = cast("HmiClient", client)
            with hmi.webrtc(timeout=20), pytest.raises(HmiStreamClosedError), hmi.webrtc(timeout=20):
                pass
            assert len(operator.connections()) == 1
            assert hmi.status()["device"]["spacing"]["refused"] == 1
    finally:
        driver.close()


def test_the_exporter_s_own_connection_takes_its_turn_like_a_viewer_s(streamed: FakeOperator):
    driver = hmi_of(make_device(streamed, session_interval_s=0.5))
    connected: list[float] = []
    connect = streamed.connect
    streamed.connect = lambda: (connected.append(time.monotonic()), connect())[1]  # ty: ignore[invalid-assignment]
    try:
        driver.start()  # the input connection
        driver.stop()
        driver.start()  # and again at once: it waits for the streamer to have let go of the first
        assert len(connected) == 2 and connected[1] - connected[0] >= 0.48
    finally:
        driver.close()


@pytest.mark.parametrize("interval", [-1, 61, "2", True, None])
def test_an_interval_that_is_not_one_is_refused(operator: FakeOperator, interval):
    with pytest.raises(Exception, match="session_interval_s"):
        make_device(operator, session_interval_s=interval)
