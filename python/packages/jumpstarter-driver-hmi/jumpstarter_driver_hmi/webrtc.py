"""The WebRTC mode of the HMI interface: its vocabulary and the signaling wire format. Pure code, no Jumpstarter, no
I/O, and no WebRTC stack.

An HMI has one or two **transports** for its picture, declared in ``hmi_info()["transports"]``:

``framed``
    The ``video()`` stream of :mod:`jumpstarter_driver_hmi.common`: access units in one codec, through the exporter's
    hub. Every viewer works with it, and it is what is recorded.
``webrtc``
    The device (or the exporter) has a WebRTC streamer of its own, and a viewer that has a WebRTC stack (a browser)
    connects to it directly: the media never passes through Jumpstarter's stream, only the **signaling** does, on the
    ``webrtc()`` stream described here, and, where the streamer is only reachable from the exporter, the packets of a
    TURN relay on the ``webrtc_relay()`` stream.

Whatever the device's own signaling protocol is, the exporter speaks it, and a viewer only ever sees the one below.
What a viewer sends is checked here, field by field, before the exporter translates it: a message that is not exactly
one of these never reaches the device.

**The signaling stream** (what ``webrtc()`` carries): one JSON object per line, each with a ``type``. One stream is one
viewer's session, and closing it ends the session. The HMI always **offers** and the viewer always **answers**.

From the exporter::

    {"type": "session", "v": 1, "ice_servers": [{"urls": ["stun:stun.example.org:3478"]}],
     "relay": {"port": 3478, "transport": "tcp", "username": "u", "credential": "c"},
     "channels": ["input-channel"],
     "displays": [{"id": "display_0", "label": "Display 0", "width": 1080, "height": 600}]}
    {"type": "offer", "sdp": "v=0\\r\\n...",
     "tracks": [{"mid": "0", "kind": "video", "display": "display_0"}, {"mid": "2", "kind": "audio", "display": null}]}
    {"type": "candidate", "candidate": "candidate:1 1 udp 2122260223 10.0.0.2 40000 typ host",
     "sdpMid": "0", "sdpMLineIndex": 0}
    {"type": "error", "message": "..."}
    {"type": "closed", "reason": "..."}

To the exporter::

    {"type": "ready"}
    {"type": "answer", "sdp": "v=0\\r\\n..."}
    {"type": "candidate", "candidate": "candidate:1 1 udp 2122260223 192.0.2.7 50000 typ host",
     "sdpMid": "0", "sdpMLineIndex": 0, "usernameFragment": "abcd"}

*session* is always the first line. ``ice_servers`` are ICE servers the viewer can use as they are (the dictionaries
of ``RTCConfiguration.iceServers``). ``relay``, when it is not ``null``, is a TURN server that listens on the
exporter's side only: the viewer listens on a loopback port of its own (``port`` if it is free, so that the address is
the one the device knows, any other otherwise), passes every connection to a ``webrtc_relay()`` stream of the HMI, and
adds ``{"urls": ["turn:127.0.0.1:<that port>?transport=tcp"], "username": ..., "credential": ...}`` to its ICE servers.
``channels`` are data channels the viewer creates on its peer connection, by these labels, **before** it says it is
ready (a streamer expects the ones its own client makes); the viewer writes nothing to them. ``displays`` are the
HMI's displays as far as they are known (see ``tracks``).

*ready* says the viewer has its peer connection (and its relay, and the channels): the exporter then asks the device
for its offer. It is sent once.

*offer* carries the device's SDP and what each of its media sections is: ``tracks`` has one entry per section that has
a ``mid``, with its ``kind`` (``video``, ``audio`` or ``application``) and, for a video section, the ``display`` it
shows (``null`` for an HMI that declares no displays, which has one picture, and where the exporter cannot tell). A
viewer shows each video track as that display and aims its pointer events at it (``display`` in a pointer event, see
:mod:`jumpstarter_driver_hmi.common`).

*answer* is the viewer's SDP, sent once, after the offer. It must be an SDP: it begins with ``v=0``, is made of
``<letter>=<value>`` lines, has as many media sections as the offer, and is at most ``MAX_SDP_BYTES`` long.

*candidate* is one ICE candidate, either way, in the fields of ``RTCIceCandidate.toJSON()``. The viewer sends its own
only after its answer. ``candidate`` must be a candidate line (``candidate:<foundation> <component> <transport>
<priority> <address> <port> typ <type> ...``); ``sdpMid`` or ``sdpMLineIndex`` must say which media section of the
offer it belongs to, and when only one is given the exporter fills in the other from the offer, so the device is
always told both. An empty ``candidate`` (the end of the candidates) is accepted and not passed on. At most
``MAX_CANDIDATES`` are taken from one viewer.

*error* answers a line the exporter did not take; the session goes on. *closed* is the last line: the device ended
the session, or it could not be made (``reason`` says why), and the stream ends after it.

**Input** does not use WebRTC: it stays on the HMI's ``input()`` stream, in the interface's own events, for every
transport (see the package README for why)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any

#: The transports of an HMI's picture, as ``hmi_info()["transports"]`` names them.
TRANSPORT_FRAMED = "framed"
TRANSPORT_WEBRTC = "webrtc"
TRANSPORTS = (TRANSPORT_FRAMED, TRANSPORT_WEBRTC)
#: Version of the signaling format, in ``hmi_info()["webrtc"]`` and in every ``session`` line.
SIGNAL_VERSION = 1
#: The largest SDP either side may send, in bytes (an offer of a dozen media sections is a few kB).
MAX_SDP_BYTES = 64 * 1024
#: The longest signaling line: an SDP as a JSON string, and the rest of its line.
MAX_SIGNAL_LINE_BYTES = 2 * MAX_SDP_BYTES + 4096
#: The longest candidate line.
MAX_CANDIDATE_CHARS = 512
#: Most candidates one viewer may send in a session (a browser with a few interfaces gathers a few dozen).
MAX_CANDIDATES = 256
#: Most media sections an SDP may have.
MAX_MEDIA_SECTIONS = 32
#: Most data channels a session may ask the viewer to make.
MAX_CHANNELS = 32

#: A display's id, as it is named on the wire: ``display_0``, ``cluster``.
DISPLAY_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
#: The video codecs a WebRTC HMI may say it sends (what a browser's WebRTC stack decodes).
RTC_VIDEO_CODECS = ("vp8", "vp9", "h264", "av1")
_KINDS = ("video", "audio", "application")
_CHANNEL_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_ICE_URL = re.compile(r"(stun|stuns|turn|turns):[A-Za-z0-9.\-\[\]:]{1,255}(\?transport=(udp|tcp))?")
_TOKEN = re.compile(r"[A-Za-z0-9+/_.:\-]{1,256}")
_MID = re.compile(r"[A-Za-z0-9!#$%&'*+\-.^_`{|}~]{1,32}")
#: RFC 8839's candidate attribute, as ``RTCIceCandidate.candidate`` has it. The address is an IPv4 or IPv6 address or a
#: name (a browser hides its host addresses behind ``<uuid>.local``); extensions are name and value pairs.
_CANDIDATE = re.compile(
    r"candidate:[A-Za-z0-9+/]{1,32} (?P<component>[0-9]{1,3}) (?P<transport>[A-Za-z0-9]{1,16}) [0-9]{1,10} "
    r"[A-Za-z0-9.:\-]{1,255} (?P<port>[0-9]{1,5}) typ (host|srflx|prflx|relay)"
    r"(?: [A-Za-z0-9\-]{1,32} [A-Za-z0-9.:\-+/_]{1,255})*"
)
_SDP_LINE = re.compile(r"[a-z]=[^\x00\r\n]*")


class SignalError(ValueError):
    """A signaling line is wrong, or comes at the wrong time: it is answered with an ``error`` line and not passed on;
    the session goes on.
    """


# -- what an HMI declares ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DisplayCaps:
    """One display of an HMI that has several, or whose pictures come over WebRTC: its ``id`` (what a pointer event
    and a track name it by), a ``label`` for a person, and its size in its own pixels (``None``: not known until the
    picture is seen).
    """

    id: str
    label: str = ""
    width: int | None = None
    height: int | None = None

    def __post_init__(self) -> None:
        """Refuse what the interface does not have."""
        if not isinstance(self.id, str) or not DISPLAY_ID.fullmatch(self.id) or not isinstance(self.label, str):
            raise ValueError(f"a display has a short id (letters, digits, - and _) and a text label: {self.id!r}")
        if (self.width is None) != (self.height is None):
            raise ValueError("a display has a width and a height, or neither")
        for name in ("width", "height"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 16384):
                raise ValueError(f"a display's {name} is a whole number from 1 to 16384: {value!r}")

    @property
    def size(self) -> tuple[int, int] | None:
        """``(width, height)``, or ``None`` when it is not known."""
        return None if self.width is None or self.height is None else (self.width, self.height)

    @classmethod
    def parse(cls, value: object) -> DisplayCaps:
        """A display from an exporter's config: its id, or a mapping with ``id`` (and optionally ``label``, ``width``
        and ``height``).

        Raises:
            ValueError: If it is neither.
        """
        if isinstance(value, str):
            return cls(value)
        if isinstance(value, dict) and "id" in value and set(value) <= {"id", "label", "width", "height"}:
            return cls(value["id"], value.get("label", ""), value.get("width"), value.get("height"))
        raise ValueError(f"a display is an id or a mapping with id, label, width and height: {value!r}")

    def info(self) -> dict[str, Any]:
        """The ``hmi_info()`` form."""
        label = self.label or self.id.replace("-", " ").replace("_", " ").title()
        return {"id": self.id, "label": label, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class WebRtcCaps:
    """What the WebRTC transport of an HMI is: the ``video`` codecs its streamer sends (a hint for a viewer, which
    negotiates them in the SDP anyway), whether it has ``audio``, and whether the streamer is only reachable through a
    ``relay`` on the exporter's side (the viewer then forwards a local port to ``webrtc_relay()``).
    """

    video: tuple[str, ...] = ("vp8",)
    audio: bool = False
    relay: bool = False

    def __post_init__(self) -> None:
        """Refuse what the interface does not have."""
        if not self.video or any(codec not in RTC_VIDEO_CODECS for codec in self.video):
            raise ValueError(f"the video codecs of WebRTC are {', '.join(RTC_VIDEO_CODECS)}: {self.video!r}")

    def info(self) -> dict[str, Any]:
        """The ``hmi_info()`` form."""
        return {"v": SIGNAL_VERSION, "video": list(self.video), "audio": self.audio, "relay": self.relay}


# -- a session ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class IceServer:
    """An ICE server a viewer can reach as it is: one entry of ``RTCConfiguration.iceServers``."""

    urls: tuple[str, ...]
    username: str | None = None
    credential: str | None = None

    def __post_init__(self) -> None:
        """Refuse what is not a STUN or TURN address."""
        if not self.urls or any(not isinstance(url, str) or not _ICE_URL.fullmatch(url) for url in self.urls):
            raise ValueError(f"an ICE server has stun: or turn: addresses: {self.urls!r}")

    def info(self) -> dict[str, Any]:
        """The wire form."""
        server: dict[str, Any] = {"urls": list(self.urls)}
        if self.username is not None:
            server["username"] = self.username
        if self.credential is not None:
            server["credential"] = self.credential
        return server


@dataclass(frozen=True)
class Relay:
    """A TURN server on the exporter's side that a viewer reaches only through ``webrtc_relay()``: the ``port`` it
    listens on there (the one the viewer should listen on too, if it can), its ``transport`` (``tcp``: the relay rides
    a byte stream) and the credentials it takes.
    """

    port: int
    username: str
    credential: str
    transport: str = "tcp"

    def __post_init__(self) -> None:
        """Refuse what cannot be a relay."""
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValueError(f"a relay's port is from 1 to 65535: {self.port!r}")
        if self.transport != "tcp":
            raise ValueError("a relay that rides the HMI's stream is TURN over TCP")

    def info(self) -> dict[str, Any]:
        """The wire form."""
        return {
            "port": self.port,
            "transport": self.transport,
            "username": self.username,
            "credential": self.credential,
        }


@dataclass(frozen=True)
class SessionInfo:
    """What a viewer needs before it can answer: the ICE servers, the relay if there is one, and the data channels it
    must make.
    """

    ice_servers: tuple[IceServer, ...] = ()
    relay: Relay | None = None
    channels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Refuse channel labels a viewer could not be told safely."""
        if len(self.channels) > MAX_CHANNELS or any(
            not isinstance(label, str) or not _CHANNEL_LABEL.fullmatch(label) for label in self.channels
        ):
            raise ValueError(f"the channels are at most {MAX_CHANNELS} short labels: {self.channels!r}")


