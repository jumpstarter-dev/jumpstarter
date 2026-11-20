"""The signaling vocabulary on its own: what a viewer may send, the order of a session, and the exporter's lines."""

import json

import pytest

from .testing import FAKE_CANDIDATE, fake_answer, fake_offer
from .webrtc import (
    MAX_CANDIDATE_CHARS,
    MAX_CANDIDATES,
    MAX_MEDIA_SECTIONS,
    MAX_SDP_BYTES,
    Answer,
    DisplayCaps,
    IceCandidate,
    IceServer,
    Negotiation,
    Ready,
    Relay,
    SessionInfo,
    SignalError,
    Track,
    WebRtcCaps,
    candidate_line,
    check_sdp,
    closed_line,
    offer_line,
    offer_tracks,
    parse_signal,
    session_line,
    signal_error_line,
)

DISPLAYS = (DisplayCaps("display_0", "", 1080, 600), DisplayCaps("display_1", "Cluster", 400, 600))
OFFER = fake_offer(DISPLAYS, audio=True)


def candidate(**fields) -> str:
    return json.dumps({"type": "candidate", "candidate": FAKE_CANDIDATE, **fields})


def answered() -> Negotiation:
    negotiation = Negotiation()
    negotiation.ready()
    negotiation.offered(OFFER)
    answer = parse_signal(json.dumps({"type": "answer", "sdp": fake_answer(OFFER)}))
    assert isinstance(answer, Answer)
    negotiation.answer(answer)
    return negotiation


# -- what an HMI declares ----------------------------------------------------------------------------------------------


def test_a_display_has_an_id_a_label_and_perhaps_a_size():
    assert DisplayCaps("display_0", "", 1080, 600).info() == {
        "id": "display_0",
        "label": "Display 0",
        "width": 1080,
        "height": 600,
    }
    assert DisplayCaps("cluster").info() == {"id": "cluster", "label": "Cluster", "width": None, "height": None}
    assert DisplayCaps("a", "", 2, 3).size == (2, 3)
    assert DisplayCaps("a").size is None


@pytest.mark.parametrize(
    "arguments",
    [("",), ("0display",), ("a b",), ("a" * 33,), (7,), ("a", 3), ("a", "", 10), ("a", "", 0, 10), ("a", "", True, 10)],
)
def test_a_display_that_cannot_be_one_is_refused(arguments):
    with pytest.raises(ValueError):
        DisplayCaps(*arguments)


def test_a_display_is_parsed_from_an_id_or_a_mapping():
    assert DisplayCaps.parse("main") == DisplayCaps("main")
    assert DisplayCaps.parse({"id": "main", "label": "Main", "width": 8, "height": 6}) == DisplayCaps(
        "main", "Main", 8, 6
    )
    for wrong in (None, 3, {}, {"label": "x"}, {"id": "a", "size": 3}):
        with pytest.raises(ValueError):
            DisplayCaps.parse(wrong)


def test_the_webrtc_transport_says_its_codecs_audio_and_relay():
    assert WebRtcCaps().info() == {"v": 1, "video": ["vp8"], "audio": False, "relay": False}
    assert WebRtcCaps(("h264", "vp9"), audio=True, relay=True).info()["relay"] is True
    for video in ((), ("mjpeg",), ("vp8", "theora")):
        with pytest.raises(ValueError):
            WebRtcCaps(video)


def test_an_ice_server_is_a_stun_or_turn_address():
    server = IceServer(("turn:127.0.0.1:3478?transport=tcp",), "cvd", "cuttlefish")
    assert server.info() == {
        "urls": ["turn:127.0.0.1:3478?transport=tcp"],
        "username": "cvd",
        "credential": "cuttlefish",
    }
    assert IceServer(("stun:stun.example.org:3478",)).info() == {"urls": ["stun:stun.example.org:3478"]}
    for urls in ((), ("http://example.org",), ("turn:host?transport=sctp",), ("turn:a b",), (3,)):
        with pytest.raises(ValueError):
            IceServer(urls)  # ty: ignore[invalid-argument-type]


def test_a_relay_is_turn_over_tcp_on_a_port():
    assert Relay(3478, "u", "c").info() == {"port": 3478, "transport": "tcp", "username": "u", "credential": "c"}
    for arguments in ((0, "u", "c"), (70000, "u", "c"), (True, "u", "c"), (3478, "u", "c", "udp")):
        with pytest.raises(ValueError):
            Relay(*arguments)


