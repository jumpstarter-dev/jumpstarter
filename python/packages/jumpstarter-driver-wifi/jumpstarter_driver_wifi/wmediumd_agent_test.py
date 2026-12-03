import json
import socket
import struct
import threading
import time

import pytest

from . import wmediumd_agent
from .wmediumd_agent import (
    ATTR_ADDR_TRANSMITTER,
    ATTR_COOKIE,
    ATTR_FLAGS,
    ATTR_FRAME,
    ATTR_FREQ,
    ATTR_TX_INFO,
    frame_record,
    mac,
)

HERE = bytes.fromhex("7a1610e5e475")  # a station on this side (a phone's randomized address)
THERE = bytes.fromhex("aa744a492992")  # a station on the far side (a head unit's access point)
BROADCAST = b"\xff" * 6
OWN_ACCESS_POINT = bytes.fromhex("020000000000")
FACTORY = bytes.fromhex("0215b2000000")


def frame(receiver: bytes, sender: bytes, body: bytes = b"hello") -> bytes:
    """A data frame: frame control and duration, receiver, sender, BSSID, sequence, then the body."""
    return b"\x08\x00\x00\x00" + receiver + sender + receiver + b"\x00\x00" + body


@pytest.fixture
def bridge(medium):
    """The bridge, in a thread of the test (as a process it is the driver's tests that run it: medium_test.py)."""
    bridge = wmediumd_agent.Bridge(
        medium.path, ("127.0.0.1", 0), mac("02:15:b3:00:00:00"), [mac("02:00:00:00"), mac("02:15:b2")]
    )
    stop = threading.Event()

    def run():
        while not stop.is_set():
            bridge.step(0.05)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert medium.registered.wait(5) and medium.hears_all.wait(5)
        yield bridge.listener.getsockname()[1]
    finally:
        stop.set()
        thread.join(5)
        for end in (bridge.peer, bridge.medium, bridge.listener):
            if end is not None:
                end.close()


@pytest.fixture
def peer(bridge):
    with socket.create_connection(("127.0.0.1", bridge), timeout=5) as connection:
        time.sleep(0.2)  # (until the bridge has taken the connection)
        yield connection


def read_record(connection: socket.socket) -> tuple[int, bytes]:
    def exactly(size):
        data = b""
        while len(data) < size:
            chunk = connection.recv(size - len(data))
            assert chunk, "the bridge closed the frame port"
            data += chunk
        return data

    payload = exactly(struct.unpack(">I", exactly(4))[0])
    return struct.unpack(">I", payload[:4])[0], payload[4:]


def test_a_broadcast_frame_heard_on_the_medium_comes_out_of_the_port(medium, peer):
    probe = frame(BROADCAST, HERE)
    assert medium.deliver(probe, freq=2442)
    assert read_record(peer) == (2442, probe)


def test_every_frame_is_acknowledged_even_with_nobody_at_the_port(medium, bridge):
    for number in range(20):
        assert medium.deliver(frame(BROADCAST, HERE, bytes([number])))


def test_a_frame_from_the_far_side_is_sent_into_the_medium_as_the_bridge_station(medium, peer):
    beacon = frame(BROADCAST, THERE)
    peer.sendall(frame_record(5180, beacon))
    assert medium.wait_for(lambda: medium.transmitted)
    sent = medium.transmitted[0]
    assert sent["frame"] == beacon and sent["freq"] == 5180
    assert sent["station"] == bytes.fromhex("0215b3000000")
    # the medium reads all of these without checking; a frame without one would take the medium down
    assert {ATTR_ADDR_TRANSMITTER, ATTR_FRAME, ATTR_FLAGS, ATTR_TX_INFO, ATTR_COOKIE, ATTR_FREQ} <= sent["attributes"]


def management(kind: int, receiver: bytes, sender: bytes, body: bytes = b"") -> bytes:
    """A management frame: a beacon (0x80), a probe request (0x40), a probe response (0x50)."""
    return bytes([kind, 0, 0, 0]) + receiver + sender + receiver + b"\x00\x00" + body