@dataclass(frozen=True)
class IceCandidate:
    """One ICE candidate, in the fields of ``RTCIceCandidate.toJSON()``. An empty ``candidate`` is the end of the
    candidates.
    """

    candidate: str
    sdp_mid: str | None = None
    sdp_mline_index: int | None = None
    username_fragment: str | None = None

    @property
    def end(self) -> bool:
        """Whether this is the end-of-candidates marker."""
        return self.candidate == ""

    def info(self) -> dict[str, Any]:
        """The wire form (without its ``type``)."""
        out: dict[str, Any] = {
            "candidate": self.candidate,
            "sdpMid": self.sdp_mid,
            "sdpMLineIndex": self.sdp_mline_index,
        }
        if self.username_fragment is not None:
            out["usernameFragment"] = self.username_fragment
        return out


@dataclass(frozen=True)
class MediaSection:
    """One media section of an SDP: its place, its ``kind`` (``video``, ``audio``, ``application`` or another word),
    its ``mid`` and the id of the media stream its track belongs to (``None`` where the SDP does not say).
    """

    index: int
    kind: str
    mid: str | None = None
    stream: str | None = None


@dataclass(frozen=True)
class Track:
    """What a media section of the offer is, for the viewer: see the module documentation."""

    mid: str
    kind: str
    display: str | None = None

    def info(self) -> dict[str, Any]:
        """The wire form."""
        return {"mid": self.mid, "kind": self.kind, "display": self.display}