def test_a_session_s_channels_are_short_labels():
    assert SessionInfo(channels=("input-channel", "adb-channel")).channels == ("input-channel", "adb-channel")
    for channels in (("",), ("a b",), ("x" * 65,), tuple(f"c{i}" for i in range(33)), (3,)):
        with pytest.raises(ValueError):
            SessionInfo(channels=channels)  # ty: ignore[invalid-argument-type]


# -- SDP ---------------------------------------------------------------------------------------------------------------


def test_the_media_sections_of_an_sdp_have_their_kind_mid_and_stream():
    sections = check_sdp(OFFER)
    assert [(s.index, s.kind, s.mid, s.stream) for s in sections] == [
        (0, "video", "0", "display_0"),
        (1, "video", "1", "display_1"),
        (2, "audio", "2", "audio"),
        (3, "application", "3", None),
    ]
    assert [s.mid for s in check_sdp(OFFER.replace("\r\n", "\n"))] == ["0", "1", "2", "3"]


@pytest.mark.parametrize(
    "sdp",
    [
        None,
        7,
        b"v=0\r\n",
        "",
        "hello",
        "o=- 1 1 IN IP4 0.0.0.0\r\nv=0\r\n",
        "v=0\r\n",
        "v=0\r\ns=-\r\n",
        "v=0\r\nm=video 9 X 96\r\nnot a line\r\n",
        "v=0\r\nm=video 9 X 96\r\nA=upper\r\n",
        "v=0\r\nm=video 9 X 96\r\na=x\x00y\r\n",
        "v=0\r\nm=video 9 X 96\r\na=mid:has space\r\n",
        "v=0\r\n" + "m=audio 9 X 0\r\n" * (MAX_MEDIA_SECTIONS + 1),
        "v=0\r\nm=video 9 X 96\r\na=" + "x" * MAX_SDP_BYTES,
    ],
)
def test_what_is_not_an_sdp_is_refused(sdp):
    with pytest.raises(SignalError):
        check_sdp(sdp)


def test_a_video_section_is_the_display_its_stream_is_named_after():
    tracks = offer_tracks(check_sdp(OFFER), DISPLAYS)
    assert tracks == [
        Track("0", "video", "display_0"),
        Track("1", "video", "display_1"),
        Track("2", "audio"),
        Track("3", "application"),
    ]


def test_video_sections_that_are_not_named_after_displays_are_the_displays_in_order():
    renamed = (DisplayCaps("main"), DisplayCaps("cluster"))
    assert [t.display for t in offer_tracks(check_sdp(OFFER), renamed)] == ["main", "cluster", None, None]
    one = (DisplayCaps("main"),)
    assert [t.display for t in offer_tracks(check_sdp(OFFER), one)] == ["main", None, None, None]


def test_an_hmi_that_declares_no_displays_has_one_picture():
    assert [t.display for t in offer_tracks(check_sdp(OFFER))] == [None, None, None, None]


def test_a_media_section_without_a_mid_is_not_a_track():
    sdp = "v=0\r\nm=video 9 X 96\r\nm=audio 9 X 0\r\na=mid:a\r\n"
    assert offer_tracks(check_sdp(sdp)) == [Track("a", "audio")]


# -- the exporter's lines ----------------------------------------------------------------------------------------------


def test_the_session_line_has_the_servers_the_relay_the_channels_and_the_displays():
    info = SessionInfo((IceServer(("stun:s.example.org:3478",)),), Relay(3478, "cvd", "cuttlefish"), ("input-channel",))
    line = session_line(info, DISPLAYS)
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    assert json.loads(line) == {
        "type": "session",
        "v": 1,
        "ice_servers": [{"urls": ["stun:s.example.org:3478"]}],
        "relay": {"port": 3478, "transport": "tcp", "username": "cvd", "credential": "cuttlefish"},
        "channels": ["input-channel"],
        "displays": [display.info() for display in DISPLAYS],
    }
    assert json.loads(session_line(SessionInfo()))["relay"] is None


def test_the_other_lines_are_one_json_object_each():
    assert json.loads(offer_line("v=0\r\n", [Track("0", "video", "display_0")])) == {
        "type": "offer",
        "sdp": "v=0\r\n",
        "tracks": [{"mid": "0", "kind": "video", "display": "display_0"}],
    }
    assert json.loads(candidate_line(IceCandidate(FAKE_CANDIDATE, "0", 0))) == {
        "type": "candidate",
        "candidate": FAKE_CANDIDATE,
        "sdpMid": "0",
        "sdpMLineIndex": 0,
    }
    assert json.loads(candidate_line(IceCandidate(FAKE_CANDIDATE, "0", 0, "ab")))["usernameFragment"] == "ab"
    assert json.loads(signal_error_line("no")) == {"type": "error", "message": "no"}
    assert json.loads(closed_line(None)) == {"type": "closed", "reason": "the session ended"}
    assert json.loads(closed_line("gone"))["reason"] == "gone"