def test_a_station_that_looks_for_access_points_hears_the_far_ones_at_once(medium, peer):
    """A scan stays on a channel for some thirty milliseconds. The far access point's own answer crosses the
    path twice and comes too late over a long one: its last beacon is said again here, on the channel asked."""
    beacon = management(0x80, BROADCAST, THERE, b"headunit")
    peer.sendall(frame_record(5180, beacon))
    assert medium.wait_for(lambda: len(medium.transmitted) == 1)

    # on another channel the access point is not there to be heard
    assert medium.deliver(management(0x40, BROADCAST, HERE, b"1"), freq=2412)
    assert read_record(peer)[0] == 2412
    assert len(medium.transmitted) == 1

    probe = management(0x40, BROADCAST, HERE, b"2")
    assert medium.deliver(probe, freq=5180)
    assert medium.wait_for(lambda: len(medium.transmitted) == 2)
    assert medium.transmitted[1]["frame"] == beacon and medium.transmitted[1]["freq"] == 5180
    assert read_record(peer) == (5180, probe)  # (and the far access point is asked as before)

    # what is no beacon is not kept: a data frame of the far side is not said twice
    peer.sendall(frame_record(5180, frame(BROADCAST, THERE, b"data")))
    assert medium.wait_for(lambda: len(medium.transmitted) == 3)
    assert medium.deliver(management(0x40, BROADCAST, HERE, b"3"), freq=5180)
    assert medium.wait_for(lambda: len(medium.transmitted) == 4)
    assert medium.transmitted[3]["frame"] == beacon


def test_an_access_point_that_stopped_beaconing_is_not_said_again(medium, peer):
    beacon = management(0x80, BROADCAST, THERE, b"headunit")
    peer.sendall(frame_record(5180, beacon))
    assert medium.wait_for(lambda: len(medium.transmitted) == 1)
    time.sleep(wmediumd_agent.BEACON_AGE + 0.3)
    probe = management(0x40, BROADCAST, HERE)
    assert medium.deliver(probe, freq=5180)
    assert read_record(peer) == (5180, probe)
    assert len(medium.transmitted) == 1


def test_the_far_side_station_is_claimed_once_so_that_frames_to_it_reach_the_bridge(medium, peer):
    peer.sendall(frame_record(2442, frame(BROADCAST, THERE, b"1")) + frame_record(2442, frame(BROADCAST, THERE, b"2")))
    assert medium.wait_for(lambda: len(medium.transmitted) == 2)
    assert medium.claimed == [THERE]
    reply = frame(THERE, HERE)
    assert medium.deliver(reply)
    assert read_record(peer) == (2437, reply)


def test_what_the_far_side_sent_does_not_go_back_to_it(medium, peer):
    peer.sendall(frame_record(2442, frame(BROADCAST, THERE)))
    assert medium.wait_for(lambda: medium.transmitted)
    assert medium.deliver(frame(BROADCAST, THERE))  # the medium gives the bridge its own frame back
    marker = frame(BROADCAST, HERE, b"marker")
    assert medium.deliver(marker)
    assert read_record(peer)[1] == marker


def test_frames_between_stations_of_this_side_stay_on_this_side(medium, peer):
    assert medium.deliver(frame(bytes.fromhex("7a1610e5e476"), HERE))
    marker = frame(BROADCAST, HERE, b"marker")
    assert medium.deliver(marker)
    assert read_record(peer)[1] == marker


def test_the_devices_own_access_point_and_factory_addresses_are_not_passed_on(medium, peer):
    assert medium.deliver(frame(BROADCAST, OWN_ACCESS_POINT))
    assert medium.deliver(frame(BROADCAST, FACTORY))
    marker = frame(BROADCAST, HERE, b"marker")
    assert medium.deliver(marker)
    assert read_record(peer)[1] == marker


