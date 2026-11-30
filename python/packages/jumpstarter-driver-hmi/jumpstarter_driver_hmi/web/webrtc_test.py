"""The local web view of an HMI's WebRTC transport: the ``/rtc`` relay (a session's signaling, the forward to its relay,
the input) against a mock HMI through a real session, and the page's own WebRTC code under node, with a peer connection
that records what it is asked. A real peer connection is not in it: nothing streams behind the mock.
"""

from __future__ import annotations

import json
import socket
import socketserver
import subprocess
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from aiohttp import ClientSession, WSMsgType, WSServerHandshakeError  # noqa: TID251 (a local test server: no proxy)
from anyio import to_thread

from ..client import HmiClient
from ..common import KeyboardCaps, PointerCaps
from ..driver import MockHmi
from ..source import HmiSource
from ..testing import FAKE_CANDIDATE, FakeSource, fake_answer
from ..webrtc import DisplayCaps, WebRtcCaps
from .server import CLOSE_REFUSED, MAX_SIGNAL_MESSAGE_BYTES, run_server, view_url
from .server_test import (  # noqa: F401 (module is a fixture)
    DEADLINE_S,
    NODE,
    PAGE_PRELUDE,
    Running,
    _info,
    a_hmi,
    fake_source,
    module,
    node,
    receive,
    wait_until,
)

pytestmark = pytest.mark.anyio

DISPLAYS = [{"id": "display_0", "width": 1080, "height": 600}, {"id": "display_1", "width": 400, "height": 600}]


@pytest.fixture
def hmi() -> Iterator[tuple[MockHmi, HmiClient]]:
    with a_hmi(with_webrtc=True, codecs=[], displays=DISPLAYS, idle_stop_s=0) as pair:
        yield pair


@pytest.fixture
async def running(hmi: tuple[MockHmi, HmiClient]) -> AsyncIterator[Running]:
    driver, client = hmi
    runner, port = await run_server(client, "127.0.0.1", 0)
    try:
        yield Running(runner, port, driver, client)
    finally:
        await runner.cleanup()


async def signal_of(ws: Any, kind: str) -> dict:
    """The next signaling message of ``kind`` the socket gives (others before it are skipped)."""
    while True:
        message = await receive(ws)
        assert message.type is WSMsgType.TEXT, message
        signal = json.loads(message.data).get("signal")
        if signal is not None and signal["type"] == kind:
            return signal


async def sessions(running: Running) -> int:
    return (await to_thread.run_sync(running.client.status))["webrtc"]["sessions"]


def peer_calls(running: Running) -> list[tuple]:
    return [call for peer in fake_source(running.driver).peers for call in peer.snapshot()]


# -- the relay of a session --------------------------------------------------------------------------------------------


async def test_the_socket_begins_with_the_session_and_carries_a_whole_negotiation(running: Running) -> None:
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        first = json.loads((await receive(ws)).data)["signal"]
        assert first["type"] == "session" and first["relay"] is None
        assert first["channels"] == ["input-channel"]
        assert [display["id"] for display in first["displays"]] == ["display_0", "display_1"]
        await ws.send_json({"signal": {"type": "ready"}})
        offer = await signal_of(ws, "offer")
        assert [track["display"] for track in offer["tracks"]] == ["display_0", "display_1", None]
        device = await signal_of(ws, "candidate")
        assert device["candidate"].startswith("candidate:") and device["sdpMid"] == "0"
        await ws.send_json({"signal": {"type": "answer", "sdp": fake_answer(offer["sdp"])}})
        await ws.send_json({"signal": {"type": "candidate", "candidate": FAKE_CANDIDATE, "sdpMid": "1"}})
        wanted = [("request_offer",), ("answer", fake_answer(offer["sdp"])), ("candidate", FAKE_CANDIDATE, "1", 1)]
        await wait_until(lambda: peer_calls(running) == wanted, "the negotiation to reach the device")
        assert await sessions(running) == 1
    await running.settled()
    await wait_until(lambda: fake_source(running.driver).peers[-1].closed, "the session to end with its socket")
    assert await sessions(running) == 0