# -- a viewer's lines --------------------------------------------------------------------------------------------------


def test_the_three_messages_of_a_viewer_are_parsed():
    assert parse_signal(b'{"type": "ready"}') == Ready()
    answer = parse_signal(json.dumps({"type": "answer", "sdp": fake_answer(OFFER)}))
    assert isinstance(answer, Answer) and answer.sdp == fake_answer(OFFER) and len(answer.sections) == 4
    assert parse_signal(candidate(sdpMid="0", sdpMLineIndex=0, usernameFragment="abcd")) == IceCandidate(
        FAKE_CANDIDATE, "0", 0, "abcd"
    )
    assert parse_signal(candidate(sdpMid="0")) == IceCandidate(FAKE_CANDIDATE, "0", None)
    assert parse_signal(candidate(sdpMLineIndex=1)) == IceCandidate(FAKE_CANDIDATE, None, 1)


def test_the_end_of_the_candidates_is_an_empty_candidate():
    end = parse_signal('{"type": "candidate", "candidate": "", "sdpMid": "0"}')
    assert isinstance(end, IceCandidate) and end.end
    assert parse_signal('{"type": "candidate", "candidate": ""}') == IceCandidate("")


@pytest.mark.parametrize(
    "address",
    ["192.0.2.7", "2001:db8::1", "c7f3b7d2-98a4-4e39-8f1c-2b6f1a2f1f10.local", "host.example.org"],
)
def test_a_candidate_s_address_is_an_address_or_a_name(address):
    line = f"candidate:1 1 udp 2122260223 {address} 50000 typ host"
    parsed = parse_signal(json.dumps({"type": "candidate", "candidate": line, "sdpMid": "0"}))
    assert isinstance(parsed, IceCandidate) and parsed.candidate == line


def test_a_tcp_candidate_with_its_extensions_is_one():
    line = "candidate:3 1 tcp 1518280447 192.0.2.7 9 typ host tcptype active generation 0 ufrag ab+c network-id 1"
    assert isinstance(
        parse_signal(json.dumps({"type": "candidate", "candidate": line, "sdpMLineIndex": 0})), IceCandidate
    )


@pytest.mark.parametrize(
    "line",
    [
        "",
        "ready",
        "[]",
        "7",
        "null",
        "{",
        "{}",
        '{"type": 7}',
        '{"type": "offer", "sdp": "v=0"}',
        '{"type": "request-offer"}',
        '{"type": "ice-candidate", "candidate": "x"}',
        '{"type": "ready", "ice_servers": []}',
        '{"type": "answer"}',
        '{"type": "answer", "sdp": 7}',
        '{"type": "answer", "sdp": "v=0\\r\\n"}',
        '{"type": "answer", "sdp": "v=0\\r\\nm=video 9 X 96\\r\\n", "type2": 1}',
        '{"type": "candidate"}',
        '{"type": "candidate", "candidate": 7, "sdpMid": "0"}',
        '{"type": "candidate", "candidate": {"candidate": "candidate:1 1 udp 1 192.0.2.7 9 typ host"}, "sdpMid": "0"}',
        # the candidate as a bare string beside the mid fields of a device's own protocol
        candidate(mid="0", mLineIndex=0),
        candidate(),
        candidate(sdpMid=0),
        candidate(sdpMid=""),
        candidate(sdpMid="a b"),
        candidate(sdpMLineIndex="0"),
        candidate(sdpMLineIndex=-1),
        candidate(sdpMLineIndex=True),
        candidate(sdpMLineIndex=1.5),
        candidate(sdpMid="0", usernameFragment="a b"),
        candidate(sdpMid="0", usernameFragment=7),
        candidate(sdpMid="0", extra=1),
    ],
)
def test_a_line_that_is_not_one_of_the_messages_is_refused(line):
    with pytest.raises(SignalError):
        parse_signal(line)