# -- SDP ---------------------------------------------------------------------------------------------------------------


def check_sdp(sdp: object, what: str = "the SDP") -> list[MediaSection]:
    """The media sections of ``sdp``, having checked that it is one: a string that begins with ``v=0``, made of
    ``<letter>=<value>`` lines, no longer than ``MAX_SDP_BYTES``, with at least one media section and at most
    ``MAX_MEDIA_SECTIONS``.

    Raises:
        SignalError: If it is not.
    """
    if not isinstance(sdp, str):
        raise SignalError(f"{what} must be a string")
    if len(sdp.encode(errors="replace")) > MAX_SDP_BYTES:
        raise SignalError(f"{what} is longer than {MAX_SDP_BYTES} bytes")
    lines = [line for line in sdp.replace("\r\n", "\n").split("\n") if line]
    if not lines or lines[0] != "v=0":
        raise SignalError(f"{what} does not begin with v=0")
    if any(not _SDP_LINE.fullmatch(line) for line in lines):
        raise SignalError(f"{what} has a line that is not <letter>=<value>")
    sections: list[MediaSection] = []
    for line in lines:
        if line.startswith("m="):
            sections.append(MediaSection(len(sections), line[2:].split(" ", 1)[0]))
        elif sections:
            sections[-1] = _described(sections[-1], line, what)
    if not sections:
        raise SignalError(f"{what} has no media section")
    if len(sections) > MAX_MEDIA_SECTIONS:
        raise SignalError(f"{what} has more than {MAX_MEDIA_SECTIONS} media sections")
    return sections