async def test_what_the_exporter_refuses_comes_back_as_its_error_and_never_reaches_the_device(
    running: Running,
) -> None:
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        await signal_of(ws, "session")
        # the shape of a device's own protocol: the exporter does not pass it on
        await ws.send_json({"signal": {"type": "ice-candidate", "candidate": {"candidate": FAKE_CANDIDATE}}})
        assert "type" in (await signal_of(ws, "error"))["message"]
        await ws.send_json({"signal": {"type": "candidate", "candidate": FAKE_CANDIDATE, "mid": "0", "mLineIndex": 0}})
        assert "mid" in (await signal_of(ws, "error"))["message"]
        await ws.send_json({"signal": "ready"})  # not a message at all: ignored here
        await ws.send_json({"signal": {"type": "ready"}})
        await signal_of(ws, "offer")
        assert peer_calls(running) == [("request_offer",)]
    await running.settled()


async def test_input_goes_to_the_device_on_the_same_socket_and_names_its_display(running: Running) -> None:
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        await signal_of(ws, "session")
        touch = {"type": "down", "x": 10, "y": 20, "id": 0, "w": 400, "h": 600, "display": "display_1"}
        await ws.send_json({"pointer": {**touch, "kind": "touch", "buttons": 1}})
        await ws.send_json({"pointer": {**touch, "kind": "touch", "type": "up", "buttons": 0}})
        await ws.send_json({"key": {"key": "HOME", "press": "short"}})
        await ws.send_json({"touch": {**touch, "display": "display_9"}})
        message = await receive(ws)
        assert "no display display_9" in json.loads(message.data)["error"]
        events = fake_source(running.driver).sink_input
        await wait_until(lambda: len(events.of("pointer", "key")) == 3, "the device to be given the events")
        got = [(event[0], event[1], event[-1]) for event in events.of("pointer", "key")]
        assert got == [("pointer", "down", "display_1"), ("pointer", "up", "display_1"), ("key", "HOME", "short")]
    await running.settled()


async def test_the_device_ending_the_session_closes_the_socket_with_its_reason(running: Running) -> None:
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        await signal_of(ws, "session")
        fake_source(running.driver).peers[-1].end("the streamer restarted")
        assert (await signal_of(ws, "closed"))["reason"] == "the streamer restarted"
        closing = await receive(ws)
        assert closing.type is WSMsgType.CLOSE and closing.data == 1000 and closing.extra == "the streamer restarted"
    await running.settled()


async def test_an_hmi_without_the_transport_closes_the_socket_with_1011() -> None:
    with a_hmi() as (driver, client):
        runner, port = await run_server(client, "127.0.0.1", 0)
        try:
            running = Running(runner, port, driver, client)
            async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
                closing = await receive(ws)
                assert closing.type is WSMsgType.CLOSE and closing.data == 1011
            await running.settled()
        finally:
            await runner.cleanup()


async def test_a_session_the_device_refuses_closes_the_socket_with_1011(running: Running) -> None:
    fake_source(running.driver).fail_webrtc = "the virtual device is not running"
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        closing = await receive(ws)
        assert closing.type is WSMsgType.CLOSE and closing.data == 1011 and closing.data != CLOSE_REFUSED
    await running.settled()


async def test_the_webrtc_relay_needs_the_token_and_the_pages_own_origin(running: Running) -> None:
    base = f"http://127.0.0.1:{running.port}/rtc"
    async with ClientSession() as session:
        for url, headers in (
            (base, {}),
            (f"{base}?token=wrong", {}),
            (running.url("/rtc"), {"Origin": "http://evil.example"}),
        ):
            with pytest.raises(WSServerHandshakeError) as refused:
                await session.ws_connect(url, headers=headers)
            assert refused.value.status == 403
    assert fake_source(running.driver).peers == []
    await running.settled()


