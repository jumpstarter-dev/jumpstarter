"""The client's own viewer of a WebRTC HMI: what does not need a WebRTC session to be tested."""

import json
from itertools import pairwise
from types import SimpleNamespace

import pytest

from . import restream
from .client import HmiClient
from .common import KIND_CONFIG, KIND_MEDIA, FrameParser
from .restream import (
    MAX_FPS,
    MIN_RECEIVE_BIT_RATE,
    RECEIVE_BIT_RATE,
    FramedStream,
    JpegEncoder,
    Pacer,
    PathEstimate,
    follow_the_path,
)


def test_the_pacer_passes_on_at_most_so_many_pictures_a_second():
    pacer = Pacer(fps=10)
    taken = [t for t in (i / 60 for i in range(120)) if pacer.take(t)]  # two seconds of a 60 fps picture
    assert 18 <= len(taken) <= 21
    # and a pause does not make the pictures after it come in a burst
    late = [t for t in (10.0, 10.01, 10.02, 10.2) if pacer.take(t)]
    assert late == [10.0, 10.2]


def test_a_webrtc_only_hmi_gains_the_framed_stream_this_client_makes(monkeypatch):
    webrtc_only = {"transports": ["webrtc"], "codecs": [], "webrtc": {"relay": True}}
    monkeypatch.setattr(restream, "available", lambda: True)
    info = HmiClient._with_restream(SimpleNamespace(_restream=None), webrtc_only)  # ty: ignore[invalid-argument-type]
    assert info["transports"] == ["webrtc", "framed"]
    assert info["codecs"] == ["mjpeg", "vp8"]
    assert info["restream"] is True
    assert webrtc_only["transports"] == ["webrtc"]  # what the exporter said is not changed in place


def test_an_hmi_is_as_the_exporter_declares_it_otherwise(monkeypatch):
    framed = {"transports": ["framed", "webrtc"], "codecs": ["h264"]}
    monkeypatch.setattr(restream, "available", lambda: True)
    assert HmiClient._with_restream(SimpleNamespace(_restream=None), framed) is framed  # ty: ignore[invalid-argument-type]
    # without a WebRTC stack on this machine there is nothing to make the stream with
    monkeypatch.setattr(restream, "available", lambda: False)
    webrtc_only = {"transports": ["webrtc"], "codecs": []}
    assert HmiClient._with_restream(SimpleNamespace(_restream=None), webrtc_only) is webrtc_only  # ty: ignore[invalid-argument-type]
    # a client told to keep to the exporter's own HMI (the conformance suite) makes nothing either
    monkeypatch.setattr(restream, "available", lambda: True)
    assert HmiClient._with_restream(SimpleNamespace(_restream=False), webrtc_only) is webrtc_only  # ty: ignore[invalid-argument-type]


def test_pictures_are_encoded_as_jpegs_one_after_the_other():
    av = pytest.importorskip("av")
    frame = av.VideoFrame(64, 48, "yuv420p")
    for plane in frame.planes:
        plane.update(bytes(plane.buffer_size))
    encoder = JpegEncoder()
    first, second = encoder.encode(frame), encoder.encode(frame)
    assert first[:2] == second[:2] == b"\xff\xd8"  # each a whole picture
    # a picture of another size is another encoder's
    other = av.VideoFrame(32, 32, "yuv420p")
    for plane in other.planes:
        plane.update(bytes(plane.buffer_size))
    assert encoder.encode(other)[:2] == b"\xff\xd8"