@pytest.mark.parametrize(
    "text",
    [
        "candidate",
        "842163049 1 udp 1677729535 192.0.2.7 46154 typ srflx",
        "a=candidate:1 1 udp 1 192.0.2.7 9 typ host",
        "candidate:1 1 udp 1 192.0.2.7 9",
        "candidate:1 1 udp 1 192.0.2.7 9 typ bogus",
        "candidate:1 1 udp 1 192.0.2.7 99999 typ host",
        "candidate:1 0 udp 1 192.0.2.7 9 typ host",
        "candidate:1 1 udp 1 192.0.2.7 9 typ host\r\na=ice-lite",
        "candidate:1 1 udp 1 192.0.2.7 9 typ host raddr",
        "candidate:1 1 udp 1 192.0.2.7 9 typ host name va lue",
        'candidate:1 1 udp 1 192.0.2.7 9 typ host x "quoted"',
        "candidate:1 1 udp 1 19 2.0.2.7 9 typ host",
        " candidate:1 1 udp 1 192.0.2.7 9 typ host",
        "candidate:1 1 udp 1 192.0.2.7 9 typ host" + " generation 0" * 50,
    ],
)
def test_what_is_not_a_candidate_line_is_refused(text):
    assert len(text) <= MAX_CANDIDATE_CHARS or text.startswith("candidate:")
    with pytest.raises(SignalError):
        parse_signal(json.dumps({"type": "candidate", "candidate": text, "sdpMid": "0"}))


# -- the order of a session --------------------------------------------------------------------------------------------


def test_a_session_is_ready_once():
    negotiation = Negotiation()
    negotiation.ready()
    with pytest.raises(SignalError, match="ready"):
        negotiation.ready()


def test_an_answer_needs_an_offer_and_is_given_once():
    negotiation = Negotiation()
    answer = parse_signal(json.dumps({"type": "answer", "sdp": fake_answer(OFFER)}))
    assert isinstance(answer, Answer)
    with pytest.raises(SignalError, match="no offer"):
        negotiation.answer(answer)
    negotiation.offered(OFFER)
    assert negotiation.answer(answer) == fake_answer(OFFER)
    with pytest.raises(SignalError, match="answered already"):
        negotiation.answer(answer)


def test_an_answer_has_the_offer_s_media_sections():
    negotiation = Negotiation()
    negotiation.offered(OFFER)
    short = parse_signal(json.dumps({"type": "answer", "sdp": fake_answer(fake_offer())}))
    assert isinstance(short, Answer)
    with pytest.raises(SignalError, match="media sections"):
        negotiation.answer(short)


def test_an_offer_that_is_not_an_sdp_is_not_taken_from_the_device_either():
    with pytest.raises(SignalError, match="the offer"):
        Negotiation().offered("not an sdp")


def test_a_candidate_comes_after_the_answer():
    negotiation = Negotiation()
    negotiation.offered(OFFER)
    with pytest.raises(SignalError, match="after the answer"):
        negotiation.candidate(IceCandidate(FAKE_CANDIDATE, "0", 0))


def test_the_device_is_told_both_the_mid_and_the_index_of_a_candidate():
    negotiation = answered()
    assert negotiation.candidate(IceCandidate(FAKE_CANDIDATE, "1")) == IceCandidate(FAKE_CANDIDATE, "1", 1)
    assert negotiation.candidate(IceCandidate(FAKE_CANDIDATE, None, 2)) == IceCandidate(FAKE_CANDIDATE, "2", 2)
    assert negotiation.candidate(IceCandidate(FAKE_CANDIDATE, "3", 3, "ab")) == IceCandidate(
        FAKE_CANDIDATE, "3", 3, "ab"
    )
    assert negotiation.candidates == 3


def test_a_candidate_of_a_media_section_the_offer_does_not_have_is_refused():
    negotiation = answered()
    for wrong in (
        IceCandidate(FAKE_CANDIDATE, "9"),
        IceCandidate(FAKE_CANDIDATE, None, 4),
        IceCandidate(FAKE_CANDIDATE, "0", 1),
    ):
        with pytest.raises(SignalError, match="media section"):
            negotiation.candidate(wrong)
    assert negotiation.candidates == 0


def test_the_end_of_the_candidates_is_taken_and_not_passed_on():
    negotiation = answered()
    assert negotiation.candidate(IceCandidate("", "0")) is None
    assert negotiation.candidates == 0


def test_a_viewer_s_candidates_are_limited():
    negotiation = answered()
    for _ in range(MAX_CANDIDATES):
        negotiation.candidate(IceCandidate(FAKE_CANDIDATE, "0"))
    with pytest.raises(SignalError, match="candidates"):
        negotiation.candidate(IceCandidate(FAKE_CANDIDATE, "0"))
    assert negotiation.candidate(IceCandidate("", "0")) is None  # the end may still come
