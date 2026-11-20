"""The operator's messages and its polling API, against the fake operator (no WebRTC stack)."""

from __future__ import annotations

import itertools
import threading
import time
from typing import Any

import pytest
from jumpstarter_driver_hmi.testing import FAKE_CANDIDATE
from jumpstarter_driver_hmi.webrtc import DisplayCaps, IceCandidate, IceServer, Relay

from .fakes import DEVICE_ID, FakeOperator
from .operator import (
    CHANNELS,
    Connection,
    Operator,
    OperatorError,
    SessionGate,
    answer_payload,
    candidate_payload,
    device_displays,
    device_message,
    inventory_displays,
    merge_displays,
    request_offer_payload,
    session_info,
)

TURN = {"urls": ["turn:127.0.0.1:3478?transport=tcp"], "username": "cvd", "credential": "cuttlefish"}


def wait_for(condition: Any, what: str, timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    while not (value := condition()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)
    return value


# -- the messages ------------------------------------------------------------------------------------------------------


def test_a_client_s_candidate_is_an_object_with_its_line_its_mid_and_its_index():
    assert candidate_payload(IceCandidate(FAKE_CANDIDATE, "0", 0)) == {
        "type": "ice-candidate",
        "candidate": {"candidate": FAKE_CANDIDATE, "sdpMid": "0", "sdpMLineIndex": 0},
    }
    # nothing else of the interface's candidate is the streamer's business
    assert "usernameFragment" not in candidate_payload(IceCandidate(FAKE_CANDIDATE, "1", 1, "abcd"))["candidate"]


@pytest.mark.parametrize(
    "candidate",
    [
        IceCandidate(FAKE_CANDIDATE),
        IceCandidate(FAKE_CANDIDATE, "0"),
        IceCandidate(FAKE_CANDIDATE, None, 0),
        IceCandidate(FAKE_CANDIDATE, "", 0),
        IceCandidate(FAKE_CANDIDATE, "0", -1),
        IceCandidate(FAKE_CANDIDATE, "0", True),
        IceCandidate("", "0", 0),
        IceCandidate("842163049 1 udp 1 192.0.2.7 9 typ host", "0", 0),
        IceCandidate({"candidate": FAKE_CANDIDATE}, "0", 0),  # ty: ignore[invalid-argument-type]
    ],
)
def test_a_candidate_that_lacks_what_the_streamer_reads_is_never_made_into_a_message(candidate):
    with pytest.raises(ValueError):
        candidate_payload(candidate)


def test_the_request_and_the_answer_are_the_operator_s_messages():
    assert request_offer_payload([TURN]) == {"type": "request-offer", "ice_servers": [TURN]}
    assert answer_payload("v=0\r\n") == {"type": "answer", "sdp": "v=0\r\n"}
    for wrong in ("", "hello", None, 7):
        with pytest.raises(ValueError):
            answer_payload(wrong)  # ty: ignore[invalid-argument-type]


def test_the_device_s_messages_become_the_interface_s():
    assert device_message({"type": "offer", "sdp": "v=0\r\n"}) == ("offer", "v=0\r\n")
    line = "candidate:1 1 udp 2122260223 10.0.2.15 40000 typ host"
    assert device_message({"type": "ice-candidate", "candidate": line, "mid": "0", "mLineIndex": 0}) == (
        "candidate",
        IceCandidate(line, "0", 0),
    )
    assert device_message({"type": "ice-candidate", "candidate": "a=" + line, "mLineIndex": 2}) == (
        "candidate",
        IceCandidate(line, None, 2),
    )
    whole = {"candidate": line, "sdpMid": "1", "sdpMLineIndex": 1}
    assert device_message({"type": "ice-candidate", "candidate": whole}) == ("candidate", IceCandidate(line, "1", 1))
    assert device_message({"type": "error", "error": "no such client"}) == ("error", "no such client")
    assert device_message({"type": "error"}) == ("error", "the device reported an error")


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "offer",
        [],
        {},
        {"type": "offer"},
        {"type": "offer", "sdp": 7},
        {"type": "answer", "sdp": "v=0"},
        {"type": "ice-candidate"},
        {"type": "ice-candidate", "candidate": "", "mid": "0"},
        {"type": "ice-candidate", "candidate": "candidate:1 1 udp 1 10.0.0.1 9 typ host"},
        {"type": "ice-candidate", "candidate": 7, "mid": "0", "mLineIndex": 0},
        {"type": "device_info"},
    ],
)
def test_a_message_of_the_device_the_interface_has_no_use_for_is_dropped(payload):
    assert device_message(payload) is None


