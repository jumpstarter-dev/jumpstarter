"""The client's own viewer of a WebRTC HMI: what does not need a WebRTC session to be tested."""

import pytest

from . import restream
from .client import HmiClient
from .common import KIND_CONFIG, KIND_MEDIA, FrameParser
from .restream import MAX_FPS, FramedStream, JpegEncoder, Pacer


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