def _described(section: MediaSection, line: str, what: str) -> MediaSection:
    """``section`` with what an attribute line of it says: its mid, or the media stream of its track."""
    if line.startswith("a=mid:"):
        mid = line[6:].strip()
        if not _MID.fullmatch(mid):
            raise SignalError(f"{what} has a mid that is not a token")
        return replace(section, mid=mid)
    if line.startswith("a=msid:") and section.stream is None:
        stream = line[7:].strip().split(" ", 1)[0]
        if stream and stream != "-":
            return replace(section, stream=stream)
    return section


def offer_tracks(sections: list[MediaSection], displays: tuple[DisplayCaps, ...] = ()) -> list[Track]:
    """What each media section of an offer is. A video section shows the display its media stream is named after (a
    streamer names the stream of a display by the display's id); where the streams are not named so, the video
    sections are the ``displays`` in their order. Beyond them, and for an HMI that declares no displays (it has one
    picture), the display is ``None``.
    """
    known = {display.id for display in displays}
    videos = [section for section in sections if section.kind == "video"]
    named = bool(known) and all(section.stream in known for section in videos)
    tracks: list[Track] = []
    position = 0
    for section in sections:
        if section.mid is None:
            continue
        kind = section.kind if section.kind in _KINDS else "application"
        display = None
        if kind == "video":
            if named:
                display = section.stream
            elif position < len(displays):
                display = displays[position].id
            position += 1
        tracks.append(Track(section.mid, kind, display))
    return tracks