def test_the_loopback_turn_server_of_the_operator_is_the_relay_a_viewer_is_told():
    info = session_info({"ice_servers": [TURN]})
    assert info.relay == Relay(3478, "cvd", "cuttlefish")
    assert info.ice_servers == ()  # 127.0.0.1 there is not the viewer's: it is not told as a server
    assert info.channels == CHANNELS and "input-channel" in CHANNELS and len(CHANNELS) == 9


def test_other_ice_servers_are_passed_on_and_malformed_ones_left_out():
    config = {
        "ice_servers": [
            {"urls": ["stun:stun.l.google.com:19302"]},
            {"urls": "turn:turn.example.org:3478", "username": "u", "credential": "c"},
            {"urls": ["http://example.org"]},
            {"urls": []},
            "stun:x",
            {"urls": ["turn:localhost:5349?transport=tcp"], "username": "a", "credential": "b"},
        ]
    }
    info = session_info(config)
    assert info.ice_servers == (
        IceServer(("stun:stun.l.google.com:19302",)),
        IceServer(("turn:turn.example.org:3478",), "u", "c"),
    )
    assert info.relay == Relay(5349, "a", "b")
    for nothing in (None, [], {}, {"ice_servers": "x"}):
        assert session_info(nothing) == session_info({"ice_servers": []})
        assert session_info(nothing).relay is None


def test_the_displays_are_the_ones_the_device_registered_with():
    registered = {
        "displays": [
            {"stream_id": "display_0", "x_res": 1080, "y_res": 600, "dpi": 160},
            {"stream_id": "display_1", "x_res": 400, "y_res": 600},
            {"stream_id": "display_1", "x_res": 1, "y_res": 1},
            {"stream_id": "not a display", "x_res": 1, "y_res": 1},
            {"stream_id": "display_2", "x_res": 0, "y_res": 600},
            {"x_res": 10, "y_res": 10},
            "display_3",
        ]
    }
    assert device_displays(registered) == (
        DisplayCaps("display_0", "", 1080, 600),
        DisplayCaps("display_1", "", 400, 600),
        DisplayCaps("display_2"),
    )
    for nothing in (None, {}, {"displays": None}, {"displays": {}}):
        assert device_displays(nothing) == ()


# -- the polling API ---------------------------------------------------------------------------------------------------


def test_the_operator_is_asked_as_the_display_vhost_allows(operator: FakeOperator):
    api = Operator(operator.url)
    assert api.infra_config() == {"ice_servers": [TURN]}
    connection, info = api.connect(DEVICE_ID)
    assert connection == "conn-1" and [d["stream_id"] for d in info["displays"]] == ["display_0", "display_1"]
    api.forward(connection, {"type": "request-offer", "ice_servers": []})
    assert operator.sent() == [{"type": "request-offer", "ice_servers": []}]
    operator.push(connection, {"type": "offer", "sdp": "v=0"})
    operator.push(connection, {"type": "error", "error": "x"})
    assert api.messages(connection, 0) == [
        {"payload": {"type": "offer", "sdp": "v=0"}},
        {"payload": {"type": "error", "error": "x"}},
    ]
    assert api.messages(connection, 1) == [{"payload": {"type": "error", "error": "x"}}]
    assert api.messages(connection, 2) == []
    assert operator.refused == []  # a loopback Host and no Origin: what the vhost wants