@pytest.mark.anyio
async def test_the_stream_is_read_as_a_drivers_byte_stream_and_ends_when_the_session_does():
    import anyio

    from .common import CodecLine, pack_media

    send, receive = anyio.create_memory_object_stream[bytes](4)
    closed = []

    async def close():
        closed.append(True)
        receive.close()

    stream = FramedStream(receive.receive, close)
    await send.send(CodecLine(codec="mjpeg", width=720, height=1348, fps=MAX_FPS).frame())
    await send.send(pack_media(1_000_000, b"\xff\xd8jpeg"))
    parser = FrameParser()
    frames = [*parser.feed(await stream.receive()), *parser.feed(await stream.receive())]
    assert [kind for kind, _ in frames] == [KIND_CONFIG, KIND_MEDIA]
    await stream.send(b'{"resync":true}\n')  # a viewer's line: taken, and nothing to do with it
    send.close()
    with pytest.raises(anyio.EndOfStream):
        await stream.receive()
    await stream.aclose()
    assert closed == [True]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _packets(estimate, start_ms, seconds, delay_ms, send_ms=None, per_second=100, size=1200):
    """Feed ``estimate`` packets sent evenly from ``start_ms`` that each took ``delay_ms(t)``; the rates it told."""
    told = []
    for i in range(int(seconds * per_second)):
        sent = start_ms + i * 1000 / per_second
        said = estimate.add(
            abs_send_time=int((sent % 64_000) * (1 << 18) / 1000),
            arrival_time_ms=int(sent + 5_000 + delay_ms(sent - start_ms)),
            payload_size=size,
            ssrc=7,
        )
        if said is not None:
            assert said[1] == [7]
            told.append(said[0])
    return told


def test_a_path_that_keeps_up_is_told_the_most_at_once_and_twice_a_second():
    estimate = PathEstimate()
    # bursts: packets wait up to 90 ms, and some none at all
    told = _packets(estimate, 0, 10, lambda t: (t * 7) % 90)
    assert told[0] == RECEIVE_BIT_RATE
    assert set(told) == {RECEIVE_BIT_RATE}
    assert 19 <= len(told) <= 21
    assert estimate.queue_ms < 20
    assert 900_000 < estimate.received_bit_rate < 1_000_000


def test_a_path_that_queues_is_told_less_down_to_the_least_and_more_again_when_it_clears():
    estimate = PathEstimate()
    _packets(estimate, 0, 5, lambda t: 0)
    # every packet 400 ms later than the second before it: the path carries less than it is sent
    queued = _packets(estimate, 5_000, 20, lambda t: t * 0.4)
    assert queued[-1] < queued[0]
    assert sorted(queued, reverse=True) == queued
    assert queued[-1] == MIN_RECEIVE_BIT_RATE
    assert estimate.queue_ms > 1_000
    cleared = _packets(estimate, 25_000, 60, lambda t: 0)
    assert sorted(cleared) == cleared
    # 960 kbit/s arrive: the rate is raised to one and a half times that, and no further until more arrives
    assert 1_300_000 < cleared[-1] <= 960_000 * 1.5 * 1.01
    more = _packets(estimate, 85_000, 120, lambda t: 0, size=12_000)
    assert more[-1] == RECEIVE_BIT_RATE


def test_a_lowered_rate_is_less_than_what_arrives_and_is_left_alone_while_the_streamer_follows():
    estimate = PathEstimate()
    _packets(estimate, 0, 3, lambda t: 0)
    # 960 kbit/s are sent, and every packet is a second later than the one sent a second before: 480 kbit/s arrive
    told = _packets(estimate, 3_000, 2, lambda t: t)
    lowered = [rate for rate in told if rate < RECEIVE_BIT_RATE]
    assert 300_000 < lowered[0] < 480_000 * 0.75
    assert lowered[:3] == [lowered[0]] * 3


def test_a_queue_that_is_emptying_does_not_lower_the_rate_again():
    estimate = PathEstimate()
    _packets(estimate, 0, 3, lambda t: 0)
    _packets(estimate, 3_000, 2, lambda t: t)
    lowered = estimate.bit_rate
    told = _packets(estimate, 5_000, 3, lambda t: max(300, 1_400 - t * 0.5))  # long, and shorter every second
    assert set(told) == {lowered}