def test_the_copy_the_medium_makes_for_each_listener_goes_out_once(medium, peer):
    probe = frame(BROADCAST, HERE)
    assert medium.deliver(probe) and medium.deliver(probe)
    marker = frame(BROADCAST, HERE, b"marker")
    assert medium.deliver(marker)
    assert read_record(peer)[1] == probe
    assert read_record(peer)[1] == marker


def test_a_peer_that_does_not_read_does_not_stall_the_medium(medium, peer):
    big = frame(BROADCAST, HERE, b"x" * 1400)
    for number in range(6000):  # more than the port will hold for a peer that never reads
        assert medium.deliver(big + struct.pack(">I", number), timeout=2), f"frame {number} was not acknowledged"


def test_a_new_connection_replaces_the_old_one(medium, bridge):
    first = socket.create_connection(("127.0.0.1", bridge), timeout=5)
    second = socket.create_connection(("127.0.0.1", bridge), timeout=5)
    time.sleep(0.3)
    probe = frame(BROADCAST, HERE)
    assert medium.deliver(probe)
    assert read_record(second) == (2437, probe)
    assert first.recv(1) == b""  # closed by the bridge
    first.close()
    second.close()


def test_a_record_that_is_not_a_frame_closes_the_connection(medium, peer):
    peer.sendall(struct.pack(">I", 1 << 30))
    assert peer.recv(1) == b""


def test_a_frame_that_waited_too_long_for_a_peer_is_not_sent_to_it(medium, monkeypatch):
    bridge = wmediumd_agent.Bridge(medium.path, ("127.0.0.1", 0), HERE, [])
    try:
        bridge.peer = socket.socket()  # (a peer that is there, and is not reading)
        clock = [1000.0]
        monkeypatch.setattr(wmediumd_agent.time, "monotonic", lambda: clock[0])
        bridge.heard(2437, frame(BROADCAST, HERE, b"old"))
        clock[0] += wmediumd_agent.MAX_AGE + 1
        bridge.heard(2437, frame(BROADCAST, HERE, b"new"))
        assert bridge.next_record()
        assert bytes(bridge.outgoing) == frame_record(2437, frame(BROADCAST, HERE, b"new"))
        assert bridge.stats["dropped"] == 1 and bridge.backlog == 0
    finally:
        bridge.peer.close()
        bridge.listener.close()


class Netlink:
    """The kernel's side of the bridge's netlink socket: what the bridge was sent, and what it then says."""

    def __init__(self, *messages: bytes) -> None:
        self.incoming, self.said = list(messages), []

    def recv(self, size: int) -> bytes:
        return self.incoming.pop(0)

    def send(self, data: bytes) -> int:
        self.said.append((data[16], wmediumd_agent.attributes(data)))
        return len(data)

    def close(self) -> None:
        self.closed = True


def kernel_frame(radio: bytes, frame: bytes, flags: int = 1, freq: int = 5180) -> bytes:
    body = struct.pack("<BBH", wmediumd_agent.CMD_FRAME, 1, 0) + b"".join(
        wmediumd_agent.attribute(kind, payload)
        for kind, payload in (
            (wmediumd_agent.ATTR_ADDR_TRANSMITTER, radio),
            (wmediumd_agent.ATTR_FRAME, frame),
            (wmediumd_agent.ATTR_FLAGS, struct.pack("<I", flags)),
            (wmediumd_agent.ATTR_TX_INFO, bytes(range(8))),
            (wmediumd_agent.ATTR_COOKIE, struct.pack("<Q", 7)),
            (wmediumd_agent.ATTR_FREQ, struct.pack("<I", freq)),
        )
    )
    return struct.pack("<IHHII", 16 + len(body), 0x21, 0, 0, 0) + body