def test_a_device_that_is_not_there_gives_no_connection(operator: FakeOperator):
    with pytest.raises(OperatorError, match="did not take POST /polled_connections"):
        Operator(operator.url).connect("cvd_9-9-9")


def test_an_operator_that_is_not_there_is_an_operator_error():
    with pytest.raises(OperatorError, match="infra_config"):
        Operator("http://127.0.0.1:9", timeout_s=2).infra_config()


@pytest.mark.parametrize(
    "answer", [{}, {"connection_id": ""}, {"connection_id": "../../devices"}, {"connection_id": []}, []]
)
def test_a_connection_id_that_could_not_be_part_of_a_path_is_refused(requests_mock, answer):
    requests_mock.post("http://operator.test/polled_connections", json=answer)
    with pytest.raises(OperatorError, match="no connection"):
        Operator("http://operator.test").connect(DEVICE_ID)


def test_a_numeric_connection_id_is_taken(requests_mock):
    requests_mock.post("http://operator.test/polled_connections", json={"connection_id": 7, "device_info": None})
    assert Operator("http://operator.test").connect(DEVICE_ID) == ("7", {})


def test_an_answer_that_is_not_what_the_api_says_is_an_operator_error(requests_mock):
    requests_mock.get("http://operator.test/infra_config", json=[])
    requests_mock.get("http://operator.test/polled_connections/c/messages", json={"error": "x"})
    requests_mock.post("http://operator.test/polled_connections/c/:forward", text="<html>")
    requests_mock.post("http://operator.test/polled_connections", text="<html>502 Bad Gateway</html>")
    api = Operator("http://operator.test")
    with pytest.raises(OperatorError, match="not an object"):
        api.infra_config()
    with pytest.raises(OperatorError, match="not a list"):
        api.messages("c", 0)
    with pytest.raises(OperatorError, match="not JSON"):
        api.connect(DEVICE_ID)
    api.forward("c", {})  # what a forward is answered with is not read


def test_a_connection_gives_the_device_s_messages_in_order_translated(operator: FakeOperator):
    got: list[tuple] = []
    connection = Connection(
        Operator(operator.url), DEVICE_ID, lambda *message: got.append(message), lambda reason: got.append((reason,))
    )
    try:
        assert connection.device_info["displays"][0]["stream_id"] == "display_0"
        operator.push(connection.id, {"type": "offer", "sdp": "v=0"})
        operator.push(connection.id, {"type": "noise"})
        line = "candidate:1 1 udp 1 10.0.0.1 9 typ host"
        operator.push(connection.id, {"type": "ice-candidate", "candidate": line, "mid": "0", "mLineIndex": 0})
        wait_for(lambda: len(got) == 2, "the two messages the interface has a use for")
        assert got == [("offer", "v=0"), ("candidate", IceCandidate(line, "0", 0))]
        connection.send(answer_payload("v=0\r\n"))
        assert operator.sent("answer") == [{"type": "answer", "sdp": "v=0\r\n"}]
    finally:
        connection.close()
    with pytest.raises(OperatorError, match="closed"):
        connection.send(answer_payload("v=0\r\n"))
    assert not [t for t in threading.enumerate() if t.name == "cuttlefish-hmi-poll" and t.is_alive()]