def test_the_rate_is_raised_slowly_near_where_the_path_queued_and_quickly_before_and_after():
    estimate = PathEstimate()
    _packets(estimate, 0, 3, lambda t: 0)
    _packets(estimate, 3_000, 2, lambda t: t)
    told = _packets(estimate, 5_000, 60, lambda t: 0)  # the queue is gone
    steps = [b / a for a, b in pairwise(told) if b > a]
    slow = [i for i, step in enumerate(steps) if step < 1.02]
    assert 20 < len(slow) < 60
    assert any(step > 1.05 for step in steps[: slow[0]])
    assert any(step > 1.05 for step in steps[slow[-1] :])


def test_the_send_time_starting_again_is_not_a_queue():
    estimate = PathEstimate()
    told = _packets(estimate, 60_000, 10, lambda t: 0)  # the 24-bit send time wraps at 64 seconds
    assert set(told) == {RECEIVE_BIT_RATE}
    assert estimate.queue_ms < 5


@pytest.mark.anyio
async def test_a_video_receiver_of_aiortc_follows_the_path_and_a_sound_one_is_left_alone():
    pytest.importorskip("aiortc")
    from aiortc import RTCPeerConnection  # ty: ignore[import-not-found]

    peer = RTCPeerConnection()
    try:
        video = peer.addTransceiver("video", direction="recvonly").receiver
        sound = peer.addTransceiver("audio", direction="recvonly").receiver
        estimate = PathEstimate()
        assert follow_the_path(video, estimate)
        assert getattr(video, restream._ESTIMATOR) is estimate
        assert not follow_the_path(sound, estimate)
        assert not follow_the_path(object(), estimate)
    finally:
        await peer.close()


def test_the_displays_of_a_session_share_the_estimate_and_the_rate_is_for_all_of_them():
    estimate = PathEstimate()
    told = []
    for i in range(300):
        for ssrc in (7, 8):
            said = estimate.add(
                abs_send_time=int(i * 10 * (1 << 18) / 1000),
                arrival_time_ms=5_000 + i * 10,
                payload_size=600,
                ssrc=ssrc,
            )
            if said is not None:
                told.append(said)
    assert told[0] == (RECEIVE_BIT_RATE, [7])
    assert told[-1] == (RECEIVE_BIT_RATE, [7, 8])
    assert 900_000 < estimate.received_bit_rate < 1_000_000


# -- the streamer's own frames, passed on ------------------------------------------------------------------------------


def _vp8(key: bool, width: int = 1080, height: int = 600, size: int = 40) -> bytes:
    if not key:
        return bytes([0x01]) + bytes(size - 1)
    head = bytes([0x10, 0x02, 0x00, 0x9D, 0x01, 0x2A]) + width.to_bytes(2, "little") + height.to_bytes(2, "little")
    return head + bytes(size - len(head))


def test_a_vp8_key_frame_says_its_size_and_another_frame_none():
    assert restream.vp8_key_size(_vp8(True)) == (1080, 600)
    assert restream.vp8_key_size(_vp8(True, 400 | 0x4000, 600)) == (400, 600)  # the two high bits are a scale
    assert restream.vp8_key_size(_vp8(False)) is None
    assert restream.vp8_key_size(b"\x10\x02\x00") is None


class _Encoded:
    def __init__(self, data: bytes, timestamp: int = 0) -> None:
        self.data, self.timestamp = data, timestamp


class _Codec:
    name = "VP8"


def test_a_tap_sees_every_frame_and_the_decoder_only_the_ones_it_is_to_decode():
    seen = []
    frames = restream.FrameTap(lambda codec, frame, timestamp: seen.append((codec, frame, timestamp)), decoding=False)
    frames.put((_Codec(), _Encoded(b"abc", 90)))
    assert seen == [("vp8", b"abc", 90)]
    assert frames.empty()
    frames.decoding = True
    frames.put((_Codec(), _Encoded(b"def", 180)))
    assert frames.get_nowait()[1].data == b"def"
    frames.decoding = False
    frames.put(None)  # the receiver has stopped: the decoder's thread is told whatever else
    assert frames.get_nowait() is None