# -- what the exporter sends -------------------------------------------------------------------------------------------


def _line(message: dict[str, Any]) -> bytes:
    return (json.dumps(message, separators=(",", ":")) + "\n").encode()


def session_line(info: SessionInfo, displays: tuple[DisplayCaps, ...] = ()) -> bytes:
    """The first line of a session."""
    return _line(
        {
            "type": "session",
            "v": SIGNAL_VERSION,
            "ice_servers": [server.info() for server in info.ice_servers],
            "relay": info.relay.info() if info.relay is not None else None,
            "channels": list(info.channels),
            "displays": [display.info() for display in displays],
        }
    )


def offer_line(sdp: str, tracks: list[Track]) -> bytes:
    """The device's offer and what its media sections are."""
    return _line({"type": "offer", "sdp": sdp, "tracks": [track.info() for track in tracks]})


def candidate_line(candidate: IceCandidate) -> bytes:
    """One candidate of the device."""
    return _line({"type": "candidate", **candidate.info()})


def signal_error_line(message: str) -> bytes:
    """The answer to a line that was not taken."""
    return _line({"type": "error", "message": message})


def closed_line(reason: str | None) -> bytes:
    """The last line of a session."""
    return _line({"type": "closed", "reason": reason or "the session ended"})


# -- what a viewer sends -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ready:
    """The viewer has its peer connection: ask the device for its offer."""


@dataclass(frozen=True)
class Answer:
    """The viewer's SDP."""

    sdp: str
    sections: tuple[MediaSection, ...] = field(default=(), compare=False)


SignalMessage = Ready | Answer | IceCandidate

_FIELDS = {
    "ready": frozenset({"type"}),
    "answer": frozenset({"type", "sdp"}),
    "candidate": frozenset({"type", "candidate", "sdpMid", "sdpMLineIndex", "usernameFragment"}),
}


def parse_candidate(message: dict[str, Any]) -> IceCandidate:
    """The candidate a ``candidate`` message carries, every field checked.

    Raises:
        SignalError: If a field is missing or cannot be right.
    """
    text = message.get("candidate")
    if not isinstance(text, str):
        raise SignalError("candidate.candidate must be a string")
    mid, index, fragment = message.get("sdpMid"), message.get("sdpMLineIndex"), message.get("usernameFragment")
    if mid is not None and (not isinstance(mid, str) or not _MID.fullmatch(mid)):
        raise SignalError("candidate.sdpMid must be the mid of a media section")
    if index is not None and (isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 2**16):
        raise SignalError("candidate.sdpMLineIndex must be the index of a media section")
    if fragment is not None and (not isinstance(fragment, str) or not _TOKEN.fullmatch(fragment)):
        raise SignalError("candidate.usernameFragment must be an ICE username fragment")
    if text == "":
        return IceCandidate("", mid, index, fragment)
    if len(text) > MAX_CANDIDATE_CHARS:
        raise SignalError(f"a candidate is at most {MAX_CANDIDATE_CHARS} characters")
    match = _CANDIDATE.fullmatch(text)
    if match is None or not 1 <= int(match["component"]) <= 256 or int(match["port"]) > 65535:
        raise SignalError(
            "candidate.candidate must be a candidate line "
            "(candidate:<foundation> <component> <transport> <priority> <address> <port> typ <type> ...)"
        )
    if mid is None and index is None:
        raise SignalError("a candidate says which media section it is of: sdpMid or sdpMLineIndex")
    return IceCandidate(text, mid, index, fragment)