def hwsim(*messages: bytes) -> tuple[wmediumd_agent.Hwsim, Netlink]:
    medium, kernel = object.__new__(wmediumd_agent.Hwsim), Netlink(*messages)
    medium.sock = kernel  # ty: ignore[invalid-assignment]
    medium.family, medium.sequence, medium.radios = 0x21, 0, set()
    return medium, kernel


def test_without_wmediumd_the_bridge_is_the_medium_of_the_kernels_radios():
    ap, sta = bytes.fromhex("420000000000"), bytes.fromhex("420000000100")
    beacon, probe = frame(BROADCAST, HERE), frame(BROADCAST, THERE, b"probe")
    medium, kernel = hwsim(kernel_frame(ap, beacon), kernel_frame(sta, probe, flags=2))

    # The first radio to send: it is told that it was heard, and there is nobody here to give the frame to.
    assert medium.receive() == (5180, beacon)
    ((command, told),) = kernel.said
    assert command == wmediumd_agent.CMD_TX_INFO_FRAME
    assert told[wmediumd_agent.ATTR_ADDR_TRANSMITTER] == ap
    assert struct.unpack("<I", told[wmediumd_agent.ATTR_FLAGS])[0] == 1 | wmediumd_agent.TX_STAT_ACK
    assert told[wmediumd_agent.ATTR_TX_INFO] == bytes(range(8))
    assert told[wmediumd_agent.ATTR_COOKIE] == struct.pack("<Q", 7)

    # The second: a frame that wants no acknowledgement is not said to have had one, and the first radio is
    # given the frame, on the frequency it was sent on.
    kernel.said.clear()
    assert medium.receive() == (5180, probe)
    (_, told), (command, given) = kernel.said
    assert struct.unpack("<I", told[wmediumd_agent.ATTR_FLAGS])[0] == 2
    assert command == wmediumd_agent.CMD_FRAME
    assert given[wmediumd_agent.ATTR_ADDR_RECEIVER] == ap and given[wmediumd_agent.ATTR_FRAME] == probe
    assert struct.unpack("<I", given[wmediumd_agent.ATTR_FREQ])[0] == 5180

    # A frame from the far side is given to every radio here.
    kernel.said.clear()
    far = frame(HERE, THERE, b"from afar")
    medium.transmit(5180, far)
    assert sorted(given[wmediumd_agent.ATTR_ADDR_RECEIVER] for _, given in kernel.said) == [ap, sta]
    assert all(given[wmediumd_agent.ATTR_FRAME] == far for _, given in kernel.said)


def test_what_the_kernel_says_that_is_not_a_frame_is_nothing():
    error = struct.pack("<IHHIIi", 36, wmediumd_agent.NLMSG_ERROR, 0, 0, 0, 0) + bytes(16)
    medium, kernel = hwsim(error, b"short")
    assert medium.receive() is None and medium.receive() is None
    assert kernel.said == []


def test_the_medium_is_wmediumd_or_the_kernel_not_both():
    with pytest.raises(SystemExit):
        wmediumd_agent.main(["--hwsim", "--api-socket", "/tmp/x"])
    with pytest.raises(SystemExit):
        wmediumd_agent.main([])


def test_the_command_line_says_where_the_medium_and_the_port_are(monkeypatch):
    made = {}

    class Ran:
        def __init__(self, api_socket, listen, station, ignore):
            made.update(api_socket=api_socket, listen=listen, station=station, ignore=ignore)

        def run(self):
            raise KeyboardInterrupt  # (as when the driver stops it)

    monkeypatch.setattr(wmediumd_agent, "Bridge", Ran)
    with pytest.raises(SystemExit) as stopped:
        wmediumd_agent.main(["--api-socket", "/run/wmediumd*", "--listen", ":7311", "--ignore", "02:00,02:15:b2"])
    assert stopped.value.code == 0
    assert made == {
        "api_socket": "/run/wmediumd*",
        "listen": ("127.0.0.1", 7311),
        "station": mac("02:15:f1:00:01:00"),
        "ignore": [b"\x02\x00", b"\x02\x15\xb2"],
    }