@pytest.mark.anyio
async def test_a_receiver_of_aiortc_takes_a_tap_once():
    pytest.importorskip("aiortc")
    from aiortc import RTCPeerConnection  # ty: ignore[import-not-found]

    peer = RTCPeerConnection()
    try:
        receiver = peer.addTransceiver("video", direction="recvonly").receiver
        made = restream.tap(receiver, None, decoding=False)
        assert isinstance(made, restream.FrameTap)
        assert getattr(receiver, restream._DECODER_QUEUE) is made
        assert restream.tap(receiver) is None
        assert restream.tap(object()) is None
    finally:
        await peer.close()


class _Receiver:
    def __init__(self) -> None:
        self._RTCRtpReceiver__active_ssrc = {7: None}
        self.asked: list[int] = []

    async def _send_rtcp_pli(self, source: int) -> None:
        self.asked.append(source)


def _frames_of(viewer) -> list[tuple[int, bytes]]:
    import anyio

    parser, got = FrameParser(), []
    while True:
        try:
            got += parser.feed(viewer.taken.receive_nowait())
        except anyio.WouldBlock:
            return got


@pytest.mark.anyio
async def test_a_reader_that_decodes_vp8_is_given_the_streamers_frames_from_a_key_picture_on():
    import anyio

    async with anyio.create_task_group() as tasks:
        viewer = restream._Viewer(None, None, tasks, None)
        viewer.receiver, viewer.frames = _Receiver(), restream.FrameTap()
        viewer.choose()
        assert (viewer.codec, viewer.frames.decoding) == ("mjpeg", True)  # a reader that has said nothing

        viewer.said({"decodes": ["h264", "VP8"]})
        assert (viewer.codec, viewer.frames.decoding) == ("vp8", False)
        await anyio.sleep(0.01)
        assert viewer.receiver.asked == [7]  # the streamer is asked for a key picture to start at

        viewer.encoded("vp8", _vp8(False), 0)
        assert _frames_of(viewer) == []
        viewer.encoded("vp8", _vp8(True), 3000)
        viewer.encoded("vp8", _vp8(False), 6000)
        viewer.encoded("opus", b"sound", 0)
        (kind, line), (_, key), (_, delta) = _frames_of(viewer)
        assert kind == KIND_CONFIG
        said = json.loads(line)
        assert (said["codec"], said["width"], said["height"], said["format"]) == ("vp8", 1080, 600, "frame")
        assert (key[8:], delta[8:]) == (_vp8(True), _vp8(False))

        viewer.said({"decodes": ["mjpeg"]})
        assert (viewer.codec, viewer.frames.decoding) == ("mjpeg", True)
        viewer.encoded("vp8", _vp8(True), 9000)
        assert _frames_of(viewer) == []
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_reader_that_falls_behind_starts_again_at_a_key_picture_that_the_streamer_is_asked_for(monkeypatch):
    import anyio

    monkeypatch.setattr(restream, "KEY_PICTURE_INTERVAL_S", 0.0)
    async with anyio.create_task_group() as tasks:
        viewer = restream._Viewer(None, None, tasks, None)
        viewer.receiver, viewer.frames = _Receiver(), restream.FrameTap()
        viewer.said({"decodes": ["vp8"]})
        viewer.encoded("vp8", _vp8(True), 0)
        for _ in range(restream.VP8_QUEUE_FRAMES + 5):
            viewer.encoded("vp8", _vp8(False), 0)
        assert viewer.dropped == 1  # and nothing after it: those could not be shown
        assert viewer.need_key
        waiting = _frames_of(viewer)
        assert len(waiting) == restream.VP8_QUEUE_FRAMES
        await anyio.sleep(0.01)
        asked = len(viewer.receiver.asked)
        assert asked >= 2

        viewer.encoded("vp8", _vp8(False), 0)
        assert _frames_of(viewer) == []
        viewer.encoded("vp8", _vp8(True), 0)
        assert [body[8:] for _, body in _frames_of(viewer)] == [_vp8(True)]  # the same picture: no new codec line

        viewer.said({"resync": True})
        viewer.encoded("vp8", _vp8(False), 0)
        assert _frames_of(viewer) == []
        await anyio.sleep(0.01)
        assert len(viewer.receiver.asked) > asked
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_what_the_reader_writes_is_read_a_line_at_a_time():
    said = []
    stream = FramedStream(None, None, said.append)
    await stream.send(b'{"decodes":["vp8"]}\n{"res')
    await stream.send(b'ync":true}\nnot json\n[1]\n')
    assert said == [{"decodes": ["vp8"]}, {"resync": True}]
    await FramedStream(None, None).send(b'{"resync":true}\n')  # a reader of the JPEG pictures alone


