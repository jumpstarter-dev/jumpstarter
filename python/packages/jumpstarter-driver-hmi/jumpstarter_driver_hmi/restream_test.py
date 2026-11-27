"""The client's own viewer of a WebRTC HMI: what does not need a WebRTC session to be tested."""

from itertools import pairwise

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
    info = HmiClient._with_restream(None, webrtc_only)  # ty: ignore[invalid-argument-type]
    assert info["transports"] == ["webrtc", "framed"]
    assert info["codecs"] == ["mjpeg"]
    assert info["restream"] is True
    assert webrtc_only["transports"] == ["webrtc"]  # what the exporter said is not changed in place


def test_an_hmi_is_as_the_exporter_declares_it_otherwise(monkeypatch):
    framed = {"transports": ["framed", "webrtc"], "codecs": ["h264"]}
    monkeypatch.setattr(restream, "available", lambda: True)
    assert HmiClient._with_restream(None, framed) is framed  # ty: ignore[invalid-argument-type]
    # without a WebRTC stack on this machine there is nothing to make the stream with
    monkeypatch.setattr(restream, "available", lambda: False)
    webrtc_only = {"transports": ["webrtc"], "codecs": []}
    assert HmiClient._with_restream(None, webrtc_only) is webrtc_only  # ty: ignore[invalid-argument-type]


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

    stream = FramedStream(receive, close)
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
    from aiortc import RTCPeerConnection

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