async def test_a_signaling_message_may_be_as_long_as_an_sdp_and_no_longer(running: Running) -> None:
    async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
        await signal_of(ws, "session")
        await ws.send_json({"signal": {"type": "ready"}})
        offer = await signal_of(ws, "offer")
        long = fake_answer(offer["sdp"]) + "a=x:" + "y" * 40_000 + "\r\n"  # longer than an input line may be
        await ws.send_json({"signal": {"type": "answer", "sdp": long}})
        await wait_until(lambda: ("answer", long) in peer_calls(running), "the long answer to reach the device")
        await ws.send_str("x" * (MAX_SIGNAL_MESSAGE_BYTES + 1))
        closing = await receive(ws)
        while closing.type is WSMsgType.TEXT:  # the device's candidate, on its way
            closing = await receive(ws)
        assert closing.type is WSMsgType.CLOSE and closing.data == 1009
    await running.settled()


async def test_many_sessions_leave_nothing_behind(running: Running) -> None:
    async with ClientSession() as session:
        for _ in range(6):  # more than the HMI serves at once: each has ended before the next begins
            async with session.ws_connect(running.url("/rtc")) as ws:
                await signal_of(ws, "session")
            await wait_until(lambda: not running.sockets, "the connection to be over")
            while await sessions(running):
                await anyio.sleep(0.01)
    await running.settled()
    peers = fake_source(running.driver).peers
    await wait_until(lambda: all(peer.closed for peer in peers), "every peer to be closed")
    assert await sessions(running) == 0


# -- the relay's forward ----------------------------------------------------------------------------------------------


class RelayedHmi(MockHmi):
    """A mock whose WebRTC transport has a relay, at an address the test gives its source."""

    def make_source(self) -> HmiSource:
        return FakeSource(codecs=(), webrtc=WebRtcCaps(relay=True), displays=(DisplayCaps("display_0", "", 320, 240),))