def _steady(estimate):
    """``feed(seconds)``: the packets of a path that keeps up (100 of 1200 bytes a second: 960 kbit/s)."""
    now = [0.0]

    def feed(seconds: float) -> None:
        _packets(estimate, now[0], seconds, lambda _: 20)
        now[0] += seconds * 1000

    return feed


def test_a_reader_that_is_behind_lowers_the_rate_to_what_it_took_and_one_that_keeps_up_raises_it_again():
    state = {"behind": 0.0, "took": 1.0}
    estimate = PathEstimate(reader=lambda: (state["behind"], state["took"]))
    feed = _steady(estimate)
    feed(2)
    assert estimate.bit_rate == RECEIVE_BIT_RATE
    state.update(behind=600.0, took=0.5)  # the path is as good as it was: the reader takes half of it
    feed(0.6)
    assert estimate.reader_ms == 600.0
    lowered = estimate.bit_rate
    assert 300_000 < lowered < 400_000  # seven tenths of the half it took
    feed(0.8)
    assert estimate.bit_rate == lowered  # left alone while the streamer follows
    state.update(behind=150.0)  # neither behind nor caught up: nothing changes
    feed(2)
    assert estimate.bit_rate == lowered
    state.update(behind=0.0, took=1.0)
    feed(3)
    assert lowered < estimate.bit_rate <= 960_000 * 1.5 + 1


def test_a_reader_whose_queue_is_emptying_does_not_lower_the_rate_again():
    state = {"behind": 600.0}
    estimate = PathEstimate(reader=lambda: (state["behind"], 0.5))
    feed = _steady(estimate)
    feed(1.1)
    lowered = estimate.bit_rate
    assert lowered < RECEIVE_BIT_RATE
    for _ in range(4):  # still long, and a quarter shorter every time
        state["behind"] *= 0.75
        feed(0.5)
    assert state["behind"] < 250
    assert estimate.bit_rate == lowered


@pytest.mark.anyio
async def test_the_viewer_says_how_far_behind_its_reader_is_from_its_queue_and_from_the_readers_own_word(monkeypatch):
    import anyio

    async with anyio.create_task_group() as tasks:
        viewer = restream._Viewer(None, None, tasks, None)
        viewer.receiver, viewer.frames = _Receiver(), restream.FrameTap()
        now = [100.0]
        monkeypatch.setattr(restream.time, "monotonic", lambda: now[0])
        viewer.encoded("vp8", _vp8(True), 0)
        assert viewer.behind() == (0.0, 1.0)  # a reader of JPEG pictures is never behind
        viewer.said({"decodes": ["vp8"]})
        key, other = _vp8(True, size=400), _vp8(False, size=100)
        viewer.encoded("vp8", key, 0)
        viewer.encoded("vp8", other, 3000)
        viewer.encoded("vp8", other, 6000)
        now[0] += 0.4
        behind, took = viewer.behind()
        assert round(behind) == 400 and took == 0.0  # the first frame has waited that long, and none was taken
        await viewer.receive()  # the codec line
        await viewer.receive()  # the key picture
        viewer.encoded("vp8", other, 9000)
        behind, took = viewer.behind()
        assert round(behind) == 400 and 0.5 < took <= 1.0  # more taken than offered since: it is catching up
        for _ in range(3):
            await viewer.receive()
        assert viewer.behind() == (0.0, 1.0)
        viewer.said({"lag": 1.25})  # what waits beyond this machine is known from the reader alone
        assert viewer.behind()[0] == 1250.0
        viewer.said({"lag": True})  # not a number of seconds
        assert viewer.behind()[0] == 1250.0
        now[0] += restream.LAG_LASTS_S + 0.1
        assert viewer.behind()[0] == 0.0  # a reader that says no more is not behind for ever
        tasks.cancel_scope.cancel()