def parse_signal(line: bytes | str) -> SignalMessage:
    """One line a viewer sent, as a message: every field is checked, and one the message does not have is refused.

    Raises:
        SignalError: If the line is not valid JSON, not one of the messages, or malformed.
    """
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        raise SignalError("a signaling line is one JSON object") from None
    if not isinstance(message, dict):
        raise SignalError("a signaling line is one JSON object")
    kind = message.get("type")
    allowed = _FIELDS.get(kind) if isinstance(kind, str) else None
    if allowed is None:
        raise SignalError('a signaling line has "type": "ready", "answer" or "candidate"')
    unknown = sorted(str(name) for name in set(message) - allowed)
    if unknown:
        raise SignalError(f"a {kind} message has no {', '.join(unknown)}")
    if kind == "ready":
        return Ready()
    if kind == "answer":
        sections = check_sdp(message.get("sdp"), "the answer")
        return Answer(message["sdp"], tuple(sections))
    return parse_candidate(message)


class Negotiation:
    """The order of one session, and what the exporter must know of it to pass a viewer's messages on: the offer's
    media sections, whether the viewer has answered, how many candidates it has sent.

    The exporter calls :meth:`ready`, :meth:`answer` and :meth:`candidate` with what a viewer sent (parsed by
    :func:`parse_signal`) and passes on what they return; each raises ``SignalError`` for a message that comes at the
    wrong time. :meth:`offered` is told the device's offer.
    """

    def __init__(self) -> None:
        """A session that has not begun."""
        self.is_ready = False
        self.sections: list[MediaSection] | None = None
        self.answered = False
        self.candidates = 0

    def ready(self) -> None:
        """The viewer is ready (once)."""
        if self.is_ready:
            raise SignalError("the session was ready already")
        self.is_ready = True

    def offered(self, sdp: str) -> list[MediaSection]:
        """The device's offer: its media sections (kept for the answer and the candidates).

        Raises:
            SignalError: If the device's offer is not an SDP.
        """
        self.sections = check_sdp(sdp, "the offer")
        self.answered = False
        return self.sections

    def answer(self, answer: Answer) -> str:
        """The viewer's answer: its SDP, to pass on.

        Raises:
            SignalError: If there is no offer to answer, it was answered already, or the answer does not have the
                offer's media sections.
        """
        if self.sections is None:
            raise SignalError("there is no offer to answer yet")
        if self.answered:
            raise SignalError("the offer was answered already")
        if len(answer.sections) != len(self.sections):
            raise SignalError(
                f"the answer has {len(answer.sections)} media sections and the offer {len(self.sections)}"
            )
        self.answered = True
        return answer.sdp

    def candidate(self, candidate: IceCandidate) -> IceCandidate | None:
        """A viewer's candidate, with both its ``sdpMid`` and its ``sdpMLineIndex`` (the one it did not say is the
        offer's), to pass on; ``None`` for the end of the candidates, which is not.

        Raises:
            SignalError: If the viewer has not answered, has sent too many, or the candidate names a media section the
                offer does not have (or two different ones).
        """
        if self.sections is None or not self.answered:
            raise SignalError("a candidate comes after the answer")
        if candidate.end:
            return None
        if self.candidates >= MAX_CANDIDATES:
            raise SignalError(f"more than {MAX_CANDIDATES} candidates")
        mid, index = candidate.sdp_mid, candidate.sdp_mline_index
        if index is None:
            index = next((section.index for section in self.sections if section.mid == mid), None)
            if index is None:
                raise SignalError(f"the offer has no media section {mid}")
        elif index >= len(self.sections):
            raise SignalError(f"the offer has no media section {index}")
        section = self.sections[index]
        if mid is None:
            mid = section.mid
            if mid is None:
                raise SignalError(f"media section {index} of the offer has no mid")
        elif section.mid != mid:
            raise SignalError(f"media section {index} of the offer is not {mid}")
        self.candidates += 1
        return IceCandidate(candidate.candidate, mid, index, candidate.username_fragment)