def test_a_connection_whose_operator_stops_answering_says_so_once(operator: FakeOperator, monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_cuttlefish.hmi.operator.POLL_SLOW_S", 0.01)
    closed: list[str] = []
    connection = Connection(Operator(operator.url, timeout_s=1), DEVICE_ID, lambda *message: None, closed.append)
    try:
        operator.aborted = "the device was stopped"
        wait_for(lambda: closed, "the connection to be given up")
        time.sleep(0.2)
        assert len(closed) == 1 and "signaling is gone" in closed[0]
    finally:
        connection.close()


# -- the inventory -----------------------------------------------------------------------------------------------------


def test_the_inventory_lists_the_displays_with_their_sizes_in_order():
    inventory = {"cvds": [{"group": "cvd_1", "displays": ["1080 x 600 ( 120 )", "400 x 600 ( 120 )"]}]}
    assert inventory_displays(inventory) == (
        DisplayCaps("display_0", "", 1080, 600),
        DisplayCaps("display_1", "", 400, 600),
    )
    assert inventory_displays({"cvds": [{"displays": ["720x1280"]}]}) == (DisplayCaps("display_0", "", 720, 1280),)
    # the first device that lists any is the one, and the list ends at what is not a size
    two = {"cvds": [{"displays": []}, {"displays": ["800 X 480 (160)", "?", "1 x 1"]}]}
    assert inventory_displays(two) == (DisplayCaps("display_0", "", 800, 480),)


@pytest.mark.parametrize(
    "inventory",
    [
        None,
        "",
        [],
        {},
        {"cvds": None},
        {"cvds": [None]},
        {"cvds": [{}]},
        {"cvds": [{"displays": "1080 x 600"}]},
        {"cvds": [{"displays": [1080, 600]}]},
        {"cvds": [{"displays": ["0 x 600"]}]},
        {"cvds": [{"displays": ["99999 x 9"]}]},
    ],
)
def test_an_inventory_that_lists_no_display_gives_none(inventory):
    assert inventory_displays(inventory) == ()


def test_the_streamer_says_which_displays_there_are_and_the_inventory_their_sizes():
    listed = (DisplayCaps("display_0", "", 1080, 600), DisplayCaps("display_1", "", 400, 600))
    assert merge_displays((), listed) == listed
    assert merge_displays((DisplayCaps("display_0"), DisplayCaps("display_1")), listed) == listed
    sized = (DisplayCaps("display_0", "", 540, 300), DisplayCaps("cluster"))
    assert merge_displays(sized, listed) == sized  # its own size wins, and a display the inventory has none for stays
    assert merge_displays(sized, ()) == sized
    assert merge_displays((), ()) == ()


# -- spacing out the connections ---------------------------------------------------------------------------------------


def test_the_first_connection_goes_at_once_and_the_next_waits_its_interval():
    gate = SessionGate(0.3)
    began = time.monotonic()
    assert gate.enter(5) == 0.0
    assert 0.2 < gate.enter(5) <= 0.31
    assert 0.25 < time.monotonic() - began < 1.5
    assert (gate.waited, gate.refused) == (1, 0)


def test_a_connection_that_ended_holds_the_next_one_back_too():
    gate = SessionGate(0.3)
    gate.enter(5)
    time.sleep(0.35)  # the interval since it began is over
    gate.left()  # but it ends only now
    assert 0.2 < gate.enter(5) <= 0.31


def test_connections_that_come_together_are_taken_one_interval_apart():
    gate = SessionGate(0.2)
    times: list[float] = []
    threads = [threading.Thread(target=lambda: (gate.enter(5), times.append(time.monotonic()))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    gaps = [b - a for a, b in itertools.pairwise(sorted(times))]
    assert len(times) == 4 and all(gap > 0.15 for gap in gaps)


def test_a_connection_whose_turn_is_too_far_away_is_refused_and_takes_no_turn():
    gate = SessionGate(2.0)
    gate.enter(5)
    with pytest.raises(OperatorError, match="try again in 2 s"):
        gate.enter(0.5)
    assert gate.refused == 1
    assert 1.5 < gate.enter(5) <= 2.01  # the refused one did not push this one back


def test_no_interval_spaces_nothing_out():
    gate = SessionGate(0)
    assert [gate.enter(0) for _ in range(50)] == [0.0] * 50
    gate.left()
    assert gate.enter(0) == 0.0