class _Transceiver:
    def __init__(self, mid: str) -> None:
        self.mid, self.direction = mid, "recvonly"


class _Peer:
    def __init__(self) -> None:
        self.transceivers = [_Transceiver("0"), _Transceiver("1"), _Transceiver("2")]
        self.localDescription = type("D", (), {"sdp": "v=0"})()

    def getTransceivers(self):
        return self.transceivers

    async def setRemoteDescription(self, description) -> None: ...

    async def setLocalDescription(self, description) -> None: ...

    async def createAnswer(self):
        return None


class _Signal:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send(self, item: bytes) -> None:
        self.sent.append(item)


@pytest.mark.anyio
async def test_only_the_shown_display_is_asked_of_the_streamer():
    pytest.importorskip("aiortc")  # the answer is read back with aiortc's own SDP parser
    import anyio

    tracks = [{"kind": "video", "display": f"display_{mid}", "mid": mid} for mid in ("0", "1")]
    asked = {"display_1": ["inactive", "recvonly", "inactive"], None: ["recvonly", "inactive", "inactive"]}
    for display, directions in asked.items():
        async with anyio.create_task_group() as tasks:
            viewer = restream._Viewer(None, _Signal(), tasks, display)
        viewer.peer = _Peer()
        await viewer.answer({"sdp": "v=0\r\n", "tracks": tracks})
        assert [t.direction for t in viewer.peer.transceivers] == directions
    # an offer that does not say which section is which display: everything is taken, as it was
    viewer.peer = _Peer()
    await viewer.answer({"sdp": "v=0\r\n"})
    assert [t.direction for t in viewer.peer.transceivers] == ["recvonly"] * 3


def test_the_answer_asks_the_streamer_for_more_than_its_own_most_on_every_vp8_picture():
    answer = (
        "m=video 9 UDP/TLS/RTP/SAVPF 96 97\r\na=rtpmap:96 VP8/90000\r\na=rtcp-fb:96 nack\r\n"
        "a=rtpmap:97 rtx/90000\r\na=fmtp:97 apt=96\r\n"
        "m=video 9 UDP/TLS/RTP/SAVPF 98\r\na=rtpmap:98 VP8/90000\r\na=fmtp:98 some=1\r\n"
        "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=rtpmap:111 opus/48000/2\r\n"
    )
    asked = restream.most_bit_rate(answer, 8000)
    assert "a=rtpmap:96 VP8/90000\r\na=fmtp:96 x-google-max-bitrate=8000\r\na=rtcp-fb:96 nack\r\n" in asked
    assert "a=fmtp:98 some=1;x-google-max-bitrate=8000\r\n" in asked
    assert "a=fmtp:97 apt=96\r\n" in asked and "a=rtpmap:111 opus/48000/2\r\n" in asked  # the rest is as it was
    assert asked.count("x-google-max-bitrate") == 2
    assert restream.most_bit_rate(asked, 8000) == asked  # asked once
    assert restream.most_bit_rate("m=audio 9 X 111\r\n", 8000) == "m=audio 9 X 111\r\n"