@pytest.fixture
def echo() -> Iterator[tuple[str, int]]:
    """A TCP server on loopback that answers every chunk with the same bytes, as a relay would its client."""

    class Echo(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            while data := self.request.recv(4096):
                self.request.sendall(data)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield cast("tuple[str, int]", server.server_address)
        finally:
            server.shutdown()


def exchange(address: tuple[str, int], data: bytes) -> bytes:
    with socket.create_connection(address, timeout=DEADLINE_S) as connection:
        connection.sendall(data)
        return connection.recv(64)


async def test_a_session_with_a_relay_is_given_a_port_of_this_machine_that_leads_to_it(echo: tuple[str, int]) -> None:
    from jumpstarter.common.utils import serve

    driver = RelayedHmi(idle_stop_s=0)
    try:
        cast("FakeSource", driver._the_source()).relay_address = echo
        with serve(driver) as client:
            runner, port = await run_server(cast("HmiClient", client), "127.0.0.1", 0)
            try:
                running = Running(runner, port, driver, cast("HmiClient", client))
                async with ClientSession() as session, session.ws_connect(running.url("/rtc")) as ws:
                    relay = (await signal_of(ws, "session"))["relay"]
                    assert relay["host"] == "127.0.0.1" and relay["port"] != echo[1]  # the echo server has that one
                    assert (relay["username"], relay["credential"], relay["transport"]) == ("fake", "fake", "tcp")
                    forward = (relay["host"], relay["port"])
                    assert await to_thread.run_sync(exchange, forward, b"allocate") == b"allocate"
                await running.settled()
                with pytest.raises(OSError):  # the forward lasted as long as the session
                    await to_thread.run_sync(exchange, forward, b"again")
            finally:
                await runner.cleanup()
    finally:
        driver.close()


def test_the_address_can_ask_for_a_transport() -> None:
    assert view_url("127.0.0.1", 8080, "t0k", "webrtc") == "http://127.0.0.1:8080/?token=t0k&transport=webrtc"
    assert view_url("127.0.0.1", 8080, "t0k") == "http://127.0.0.1:8080/?token=t0k"


def test_a_transport_that_is_not_one_is_refused() -> None:
    from . import serve_view

    with pytest.raises(ValueError, match="transport"):
        serve_view(cast("HmiClient", object()), transport="rtsp")


# -- the page's own code -----------------------------------------------------------------------------------------------

PURE_WEBRTC = r"""
import assert from "node:assert/strict";
import {
  candidateSignal, displayPlan, parseServerText, pointerMessage, requestedTransport, rtcConfiguration, sessionChannels,
  trackOf, transportOf, wheelMessage,
} from "__MODULE__";

// which transport
assert.equal(requestedTransport("?token=a&transport=webrtc"), "webrtc");
assert.equal(requestedTransport("?token=a&transport=framed"), "framed");
assert.equal(requestedTransport("?token=a&transport=rtsp"), null);
assert.equal(requestedTransport("?token=a"), null);
assert.equal(transportOf({ transports: ["framed", "webrtc"] }, null), "framed");
assert.equal(transportOf({ transports: ["framed", "webrtc"] }, "webrtc"), "webrtc");
assert.equal(transportOf({ transports: ["webrtc"] }, null), "webrtc");
assert.equal(transportOf({ transports: ["webrtc"] }, "framed"), "webrtc"); // it has no framed stream to play
assert.equal(transportOf({ transports: ["framed"] }, "webrtc"), "framed");
assert.equal(transportOf({}, "webrtc"), "framed"); // an HMI that says nothing has the framed stream
assert.equal(transportOf(null, null), "framed");
assert.equal(transportOf({ transports: ["carrier pigeon"] }, null), "framed");

// the signaling in a TEXT frame
assert.deepEqual(parseServerText('{"signal":{"type":"offer","sdp":"v=0"}}'), {
  kind: "signal", signal: { type: "offer", sdp: "v=0" },
});
assert.equal(parseServerText('{"signal":{"sdp":"v=0"}}'), null);
assert.equal(parseServerText('{"signal":["ready"]}'), null);
assert.equal(parseServerText('{"signal":null}'), null);
assert.deepEqual(parseServerText('{"error":"no"}'), { kind: "error", message: "no" });

// displays
assert.deepEqual(
  displayPlan([{ id: "display_0", label: "Main" }, { id: "display_1", label: " " }, { id: "display_0" },
    { id: "a b" }, 7, null]),
  [{ id: "display_0", label: "Main" }, { id: "display_1", label: "display_1" }],
);
assert.deepEqual(displayPlan(undefined), []);

// the peer connection's configuration
const servers = [{ urls: ["stun:stun.example.org:3478"] }, { urls: "turn:t.example.org", username: "u",
  credential: "c" }, null, {}];
assert.deepEqual(rtcConfiguration({ ice_servers: servers, relay: null }), {
  iceServers: [{ urls: ["stun:stun.example.org:3478"] }, { urls: ["turn:t.example.org"], username: "u",
    credential: "c" }],
});
assert.deepEqual(
  rtcConfiguration({ ice_servers: [], relay: { host: "127.0.0.1", port: 45000, username: "cvd",
    credential: "cuttlefish" } }),
  {
    iceServers: [{ urls: ["turn:127.0.0.1:45000?transport=tcp"], username: "cvd", credential: "cuttlefish" }],
    iceTransportPolicy: "relay",
  },
);
assert.equal(rtcConfiguration({ relay: { host: "::1", port: 3478 } }).iceServers[0].urls[0],
  "turn:[::1]:3478?transport=tcp");
assert.equal(rtcConfiguration({ relay: { port: 3478 } }).iceServers[0].urls[0], "turn:127.0.0.1:3478?transport=tcp");
for (const port of [0, 70000, "3478", 1.5, undefined]) {
  assert.deepEqual(rtcConfiguration({ relay: { port } }), { iceServers: [] }); // not a relay: no policy either
}
assert.deepEqual(sessionChannels({ channels: ["input-channel", "", 7, "adb-channel"] }), ["input-channel",
  "adb-channel"]);
assert.deepEqual(sessionChannels({}), []);

// what a track is
const tracks = [
  { mid: "0", kind: "video", display: "display_0" }, { mid: "1", kind: "video", display: null },
  { mid: "2", kind: "audio", display: null }, { mid: "3", kind: "video", display: "not a display" },
];
assert.deepEqual(trackOf(tracks, "0"), { kind: "video", display: "display_0" });
assert.deepEqual(trackOf(tracks, "1"), { kind: "video", display: null });
assert.deepEqual(trackOf(tracks, "2"), { kind: "audio", display: null });
assert.deepEqual(trackOf(tracks, "3"), { kind: "video", display: null });
assert.equal(trackOf(tracks, "9"), null);
assert.equal(trackOf(tracks, null), null);
assert.equal(trackOf(undefined, "0"), null);

// this page's candidates
assert.deepEqual(
  candidateSignal({ candidate: "candidate:1 1 udp 1 192.0.2.7 9 typ host", sdpMid: "0", sdpMLineIndex: 0,
    usernameFragment: "ab" }),
  { type: "candidate", candidate: "candidate:1 1 udp 1 192.0.2.7 9 typ host", sdpMid: "0", sdpMLineIndex: 0,
    usernameFragment: "ab" },
);
assert.deepEqual(candidateSignal({ candidate: "", sdpMid: null, sdpMLineIndex: 1, usernameFragment: null }), {
  type: "candidate", candidate: "", sdpMLineIndex: 1,
});
assert.equal(candidateSignal(null), null); // the end of the gathering is not a message
assert.equal(candidateSignal({}), null);

// a pointer on a display
assert.deepEqual(pointerMessage("down", "touch", { x: 1, y: 2 }, [400, 600], 0, 1, "display_1"), {
  pointer: { type: "down", kind: "touch", x: 1, y: 2, id: 0, buttons: 1, w: 400, h: 600, display: "display_1" },
});
assert.equal("display" in pointerMessage("down", "touch", { x: 1, y: 2 }, [400, 600], 0, 1).pointer, false);
assert.equal(wheelMessage("mouse", { x: 1, y: 2 }, [4, 6], { dx: 0, dy: 9 }, "main").pointer.display, "main");
assert.equal("display" in wheelMessage("mouse", { x: 1, y: 2 }, [4, 6], { dx: 0, dy: 9 }).pointer, false);

console.log(JSON.stringify({ ok: true }));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_pages_pure_webrtc_functions(module: Path) -> None:  # noqa: F811 (the fixture)
    script = PURE_WEBRTC.replace("__MODULE__", module.as_uri())
    result = subprocess.run(
        [node(), "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"ok": True}


#: A peer connection that records what the page asks of it, and the media stream a track is put in.
RTC_PRELUDE = r"""
const pcs = [];
globalThis.RTCPeerConnection = class {
  constructor(config) {
    this.config = config; this.channels = []; this.calls = []; this.added = []; this.connectionState = "new";
    this.localDescription = null; this.closed = false;
    pcs.push(this);
  }
  createDataChannel(label) { this.channels.push(label); return {}; }
  async setRemoteDescription(description) { this.calls.push(["remote", description]); }
  async createAnswer() { this.calls.push(["answer"]); return { type: "answer", sdp: "v=0 the answer" }; }
  async setLocalDescription(description) { this.calls.push(["local",
    description]); this.localDescription = description; }
  async addIceCandidate(candidate) { this.added.push(candidate); }
  close() { this.closed = true; }
  state(state) { this.connectionState = state; this.onconnectionstatechange(); }
};
globalThis.MediaStream = class { constructor(tracks) { this.tracks = tracks; } };
const displays = elements.displays;
const signal = (ws, message) => ws.receive(JSON.stringify({ signal: message }));
const signals = (ws) => ws.sent.filter((m) => "signal" in m).map((m) => m.signal);
const inputs = (ws) => ws.sent.filter((m) => !("signal" in m));
const SESSION = {
  type: "session", v: 1, ice_servers: [],
  relay: { host: "127.0.0.1", port: 45000, transport: "tcp", username: "cvd", credential: "cuttlefish" },
  channels: ["input-channel", "adb-channel"],
  displays: [{ id: "display_0", label: "Main", width: 1080, height: 600 }, { id: "display_1", label: "Cluster",
    width: 400, height: 600 }],
};
const OFFER = {
  type: "offer", sdp: "v=0 the offer",
  tracks: [
    { mid: "0", kind: "video", display: "display_0" }, { mid: "1", kind: "video", display: "display_1" },
    { mid: "2", kind: "audio", display: null },
  ],
};
const CANDIDATE = { candidate: "candidate:1 1 udp 1 192.0.2.7 9 typ relay", sdpMid: "0", sdpMLineIndex: 0,
  usernameFragment: "ab" };
"""

PAGE_WEBRTC = r"""
await import("__MODULE__");
// the page begins with the framed stream, and /info says the HMI has none: it leaves that socket and opens the other
assert.match(sockets[0].url, /\/ws\?token=/);
await sleep(20);
assert.equal(sockets[0].readyState, 3);
assert.equal(sockets.length, 2);
const ws = sockets[1];
assert.match(ws.url, /^ws:\/\/127\.0\.0\.1:4321\/rtc\?token=abc-DEF_12$/);
assert.equal(canvas.hidden, true);
assert.equal(displays.hidden, false);
ws.open();
assert.match(elements.status.textContent, /Waiting for the device's streamer/);

// the session: a peer connection through the relay on this machine, the channels the streamer expects, then ready
signal(ws, SESSION);
assert.equal(pcs.length, 1);
const pc = pcs[0];
assert.deepEqual(pc.config, {
  iceServers: [{ urls: ["turn:127.0.0.1:45000?transport=tcp"], username: "cvd", credential: "cuttlefish" }],
  iceTransportPolicy: "relay",
});
assert.deepEqual(pc.channels, ["input-channel", "adb-channel"]);
assert.deepEqual(signals(ws), [{ type: "ready" }]);

// a candidate of this page before its answer waits for it; the null one that ends the gathering is never sent
pc.onicecandidate({ candidate: CANDIDATE });
pc.onicecandidate({ candidate: null });
assert.deepEqual(signals(ws), [{ type: "ready" }]);
signal(ws, OFFER);
await sleep(5);
assert.deepEqual(pc.calls, [
  ["remote", { type: "offer", sdp: "v=0 the offer" }], ["answer"], ["local", { type: "answer", sdp: "v=0 the answer" }],
]);
assert.deepEqual(signals(ws), [
  { type: "ready" }, { type: "answer", sdp: "v=0 the answer" }, { type: "candidate", ...CANDIDATE },
]);
pc.onicecandidate({ candidate: { ...CANDIDATE, sdpMid: "1", sdpMLineIndex: 1 } }); // after the answer: at once
assert.equal(signals(ws).length, 4);
assert.deepEqual(signals(ws)[3], { type: "candidate", ...CANDIDATE, sdpMid: "1", sdpMLineIndex: 1 });

// the device's candidates go to the peer connection; the end of them does not
signal(ws, { type: "candidate", candidate: "candidate:9 1 udp 1 10.0.0.2 9 typ host", sdpMid: "0", sdpMLineIndex: 0 });
signal(ws, { type: "candidate", candidate: "", sdpMid: "0", sdpMLineIndex: 0 });
assert.deepEqual(pc.added, [{ candidate: "candidate:9 1 udp 1 10.0.0.2 9 typ host", sdpMid: "0", sdpMLineIndex: 0 }]);
// a message the exporter refused is shown
signal(ws, { type: "error", message: "a candidate comes after the answer" });
assert.match(elements.errors.children[0].textContent,
  /refused a signaling message: a candidate comes after the answer/);

// each video track is the display the offer says, in an element of its own; the audio track is none
pc.ontrack({ track: { kind: "video", id: "v0" }, transceiver: { mid: "0" } });
pc.ontrack({ track: { kind: "audio", id: "a" }, transceiver: { mid: "2" } });
pc.ontrack({ track: { kind: "video", id: "v1" }, transceiver: { mid: "1" } });
assert.equal(displays.children.length, 2);
const [main, cluster] = displays.children;
assert.deepEqual(main.srcObject.tracks, [{ kind: "video", id: "v0" }]);
assert.equal(main.muted, true);
assert.equal(main.attributes["aria-label"], "The device's display Main");
assert.equal(cluster.attributes["aria-label"], "The device's display Cluster");
pc.state("connected");
assert.equal(elements.status.textContent, "Connected. Waiting for the device's streamer…"); // no picture has a size yet

// a press on a display before its picture has a size is nothing
cluster.fire("pointerdown", pointer({ pointerType: "touch", pointerId: 5, clientX: 100, clientY: 120 }));
assert.deepEqual(inputs(ws), []);
cluster.fire("pointerup", pointer({ pointerType: "touch", pointerId: 5, buttons: 0 }));
main.videoWidth = 1080; main.videoHeight = 600;
cluster.videoWidth = 400; cluster.videoHeight = 600;
main.fire("resize");
assert.equal(elements.status.textContent, "Live over WebRTC: Main 1080×600, Cluster 400×600");

// a pointer names the display it is on, in that display's own pixels (the elements are drawn 400x240)
cluster.fire("pointerdown", pointer({ pointerType: "touch", pointerId: 6, clientX: 100, clientY: 120 }));
main.fire("pointerdown", pointer({ pointerType: "touch", pointerId: 7, clientX: 200, clientY: 60 }));
cluster.fire("pointerup", pointer({ pointerType: "touch", pointerId: 6, buttons: 0, clientX: 100, clientY: 120 }));
main.fire("pointercancel", pointer({ pointerType: "touch", pointerId: 7 }));
assert.deepEqual(inputs(ws), [
  { pointer: { type: "down", kind: "touch", x: 100, y: 300, id: 0, buttons: 1, w: 400, h: 600, display: "display_1" } },
  { pointer: { type: "down", kind: "touch", x: 540, y: 150, id: 1, buttons: 1, w: 1080, h: 600,
    display: "display_0" } },
  { pointer: { type: "up", kind: "touch", x: 100, y: 300, id: 0, buttons: 0, w: 400, h: 600, display: "display_1" } },
  { pointer: { type: "cancel", kind: "touch", x: 540, y: 150, id: 1, buttons: 0, w: 1080, h: 600,
    display: "display_0" } },
]);
assert.equal(cluster.captured, 6);
assert.equal(displays.focused, true); // the keyboard is the device's while the displays have the focus

// the keyboard and the hard keys go on the same socket
displays.fire("keydown", { key: "a", code: "KeyA", repeat: false, ctrlKey: false, metaKey: false, altKey: false,
  shiftKey: false });
displays.fire("keyup", { code: "KeyA" });
elements.keys.children[0].fire("click", { detail: 0 });
assert.deepEqual(inputs(ws).slice(4), [
  { keyboard: { code: "KeyA", type: "down" } }, { keyboard: { code: "KeyA", type: "up" } }, { key: { key: "HOME",
    press: "short" } },
]);
// no lag report and no resync: those are the framed stream's
assert.equal(ws.sent.some((m) => "lag" in m || "resync" in m), false);

// the session ends: the peer connection is closed, the displays are gone, and the page connects again
signal(ws, { type: "closed", reason: "the streamer restarted" });
ws.hangUp(1000, "the streamer restarted");
assert.equal(pc.closed, true);
assert.equal(displays.children.length, 0);
assert.match(elements.status.textContent, /The WebRTC session ended: the streamer restarted\. Reconnecting in 1 s…/);
assert.equal(elements.reconnect.hidden, false);
elements.reconnect.fire("click");
assert.equal(sockets.length, 3);
assert.match(sockets[2].url, /\/rtc\?token=/);

// a connection that fails is given up and started again
sockets[2].open();
signal(sockets[2], SESSION);
pcs[1].state("failed");
assert.equal(sockets[2].readyState, 3);
sockets[2].hangUp(1006);
assert.equal(pcs[1].closed, true);
assert.match(elements.status.textContent, /The connection to the device's streamer failed\. Reconnecting/);

// the exporter's refusal is final
elements.reconnect.fire("click");
sockets[3].open();
sockets[3].hangUp(4403, "refused");
assert.match(elements.status.textContent, /The exporter refused the stream/);
await sleep(20);
assert.equal(sockets.length, 4);
console.log(JSON.stringify({ ok: true }));
process.exit(0);
"""

PAGE_WEBRTC_ASKED = r"""
await import("__MODULE__");
// the address asks for WebRTC: the page never opens the framed stream's socket
assert.equal(sockets.length, 1);
assert.match(sockets[0].url, /\/rtc\?token=abc/);
await sleep(20);
assert.equal(sockets.length, 1); // and /info agrees: the HMI has both
const ws = sockets[0];
ws.open();
signal(ws, { ...SESSION, relay: null, channels: [], displays: [] });
assert.deepEqual(pcs[0].config, { iceServers: [] }); // no relay: any path will do
signal(ws, { type: "offer", sdp: "v=0", tracks: [{ mid: "0", kind: "video", display: null }] });
await sleep(5);
// an HMI that lists no displays has one picture: its pointer events name none
pcs[0].ontrack({ track: { kind: "video", id: "v" }, transceiver: { mid: "0" } });
const only = displays.children[0];
assert.equal(only.attributes["aria-label"], "The device's display");
only.videoWidth = 240; only.videoHeight = 400;
only.fire("pointerdown", pointer({ pointerType: "touch", pointerId: 1, clientX: 200, clientY: 120 }));
assert.deepEqual(inputs(ws), [
  { pointer: { type: "down", kind: "touch", x: 120, y: 200, id: 0, buttons: 1, w: 240, h: 400 } },
]);
console.log(JSON.stringify({ ok: true }));
process.exit(0);
"""

PAGE_NO_WEBRTC = r"""
delete globalThis.RTCPeerConnection;
await import("__MODULE__");
const ws = sockets[0];
ws.open();
signal(ws, SESSION);
assert.equal(ws.readyState, 3); // a browser without WebRTC cannot play it: the page says so
ws.hangUp(1005);
assert.match(elements.status.textContent, /This browser has no WebRTC/);
console.log(JSON.stringify({ ok: true }));
process.exit(0);
"""

TOUCH_AND_KEYS = {
    "pointer": PointerCaps.touch(max_contacts=2),
    "keyboard": KeyboardCaps(codes=("KeyA",)),
    "keys": ("HOME",),
}


def webrtc_info(transports: list[str]) -> dict:
    from ..common import HardKey

    info = _info(**TOUCH_AND_KEYS, hard_keys=(HardKey("HOME", "Home"),))
    info["transports"] = transports
    info["displays"] = [
        {"id": "display_0", "label": "Main", "width": 1080, "height": 600},
        {"id": "display_1", "label": "Cluster", "width": 400, "height": 600},
    ]
    return info


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("body", "transports", "search"),
    [
        pytest.param(PAGE_WEBRTC, ["webrtc"], "?token=abc-DEF_12", id="an HMI with no framed stream"),
        pytest.param(PAGE_WEBRTC_ASKED, ["framed", "webrtc"], "?token=abc&transport=webrtc", id="asked for"),
        pytest.param(PAGE_NO_WEBRTC, ["webrtc"], "?token=abc&transport=webrtc", id="a browser without WebRTC"),
    ],
)
def test_the_page_plays_the_webrtc_transport(
    module: Path,  # noqa: F811 (the fixture)
    body: str,
    transports: list[str],
    search: str,
) -> None:
    script = PAGE_PRELUDE.replace("__INFO__", json.dumps(webrtc_info(transports))) + RTC_PRELUDE + body
    script = script.replace("__MODULE__", module.as_uri()).replace("__SEARCH__", search)
    result = subprocess.run(
        [node(), "--input-type=module", "-e", script], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"ok": True}