def test_the_default_station_is_no_radio_of_the_first_instances_of_a_host(monkeypatch):
    # Cuttlefish's instances 1 to 63 have the radios 02:15:b2:00:0r:00 to 02:15:f0:00:0r:00; a bridge that sent
    # as one of them would be a second station with the address of a device's own radio.
    used = {bytes([0x02, 0x15, 0xB2 + n, 0x00, r, 0x00]) for n in range(63) for r in range(2)}
    made = {}

    class Ran:
        def __init__(self, api_socket, listen, station, ignore):
            made["station"] = station

        def run(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(wmediumd_agent, "Bridge", Ran)
    with pytest.raises(SystemExit):
        wmediumd_agent.main(["--api-socket", "/run/wmediumd"])
    assert made["station"] not in used


def test_a_glob_that_matches_the_media_of_two_devices_joins_neither(media, capsys):
    first, second = media(), media()
    pattern = first.path[:-1] + "*"  # (api0 and api1 of one directory)
    bridge = wmediumd_agent.Bridge(pattern, ("127.0.0.1", 0), mac("02:15:f1:00:01:00"), [])
    try:
        capsys.readouterr()
        bridge.find_medium()
        assert bridge.medium is None
        said = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert said["event"] == "ambiguous-medium" and said["paths"] == [first.path, second.path]
        assert not said["attached"]
    finally:
        bridge.listener.close()


def test_the_bridge_says_how_it_is_at_intervals(medium, monkeypatch, capsys):
    bridge = wmediumd_agent.Bridge(medium.path, ("127.0.0.1", 0), HERE, [])
    steps = []

    def step():
        steps.append(1)
        if len(steps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(bridge, "step", step)
    try:
        with pytest.raises(KeyboardInterrupt):
            bridge.run(report_every=0)
    finally:
        bridge.listener.close()
    said = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["event"] for line in said] == ["listening", "status"]
    assert said[1]["attached"] is False and said[1]["peer"] is False


def test_a_medium_that_is_not_there_yet_is_looked_for_again(monkeypatch, capsys, tmp_path):
    bridge = wmediumd_agent.Bridge(str(tmp_path / "wmediumd*"), ("127.0.0.1", 0), HERE, [])
    try:
        bridge.find_medium()
        assert bridge.medium is None
        (tmp_path / "wmediumd_stale").touch()  # (what a medium that is gone left behind)
        bridge.next_look = 0.0
        bridge.find_medium()
        assert bridge.medium is None
        looked = bridge.next_look
        bridge.find_medium()  # (not before a second has passed)
        assert bridge.next_look == looked
    finally:
        bridge.listener.close()


def test_without_a_path_the_medium_is_the_kernel(monkeypatch, capsys):
    bridge = wmediumd_agent.Bridge("", ("127.0.0.1", 0), HERE, [])
    kernel = hwsim()[0]
    try:

        def no_module():
            raise OSError("there is no mac80211_hwsim in this kernel (modprobe mac80211_hwsim)")

        monkeypatch.setattr(wmediumd_agent, "Hwsim", no_module)
        bridge.find_medium()
        assert bridge.medium is None

        monkeypatch.setattr(wmediumd_agent, "Hwsim", lambda: kernel)
        bridge.next_look = 0.0
        bridge.remote.add(THERE)
        bridge.find_medium()
        assert bridge.medium is kernel and not bridge.remote

        bridge.lose_medium("the module was removed")
        assert bridge.medium is None
    finally:
        bridge.listener.close()
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["listening", "no-medium", "medium", "medium-lost"]


def test_a_medium_that_goes_away_takes_the_far_side_with_it(medium, peer):
    # (shut down, not only closed: on Linux a socket that a thread is reading stays open until that read ends)
    assert medium.client is not None
    medium.client.shutdown(socket.SHUT_RDWR)
    assert peer.recv(1) == b""  # the far side starts again with a medium that knows nothing of it
