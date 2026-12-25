"""
Jumpstarter exporter driver for mitmproxy.

Manages mitmdump/mitmweb as a subprocess on the exporter host, providing
HTTP(S) interception, traffic recording, server replay, and API endpoint
mocking for DUT (device under test) HiL testing.

The driver supports four operational modes:

- **mock**: Intercept traffic and return mock responses for configured
  API endpoints. This is the primary mode for DUT testing where
  you need deterministic backend responses.

- **passthrough**: Transparent proxy that logs traffic without
  modifying it. Useful for debugging what the DUT is actually
  sending to production servers.

- **record**: Capture all traffic to a binary flow file for later
  replay. Use this to record a "golden" session against a real
  backend, then replay it deterministically in CI.

- **replay**: Serve responses from a previously recorded flow file.
  Combined with record mode, this enables fully offline testing.

Each mode can optionally run with the mitmweb UI for interactive
debugging, or headless via mitmdump for CI/CD pipelines.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import anyio
import yaml
from pydantic import BaseModel, model_validator

from jumpstarter.driver import Driver, export, exportstream

logger = logging.getLogger(__name__)

def _verify_mitmproxy_binary(binary: str) -> str | None:
    # mitmproxy is launched as an external program, not a Python dependency, so
    # check it is on PATH up front rather than letting Popen raise a bare error.
    if shutil.which(binary) is None:
        return (
            f"Error: '{binary}' not found on PATH. Install mitmproxy separately, "
            f"e.g. `uv tool install mitmproxy` or `pipx install mitmproxy`."
        )
    return None

#: File the shaping config is written to and the addon reads back.
#:
#: One owner for both halves. The driver used to write the literal in two places
#: while the addon read its own constant, and a rename on either side turned the
#: whole feature into a no-op with a green suite — the two sides were covered and
#: nothing crossed between them.
SHAPING_CONFIG_NAME = "shaping.json"

#: Ceiling on the delay knobs, in milliseconds.
#:
#: A delay is added per flow with a real sleep, so an out-of-range figure does not
#: emulate a weak link — it hangs every request behind it for as long as it says,
#: past any client timeout, with nothing in the reply to suggest that is what was
#: asked for. Realistic weak-link profiles add a second or so, so a minute
#: is far above every legitimate request while still refusing the ones that can
#: only be a mistake: a value in the wrong unit, or a stray zero.
MAX_DELAY_MS = 60_000

# ── Capture export helpers ───────────────────────────────────

# Content-type → file extension mapping for captured responses.
_CONTENT_TYPE_EXTENSIONS: dict[str, str] = {
    "application/json": ".json",
    "application/xml": ".xml",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/gzip": ".gz",
    "application/octet-stream": ".bin",
    "application/javascript": ".js",
    "application/x-protobuf": ".pb",
    "application/x-tar": ".tar",
    "application/x-firmware": ".fw",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/mpeg": ".mpg",
    "text/html": ".html",
    "text/css": ".css",
    "text/plain": ".txt",
    "text/xml": ".xml",
    "text/csv": ".csv",
}


def _content_type_to_ext(content_type: str) -> str:
    """Map a base content-type to a file extension.

    Checks the explicit table first, then ``mimetypes.guess_extension``,
    and finally returns ``.bin``.
    """
    if not content_type:
        return ".bin"
    ct = content_type.split(";")[0].strip().lower()
    if ct in _CONTENT_TYPE_EXTENSIONS:
        return _CONTENT_TYPE_EXTENSIONS[ct]
    import mimetypes
    ext = mimetypes.guess_extension(ct, strict=False)
    if ext:
        return ext
    return ".bin"


class _LiteralStr(str):
    """String subclass that YAML renders as a literal block scalar (``|``).

    When used as a value in a dict passed to ``yaml.dump()``, the string
    is emitted with the ``|`` indicator so multi-line content (like
    pretty-printed JSON) is preserved verbatim.
    """


class _ScenarioDumper(yaml.SafeDumper):
    """YAML dumper that supports :class:`_LiteralStr` block scalars."""


_ScenarioDumper.add_representer(
    _LiteralStr,
    lambda dumper, data: dumper.represent_scalar(
        "tag:yaml.org,2002:str", data, style="|",
    ),
)


def _flatten_entry(entry: dict) -> tuple[str, dict]:
    """Extract method and flatten a URL-keyed endpoint entry.

    Removes ``method``, un-nests ``response`` fields, and returns
    ``(method, flat_dict)`` suitable for the addon.

    Entries with a ``patch`` key (instead of ``response``) are left
    as-is since the patch dict is consumed directly by the addon.
    """
    entry = dict(entry)
    method = entry.pop("method", "GET")
    if "response" in entry:
        response = entry.pop("response")
        entry.update(response)
    return method, entry


def _convert_url_endpoints(endpoints: dict) -> dict:
    """Convert URL-keyed endpoints to ``METHOD /path`` format for the addon.

    Exported scenarios use full URLs as keys with each value being a
    **list** of response definitions (each containing a ``method``
    field).  The addon expects ``METHOD /path`` keys.  This function
    detects the URL-keyed format and converts it.

    Supported input formats:
      - **List** (current): ``{url: [{method: GET, ...}, ...]}``
      - **Dict with rules** (legacy v2): ``{url: {rules: [...]}}``
      - **Dict** (legacy v2 single): ``{url: {method: GET, ...}}``
      - **Legacy** ``METHOD /path`` keys: passed through unchanged.
    """
    converted: dict[str, dict] = {}
    for key, ep in endpoints.items():
        if not key.startswith(("http://", "https://")):
            # Legacy format - keep as-is
            converted[key] = ep
            continue

        parsed = urlparse(key)
        path = parsed.path

        # Normalise to a list of response entries
        if isinstance(ep, list):
            entries = ep
        elif isinstance(ep, dict) and "rules" in ep:
            entries = ep["rules"]
        elif isinstance(ep, dict):
            entries = [ep]
        else:
            continue

        # Group entries by method → separate addon endpoints
        by_method: dict[str, list[dict]] = {}
        for entry in entries:
            method, flat = _flatten_entry(entry)
            by_method.setdefault(method, []).append(flat)

        for method, method_entries in by_method.items():
            new_key = f"{method} {path}"
            if len(method_entries) == 1:
                converted[new_key] = method_entries[0]
            elif any("match" in e for e in method_entries):
                # Different match conditions → conditional rules
                converted[new_key] = {"rules": method_entries}
            else:
                # Same method, no match conditions → sequential replay
                converted[new_key] = {"sequence": method_entries}

    return converted


def _write_captured_file(
    method: str, url_path: str, ext: str, data: bytes,
    endpoint: dict, files_dir: Path,
) -> str:
    """Write a captured response body to files_dir and set ``file:`` on endpoint.

    The file path preserves the URL structure under ``responses/{METHOD}/``,
    e.g. ``("GET", "/api/v1/status")`` → ``responses/GET/api/v1/status.json``.

    Returns the relative path for the client to download later.
    """
    clean = url_path.lstrip("/")
    # Sanitise characters that are unsafe in filenames but keep slashes
    clean = "".join(c if (c.isalnum() or c in "/-_.") else "_" for c in clean)
    clean = clean.strip("_")
    # Filter out path traversal segments
    clean = "/".join(p for p in clean.split("/") if p not in ("", ".", ".."))
    if not clean:
        clean = "root"
    clean = clean.removesuffix(ext)  # pragma: no cover
    rel = f"responses/{method}/{clean}{ext}"
    base = files_dir.resolve()
    dest = (files_dir / rel).resolve()
    if not dest.is_relative_to(base):
        raise ValueError(f"Unsafe export path generated from URL path: {url_path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    endpoint["file"] = rel
    return rel


def _flatten_query(query: dict) -> dict[str, str]:
    """Flatten a ``parse_qs`` query dict for use as ``match.query``.

    ``parse_qs`` returns ``{"key": ["val1", "val2"]}``. For match
    conditions, we want ``{"key": "val1"}`` (first value only) for
    single-value params, or keep the list for multi-value ones.
    Returns an empty dict if there are no query params.
    """
    if not query:
        return {}
    flat: dict[str, str] = {}
    for k, v in query.items():
        if isinstance(v, list):
            flat[k] = v[0] if len(v) == 1 else ", ".join(v)
        else:
            flat[k] = str(v)
    return flat


def _query_file_suffix(query: dict) -> str:
    """Build a filename-safe suffix from query parameters.

    Example: ``{"id": ["ch101"]}`` → ``"_id-ch101"``
             ``{"type": ["audio"], "fmt": ["mp3"]}`` → ``"_type-audio_fmt-mp3"``
    Returns an empty string if there are no query params.
    """
    if not query:
        return ""
    parts = []
    for k in sorted(query):
        v = query[k]
        val = v[0] if isinstance(v, list) and v else str(v)
        # Keep only filename-safe characters
        safe_val = "".join(c if c.isalnum() or c in "-." else "-" for c in str(val))
        safe_key = "".join(c if c.isalnum() or c in "-." else "-" for c in str(k))
        parts.append(f"{safe_key}-{safe_val}")
    return "_" + "_".join(parts)


class ListenConfig(BaseModel):
    """Proxy listener address configuration."""

    host: str = "127.0.0.1"
    port: int = 8080


class WebConfig(BaseModel):
    """mitmweb UI address configuration."""

    host: str = "127.0.0.1"
    port: int = 8081


class DirectoriesConfig(BaseModel):
    """Directory layout configuration.

    All subdirectories default to ``{data}/<name>`` when left empty.
    When ``data`` is not set explicitly, a per-user temp directory is used
    (``$TMPDIR/jumpstarter-mitmproxy-<user>/``).
    """

    data: str = ""
    conf: str = ""
    flows: str = ""
    addons: str = ""
    mocks: str = ""
    files: str = ""

    @model_validator(mode="after")
    def _resolve_defaults(self) -> DirectoriesConfig:
        if not self.data:
            import getpass
            import tempfile
            self.data = str(
                Path(tempfile.gettempdir()) / f"jumpstarter-mitmproxy-{getpass.getuser()}"
            )
        if not self.conf:
            self.conf = str(Path(self.data) / "conf")
        if not self.flows:
            self.flows = str(Path(self.data) / "flows")
        if not self.addons:
            self.addons = str(Path(self.data) / "addons")
        if not self.mocks:
            self.mocks = str(Path(self.data) / "mock-responses")
        if not self.files:
            self.files = str(Path(self.data) / "mock-files")
        return self

_CAPTURES_MAX_BYTES = 3_500_000  # trim threshold (gRPC limit = 4MB)

#: Fixed cap on a single spooled response body read, in bytes.
#:
#: ``get_response_body`` takes no size argument from the caller, so without a
#: cap a single oversized capture (e.g. a multi-hundred-MB firmware image
#: spooled to disk) would be read into memory whole and returned over gRPC,
#: which rejects it long after the read and the memory it took have already
#: cost something. 1 MiB matches the default budget ``export_captured_requests``
#: uses per entry.
_GET_RESPONSE_BODY_MAX_BYTES = 1_048_576


class _SizeLimitedCaptureBuffer(list):
    """List that tracks approximate serialized size and auto-trims oldest entries.

    Used as a drop-in replacement for MitmproxyDriver._captured_requests.
    All access is guarded by the driver's external _capture_lock.
    """

    def __init__(self, max_bytes: int = _CAPTURES_MAX_BYTES):
        super().__init__()
        self._max_bytes = max_bytes
        self._estimated_size = 0
        #: Cumulative number of entries ever discarded from the front of the
        #: buffer, via trimming or clearing. A watcher cannot track "how far
        #: it has read" as a plain index into this list: the list is mutated
        #: out from under it by both paths. Tracking the discard count instead
        #: lets positions stay absolute (how many entries have ever been
        #: appended) and monotonic, so they can be translated back into a
        #: live index with a single subtraction, regardless of how many
        #: trims or clears happened in between.
        self._discarded = 0

    def append(self, item):
        entry_size = len(json.dumps(item))
        super().append(item)
        self._estimated_size += entry_size
        if self._estimated_size > self._max_bytes:
            self._trim()

    def clear(self):
        # Count what's being thrown away before it's gone, so positions
        # recorded by a watcher before this clear remain resolvable
        # afterwards instead of referring to entries that no longer exist
        # with no way to tell how far off they are.
        self._discarded += len(self)
        super().clear()
        self._estimated_size = 0

    def _trim(self):
        trimmed = 0
        while self._estimated_size > self._max_bytes and trimmed < len(self) - 1:
            self._estimated_size -= len(json.dumps(self[trimmed]))
            trimmed += 1
        if trimmed:
            del self[:trimmed]
            self._discarded += trimmed
            logger.warning(
                "Capture buffer auto-trimmed: dropped %d oldest entries (%d remaining)",
                trimmed, len(self),
            )

    @property
    def total_appended(self) -> int:
        """Absolute count of entries ever appended, monotonic across trims/clears."""
        return self._discarded + len(self)

    def index_for_position(self, position: int) -> int:
        """Translate an absolute position into a live index into this buffer.

        Positions older than the oldest entry still held (because it was
        trimmed or cleared away) clamp to 0 rather than going negative, so a
        watcher that fell behind resumes from whatever is left instead of
        slicing with a negative start or waiting on a length the buffer can
        no longer reach.
        """
        return max(0, position - self._discarded)

@dataclass(kw_only=True)
class MitmproxyDriver(Driver):
    """Jumpstarter exporter driver for mitmproxy.

    Manages a mitmdump or mitmweb process on the exporter host, exposing
    proxy control, mock configuration, and traffic recording APIs to
    the Jumpstarter client.

    Configuration fields are automatically populated from the exporter
    YAML config under the ``config:`` key.

    Example exporter config::

        export:
          proxy:
            type: jumpstarter_driver_mitmproxy.driver.MitmproxyDriver
            config:
              listen:
                port: 8080
              web:
                port: 8081
              directories:
                data: /tmp/jumpstarter-mitmproxy-myuser  # optional, auto-generated if omitted
              ssl_insecure: true
              mock_scenario: happy-path        # directory with scenario.yaml
              # mock_scenario: happy-path.yaml  # or a raw YAML file
              mocks:
                GET /api/v1/health:
                  status: 200
                  body: {ok: true}
    """

    driver_type = "network"

    # ── Configuration (from exporter YAML) ──────────────────────

    listen: ListenConfig | dict = field(default_factory=dict)
    """Proxy listener address (host/port). See :class:`ListenConfig`."""

    web: WebConfig | dict = field(default_factory=dict)
    """mitmweb UI address (host/port). See :class:`WebConfig`."""

    directories: DirectoriesConfig | dict = field(default_factory=dict)
    """Directory layout. See :class:`DirectoriesConfig`."""

    ssl_insecure: bool = True
    """Skip upstream SSL certificate verification (useful for dev/test)."""

    mock_scenario: str = ""
    """Scenario to auto-load on startup.

    Accepts either a directory containing ``scenario.yaml`` or a direct
    path to a ``.yaml`` / ``.json`` file.  Relative paths are resolved
    against the mocks directory.
    """

    mocks: dict = field(default_factory=dict)
    """Inline mock endpoint definitions, loaded at startup."""

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()
        if not isinstance(self.listen, ListenConfig):
            self.listen = ListenConfig.model_validate(self.listen)
        if not isinstance(self.web, WebConfig):
            self.web = WebConfig.model_validate(self.web)
        if not isinstance(self.directories, DirectoriesConfig):
            self.directories = DirectoriesConfig.model_validate(self.directories)

    # ── Internal state (not from config) ────────────────────────

    _process: subprocess.Popen | None = field(
        default=None, init=False, repr=False
    )
    _mock_endpoints: dict = field(default_factory=dict, init=False)
    _state_store: dict = field(default_factory=dict, init=False)
    #: Weak-link emulation currently configured, empty when not shaping. Held
    #: here as well as on disk so ``get_shaping`` answers without reading a file
    #: the addon may be rewriting.
    _shaping: dict = field(default_factory=dict, init=False)
    #: Whether the addon actually installed this session can shape. The inline
    #: fallback addon cannot, and a caller has to be told rather than handed a
    #: config file nobody reads.
    #:
    #: Fail closed. ``start`` sets it either way — True when the bundled addon is
    #: copied, False when the fallback is generated — so the only state this
    #: default describes is "no session yet", where the honest answer is that
    #: nothing can shape. It used to default True, which made ``shape`` report
    #: success before any proxy existed. That is refused earlier now, on the
    #: session rather than on the addon, because "this session runs the fallback
    #: addon" is the wrong reason to give when there is no session at all.
    _shaping_available: bool = field(default=False, init=False)
    _current_mode: str = field(default="stopped", init=False)
    _web_ui_enabled: bool = field(default=False, init=False)
    _current_flow_file: str | None = field(default=None, init=False)

    # Capture infrastructure
    _capture_socket_path: str | None = field(
        default=None, init=False, repr=False
    )
    _capture_server_sock: socket.socket | None = field(
        default=None, init=False, repr=False
    )
    _capture_server_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _capture_reader_threads: list = field(
        default_factory=list, init=False, repr=False
    )
    _captured_requests: _SizeLimitedCaptureBuffer = field(default_factory=_SizeLimitedCaptureBuffer, init=False)
    _capture_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False
    )
    _capture_running: bool = field(default=False, init=False)
    _stderr_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _web_password: str = field(default_factory=lambda: secrets.token_urlsafe(16), init=False)

    @classmethod
    def client(cls) -> str:
        """Return the import path of the corresponding client class."""
        return "jumpstarter_driver_mitmproxy.client.MitmproxyClient"

    # ── Lifecycle ───────────────────────────────────────────────

    def close(self):
        """Clean up resources when the session ends.

        Called automatically by the Jumpstarter session context manager
        (e.g., when the shell exits). Ensures the mitmproxy subprocess
        and capture server are stopped so ports are released.
        """
        try:
            if self._process is not None and self._process.poll() is None:
                logger.info("Stopping mitmproxy on session teardown (PID %s)", self._process.pid)
                self.stop()
        finally:
            super().close()

    @export
    def start(self, mode: str = "mock", web_ui: bool = False,
              replay_file: str = "", port: int = 0) -> str:
        """Start the mitmproxy process.

        Args:
            mode: Operational mode. One of:
                - ``"mock"``: Intercept and mock configured endpoints
                - ``"passthrough"``: Transparent logging proxy
                - ``"record"``: Capture traffic to a flow file
                - ``"replay"``: Serve from a recorded flow file
            web_ui: If True, start mitmweb (browser UI) instead of
                mitmdump (headless CLI).
            replay_file: Path to a flow file (required for replay mode).
                Can be absolute or relative to ``flow_dir``.
            port: Override the listen port (0 uses the configured default).

        Returns:
            Status message with proxy and (optionally) web UI URLs.
        """
        if port:
            self.listen.port = port  # ty: ignore[invalid-assignment]
        if self._process is not None and self._process.poll() is None:
            return (
                f"Already running in '{self._current_mode}' mode "
                f"(PID {self._process.pid}). Stop first."
            )

        if mode not in ("mock", "passthrough", "record", "replay"):
            return (
                f"Unknown mode '{mode}'. "
                f"Use: mock, passthrough, record, replay"
            )

        if mode == "replay" and not replay_file:
            return "Error: replay_file is required for replay mode"

        # Ensure directories exist
        Path(self.directories.flows).mkdir(parents=True, exist_ok=True)  # ty: ignore[missing-union-attribute]
        Path(self.directories.mocks).mkdir(parents=True, exist_ok=True)  # ty: ignore[missing-union-attribute]

        # A new session starts unshaped. The config lives in a directory that
        # outlives the process — often a stable per-user path — so without this a
        # weak link configured before a restart came back with it, silently: the
        # addon reloads the file it finds, while every status view reports the
        # in-memory state, which is empty. Nobody would connect a slow proxy to a
        # shaping request made an hour earlier.
        #
        # Said out loud, because throwing away a request silently is how a test
        # ends up asserting against a link nobody is shaping.
        self._discard_shaping("start")

        # Start capture server (before addon generation so socket path is set)
        self._start_capture_server()

        cmd = self._build_base_cmd(web_ui)

        # Mode-specific flags
        error = self._apply_mode_flags(cmd, mode, replay_file)
        if error:
            return error

        # passthrough: no extra flags needed

        binary = cmd[0]
        binary_error = _verify_mitmproxy_binary(binary)
        if binary_error:
            return binary_error

        logger.info("Starting %s: %s", binary, " ".join(cmd))

        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        # Wait for startup by polling the listen port
        self._wait_for_port(self.listen.host, self.listen.port, timeout=10)  # ty: ignore[missing-union-attribute]

        startup_error = self._check_startup_failure(web_ui)
        if startup_error:
            return startup_error

        # Drain stderr in a background thread to prevent pipe buffer deadlock
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, daemon=True,
        )
        self._stderr_thread.start()

        self._current_mode = mode
        self._web_ui_enabled = web_ui

        return self._build_start_message(mode, web_ui)

    def _build_base_cmd(self, web_ui: bool) -> list[str]:
        """Build the base mitmproxy command with common flags."""
        binary = "mitmweb" if web_ui else "mitmdump"
        cmd = [
            binary,
            "--listen-host", self.listen.host,  # ty: ignore[missing-union-attribute]
            "--listen-port", str(self.listen.port),  # ty: ignore[missing-union-attribute]
            "--set", f"confdir={self.directories.conf}",  # ty: ignore[missing-union-attribute]
            "--quiet",
        ]

        if web_ui:
            cmd.extend([
                "--web-host", self.web.host,  # ty: ignore[missing-union-attribute]
                "--web-port", str(self.web.port),  # ty: ignore[missing-union-attribute]
                "--set", "web_open_browser=false",
                "--set", f"web_password={self._web_password}",
            ])

        if self.ssl_insecure:
            cmd.extend(["--set", "ssl_insecure=true"])

        return cmd

    def _apply_mode_flags(
        self, cmd: list[str], mode: str, replay_file: str,
    ) -> str | None:
        """Append mode-specific flags to cmd. Returns error string or None."""
        if mode == "mock":
            try:
                self._load_startup_mocks()
                self._write_mock_config()
            except Exception as e:  # pragma: no cover  # noqa: BLE001
                self._stop_capture_server()
                return f"Failed to initialize mock mode: {e}"

        elif mode == "record":
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            flow_file = str(
                Path(self.directories.flows) / f"capture_{timestamp}.bin"  # ty: ignore[missing-union-attribute]
            )
            cmd.extend(["-w", flow_file])
            self._current_flow_file = flow_file

        elif mode == "replay":
            replay_path = Path(replay_file)
            if not replay_path.is_absolute():
                replay_path = Path(self.directories.flows) / replay_path  # ty: ignore[missing-union-attribute]
            if not replay_path.exists():
                self._stop_capture_server()
                return f"Replay file not found: {replay_path}"
            cmd.extend([
                "--server-replay", str(replay_path),
                "--server-replay-nopop",
            ])

        # Always attach the bundled addon for capture event emission.
        # In mock mode it also serves mock responses; in other modes
        # it finds no matching endpoints and passes requests through
        # while still recording traffic via the response() hook.
        # Regenerate every session so the capture socket path is current.
        addon_path = Path(self.directories.addons) / "mock_addon.py"  # ty: ignore[missing-union-attribute]
        self._generate_default_addon(addon_path)
        cmd.extend(["-s", str(addon_path)])

        return None

    def _build_start_message(self, mode: str, web_ui: bool) -> str:
        """Build the status message after successful startup."""
        msg = (
            f"Started in '{mode}' mode on "
            f"{self.listen.host}:{self.listen.port} "  # ty: ignore[missing-union-attribute]
            f"(PID {self._process.pid})"  # ty: ignore[missing-union-attribute]
        )

        if web_ui:
            msg += (
                f" | Web UI: http://{self.web.host}:{self.web.port}"  # ty: ignore[missing-union-attribute]
                f"/?token={self._web_password}"
            )

        if mode == "record" and self._current_flow_file:
            msg += f" | Recording to: {self._current_flow_file}"

        return msg

    def _check_startup_failure(self, web_ui: bool) -> str | None:
        """Check if the mitmproxy process exited during startup.

        Returns an error message if the process failed, or None on success.
        """
        if self._process.poll() is None:  # ty: ignore[missing-union-attribute]
            return None

        exit_code = self._process.returncode  # ty: ignore[missing-union-attribute]
        stderr = self._process.stderr.read().decode() if self._process.stderr else ""  # ty: ignore[missing-union-attribute]
        self._process = None
        self._stop_capture_server()
        port_hint = ""
        if self._is_port_in_use(self.listen.host, self.listen.port):  # ty: ignore[missing-union-attribute]
            port_hint = (
                f" (port {self.listen.port} is already in use"  # ty: ignore[missing-union-attribute]
                " - is another mitmproxy instance running?)"
            )
        elif web_ui and self._is_port_in_use(self.web.host, self.web.port):  # ty: ignore[missing-union-attribute]
            port_hint = (
                f" (web UI port {self.web.port} is already in use"  # ty: ignore[missing-union-attribute]
                " - is another mitmproxy instance running?)"
            )
        logger.error(
            "mitmproxy exited during startup (exit code %s)%s: %s",
            exit_code, port_hint, stderr.strip(),
        )
        return f"Failed to start{port_hint}: {stderr[:500]}"

    @staticmethod
    def _is_port_in_use(host: str, port: int) -> bool:
        """Check whether a TCP port is already bound."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                s.bind((host, port))
            return False
        except OSError:
            return True

    @staticmethod
    def _wait_for_port(host: str, port: int, timeout: float = 10) -> bool:
        """Poll until a TCP port is accepting connections or timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(1)
                    s.connect((host, port))
                return True
            except OSError:
                time.sleep(0.2)
        return False

    def _drain_stderr(self):
        """Read and discard stderr from the mitmproxy process.

        Runs in a daemon thread to prevent the pipe buffer from filling
        up, which would block (deadlock) the subprocess.
        """
        proc = self._process
        if proc is None or proc.stderr is None:
            return
        try:
            for _line in proc.stderr:
                pass  # discard; prevents pipe buffer from filling
        except (OSError, ValueError):
            pass  # pipe closed or process terminated

    @export
    def stop(self) -> str:
        """Stop the running mitmproxy process.

        Sends SIGINT for a graceful shutdown, then SIGTERM if needed.

        Returns:
            Status message.
        """
        if self._process is None or self._process.poll() is not None:
            self._process = None
            self._current_mode = "stopped"
            self._web_ui_enabled = False
            self._discard_shaping("stop")
            return "Not running"

        pid = self._process.pid

        # Graceful shutdown via SIGINT (flushes flow files)
        self._process.send_signal(signal.SIGINT)
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("Graceful shutdown timed out, sending SIGTERM")
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.error("SIGTERM timed out, sending SIGKILL")
                self._process.kill()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.warning("Process did not exit after SIGKILL (PID %s)", self._process.pid)

        prev_mode = self._current_mode
        flow_file = self._current_flow_file

        # Join the stderr drain thread now that the process has exited
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=5)
            self._stderr_thread = None

        self._process = None
        self._current_mode = "stopped"
        self._web_ui_enabled = False
        self._current_flow_file = None

        # Shaping belongs to a session, not to this object. Without this the
        # driver kept reporting a weak link after the proxy that applied it was
        # gone — and the next ``start`` would delete the file anyway, so the
        # report was of something that had already stopped being true.
        self._discard_shaping("stop")

        # Stop capture server (do NOT clear _captured_requests - tests may
        # read captures after stop)
        self._stop_capture_server()

        # Clean spool directories so temp files don't accumulate across
        # stop/start cycles.  The directories themselves are recreated by
        # _start_capture_server / export_captured_scenario on next start.
        self._clean_spool_dirs()

        msg = f"Stopped (was '{prev_mode}' mode, PID {pid})"
        if prev_mode == "record" and flow_file:
            msg += f" | Flow saved to: {flow_file}"

        return msg

    @export
    def restart(self, mode: str = "", web_ui: bool = False,
                replay_file: str = "", port: int = 0) -> str:
        """Stop and restart with the given (or previous) configuration.

        If mode is empty, restarts with the same mode as before.

        Returns:
            Status message from start().
        """
        restart_mode = mode if mode else self._current_mode
        restart_web = web_ui or self._web_ui_enabled

        if restart_mode == "stopped":
            restart_mode = "mock"

        self.stop()
        time.sleep(1)
        return self.start(restart_mode, restart_web, replay_file, port)

    # ── Status ──────────────────────────────────────────────────

    @export
    def status(self) -> str:
        """Get the current status of the proxy.

        Returns:
            JSON string with status details.
        """
        running = (
            self._process is not None
            and self._process.poll() is None
        )
        info = {
            "running": running,
            "mode": self._current_mode,
            "pid": self._process.pid if running else None,
            "proxy_address": (
                f"{self.listen.host}:{self.listen.port}"  # ty: ignore[missing-union-attribute]
                if running else None
            ),
            "web_ui_enabled": self._web_ui_enabled,
            "web_ui_address": (
                f"http://{self.web.host}:{self.web.port}"  # ty: ignore[missing-union-attribute]
                f"/?token={self._web_password}"
                if running and self._web_ui_enabled else None
            ),
            "mock_count": len(self._mock_endpoints),
            "flow_file": self._current_flow_file,
        }
        return json.dumps(info)

    @export
    def is_running(self) -> bool:
        """Check if the mitmproxy process is alive.

        Returns:
            True if the process is running.
        """
        return (
            self._process is not None
            and self._process.poll() is None
        )

    @exportstream
    @asynccontextmanager
    async def connect_web(self):
        """Stream a TCP connection to the mitmweb UI."""
        from anyio import connect_tcp

        async with await connect_tcp(
            remote_host=self.web.host,  # ty: ignore[missing-union-attribute]
            remote_port=self.web.port,  # ty: ignore[missing-union-attribute]
        ) as stream:
            yield stream

    # ── Mock management ─────────────────────────────────────────

    @export
    def set_mock(self, method: str, path: str, status: int,
                 body: str,
                 content_type: str = "application/json",
                 headers: str = "{}") -> str:
        """Add or update a mock endpoint.

        The addon script reads mock definitions from a JSON file on
        disk. This method updates that file and, if the proxy is
        running in mock mode, the addon will pick up changes on the
        next request (it watches the file modification time).

        Args:
            method: HTTP method (GET, POST, PUT, DELETE, etc.)
            path: URL path to match (e.g., "/api/v1/status").
                Append ``*`` for prefix matching.
            status: HTTP status code to return.
            body: Response body as a JSON string.
            content_type: Response Content-Type header.
            headers: Additional response headers as a JSON string.

        Returns:
            Confirmation message.
        """
        key = f"{method.upper()} {path}"
        try:
            parsed_body = json.loads(body) if body else {}
        except json.JSONDecodeError as e:
            return f"Invalid body JSON: {e}"
        try:
            parsed_headers = json.loads(headers) if headers else {}
        except json.JSONDecodeError as e:
            return f"Invalid headers JSON: {e}"
        self._mock_endpoints[key] = {
            "status": int(status),
            "body": parsed_body,
            "content_type": content_type,
            "headers": parsed_headers,
        }
        self._write_mock_config()
        return f"Mock set: {key} → {int(status)}"

    @export
    def remove_mock(self, method: str, path: str) -> str:
        """Remove a mock endpoint.

        Args:
            method: HTTP method.
            path: URL path.

        Returns:
            Confirmation or not-found message.
        """
        key = f"{method.upper()} {path}"
        if key in self._mock_endpoints:
            del self._mock_endpoints[key]
            self._write_mock_config()
            return f"Removed mock: {key}"
        return f"Mock not found: {key}"

    @export
    def shape(
        self,
        rate_kbit: int = 0,
        latency_ms: float = 0.0,
        jitter_ms: float = 0.0,
        drop_pct: float = 0.0,
    ) -> str:
        """Emulate a slow or unreliable link for traffic through this proxy.

        A proxy is often the only place in a test rig that can add real delay:
        the device under test may have no kernel support for it at all. Applies
        to every flow, in both directions, and takes effect on the running
        process - the addon reloads this on change, so there is no restart.

        What each value means at this layer, because the layer matters:

        * ``rate_kbit`` paces bodies at that many kilobits per second, each
          direction independently. A real rate, so it does not drift with the
          latency of the link underneath.
        * ``latency_ms`` is added once per flow before the request goes upstream,
          which is what a browser's developer tools mean by added latency.
        * ``jitter_ms`` spreads that delay by plus or minus this much.
        * ``drop_pct`` fails whole flows. A proxy sees requests rather than
          packets, so "loss" here honestly means a request that fails, and the
          client sees a connection error rather than a synthetic 5xx.

        All zero is the same as :meth:`clear_shaping`. Pass only what you mean:
        omitted values do not shape.

        Args:
            rate_kbit: Kilobits per second, or 0 for unpaced.
            latency_ms: Delay added per flow, in milliseconds.
            jitter_ms: Spread of that delay, in milliseconds.
            drop_pct: Percentage of flows to fail, 0-100.

        Returns:
            A JSON object: ``{"ok": true, "applied": {...}}`` on success, or
            ``{"ok": false, "error": "...", "reason": "..."}`` when the request was
            refused, ``reason`` being one of ``invalid``, ``unavailable`` or
            ``write_failed``.

            Structured rather than prose, and deliberately so. A caller cannot
            reliably tell "applied" from "refused" by reading a sentence: the
            first version of this returned messages starting with ``Invalid`` for
            bad values, a consumer keyed off that prefix, and the moment a second
            kind of refusal appeared - a session whose addon cannot shape - the
            consumer read it as success and reported a cap that did not exist.
            ``get_shaping`` already answers in JSON; this matches it.
        """
        refusal = self._refuse_bad_shaping(
            rate_kbit, latency_ms, jitter_ms, drop_pct,
        )
        if refusal:
            return refusal

        if self._process is None or self._process.poll() is not None:
            # Shaping belongs to a live session: the addon reads the config when
            # it runs, and ``start`` clears whatever it finds. Accepting this
            # before the proxy exists returned ok, wrote a file, and then had it
            # deleted by the next ``start`` — a request answered with success and
            # carried out by nobody.
            return self._shaping_error(
                "Shaping needs a running proxy: it is a property of a session, "
                "and starting one clears any shaping it finds. Start the proxy, "
                "then ask for the weak link",
                reason="unavailable",
            )
        if not self._shaping_available:
            return self._shaping_error(
                "Shaping unavailable: this session is running the fallback "
                "addon, which carries no shaper. Reinstall the package so "
                "bundled_addon.py is present, then restart the proxy",
                reason="unavailable",
            )
        wanted = {
            "rate_kbit": int(rate_kbit),
            "latency_ms": float(latency_ms),
            "jitter_ms": float(jitter_ms),
            "drop_pct": float(drop_pct),
        }
        if not any(wanted.values()):
            # All zero means the same as clearing, but it is still an answer to
            # ``shape``: the reply carries ``applied`` like every other one, so a
            # caller reading that key does not have to special-case this path.
            cleared = json.loads(self.clear_shaping())
            return json.dumps(
                {"ok": True, "applied": {}, "cleared": cleared["cleared"]},
            )
        try:
            self._write_shaping(wanted)
        except OSError as exc:
            # Refused, and NOT remembered. The addon shapes from the file, so a
            # driver that recorded a config it failed to write would report a weak
            # link that nothing is applying — and ``get_shaping`` is what a test
            # asserts on.
            return self._shaping_error(
                f"Could not write the shaping config: {exc}",
                reason="write_failed",
            )
        self._shaping = wanted
        return json.dumps({"ok": True, "applied": dict(wanted)})

    @export
    def clear_shaping(self) -> str:
        """Stop emulating a weak link. Idempotent.

        Removes the config file rather than writing zeros into it, so a proxy
        that nobody asked to shape has nothing to read and nothing to reload.

        Returns:
            A JSON object: ``{"ok": true, "cleared": bool}``. Same shape as
            :meth:`shape` so one consumer can read both without special cases.
        """
        self._shaping = {}
        path = Path(self.directories.mocks) / SHAPING_CONFIG_NAME  # ty: ignore[missing-union-attribute]
        was_present = path.exists()
        path.unlink(missing_ok=True)
        return json.dumps({"ok": True, "cleared": was_present})

    def _discard_shaping(self, when: str) -> None:
        """Clear shaping and say so when there was something to clear.

        Both ends of a session throw shaping away - ``stop`` because it belongs to
        the session that is ending, ``start`` because a new one begins unshaped -
        and both have to be audible. Saying it in only one of them moved the
        silence rather than removing it: in the ordinary ``start`` -> ``shape`` ->
        ``stop`` -> ``start`` sequence the file is already gone by the time the
        second ``start`` looks, so a warning only there could never fire.

        Args:
            when: Which end of the session is discarding, for the message.
        """
        if json.loads(self.clear_shaping())["cleared"]:
            logger.warning(
                "Discarded the shaping config at %s: shaping belongs to one "
                "proxy session, so ask for it again once the proxy is running",
                when,
            )

    @staticmethod
    def _refuse_bad_shaping(
        rate_kbit: float, latency_ms: float, jitter_ms: float, drop_pct: float,
    ) -> str | None:
        """The reason a request cannot be honored, or ``None`` if it can.

        Extracted so :meth:`shape` reads as what it does rather than as a wall of
        range checks - the checks are the majority of it, and the ORDER matters
        enough to be seen in one place.
        """
        knobs = (
            ("rate_kbit", rate_kbit), ("latency_ms", latency_ms),
            ("jitter_ms", jitter_ms), ("drop_pct", drop_pct),
        )
        for name, value in knobs:
            # First, because NaN makes every comparison below it False: it slipped
            # past every range check and was written out as a bare ``NaN``, which
            # is not JSON a strict reader will take — and the addon would have
            # paced traffic by it. Infinity passed the same way wherever there was
            # no upper bound.
            if not math.isfinite(value):
                return MitmproxyDriver._shaping_error(
                    f"Invalid {name}: {value} is not a finite number",
                )
        for name, value in knobs:
            if value < 0:
                return MitmproxyDriver._shaping_error(
                    f"Invalid {name}: {value} (must not be negative)",
                )
        if drop_pct > 100:
            return MitmproxyDriver._shaping_error(
                f"Invalid drop_pct: {drop_pct} (must be 0-100)",
            )
        for name, value in (
            ("latency_ms", latency_ms), ("jitter_ms", jitter_ms),
        ):
            if value > MAX_DELAY_MS:
                return MitmproxyDriver._shaping_error(
                    f"Invalid {name}: {value} exceeds the {MAX_DELAY_MS} ms "
                    f"ceiling — that is a hang, not a weak link",
                )
        if jitter_ms > latency_ms:
            # Unconditionally, including when no latency was asked for at all.
            # A spread wider than the delay reaches below zero and is clamped
            # there, quietly turning the requested average into something lower.
            # Exempting ``latency_ms == 0`` would accept a jitter-only request
            # whose average delay silently ends up lower than the one asked for.
            return MitmproxyDriver._shaping_error(
                f"Invalid jitter_ms: {jitter_ms} exceeds latency_ms "
                f"{latency_ms}, so the delay would clamp at zero",
            )
        return None

    @staticmethod
    def _shaping_error(message: str, reason: str = "invalid") -> str:
        """A refusal in the same shape as an acceptance.

        ``reason`` is the machine-readable half: ``invalid`` for a value out of
        range, ``unavailable`` when this session cannot shape, ``write_failed``
        when the config could not be written. Callers branch on it, never on the
        wording of ``error``.
        """
        return json.dumps({"ok": False, "error": message, "reason": reason})

    @export
    def get_shaping(self) -> str:
        """Report the shaping this driver has configured.

        Returns:
            JSON object, empty when nothing is being shaped.
        """
        return json.dumps(self._shaping or {})

    @export
    def clear_mocks(self) -> str:
        """Remove all mock endpoint definitions.

        Returns:
            Confirmation message.
        """
        count = len(self._mock_endpoints)
        self._mock_endpoints.clear()
        self._write_mock_config()
        return f"Cleared {count} mock(s)"

    @export
    def list_mocks(self) -> str:
        """List all currently configured mock endpoints.

        Returns:
            JSON string with all mock definitions.
        """
        return json.dumps(self._mock_endpoints, indent=2)

    @export
    def set_mock_file(self, method: str, path: str,
                      file_path: str,
                      content_type: str = "",
                      status: int = 200,
                      headers: str = "{}") -> str:
        """Mock an endpoint to serve a file from disk.

        The file path is relative to the files directory
        (default: ``{data}/mock-files/``).

        Args:
            method: HTTP method (GET, POST, etc.)
            path: URL path to match.
            file_path: Path to file, relative to files_dir.
            content_type: Response Content-Type. Auto-detected from
                extension if empty.
            status: HTTP status code.
            headers: Additional response headers as JSON string.

        Returns:
            Confirmation message.

        Example::

            proxy.set_mock_file(
                "GET", "/api/v1/downloads/firmware.bin",
                "firmware/test.bin",
                content_type="application/octet-stream",
            )
        """
        import mimetypes as _mt

        if not content_type:
            guessed, _ = _mt.guess_type(file_path)
            content_type = guessed or "application/octet-stream"

        key = f"{method.upper()} {path}"
        endpoint: dict = {
            "status": int(status),
            "file": file_path,
            "content_type": content_type,
        }
        extra_headers = json.loads(headers) if headers else {}
        if extra_headers:
            endpoint["headers"] = extra_headers

        self._mock_endpoints[key] = endpoint
        self._write_mock_config()
        return f"File mock set: {key} → {file_path} ({content_type})"

    @export
    def set_mock_patch(self, method: str, path: str,
                       patches_json: str,
                       headers: str = "{}") -> str:
        """Mock an endpoint in patch mode (passthrough + field overwrite).

        The request passes through to the real server. When the response
        comes back, the specified fields are deep-merged into the JSON
        body before delivery to the DUT.

        Args:
            method: HTTP method (GET, POST, etc.). Use ``*`` to match
                any method (wildcard).
            path: URL path to match.
            patches_json: JSON string of the patch dict to deep-merge
                into the response body.
            headers: JSON string of extra response headers to inject.

        Returns:
            Confirmation message.
        """
        try:
            patches = json.loads(patches_json)
        except json.JSONDecodeError:
            return "Invalid JSON for patches"
        if not isinstance(patches, dict):
            return "Patches must be a JSON object"

        key = f"{method.upper()} {path}"
        ep: dict = {"patch": patches}
        extra_headers = json.loads(headers) if headers else {}
        if extra_headers:
            ep["headers"] = extra_headers
        self._mock_endpoints[key] = ep
        self._write_mock_config()
        return f"Patch mock set: {key}"

    @export
    def set_mock_with_latency(self, method: str, path: str,
                              status: int, body: str,
                              latency_ms: int,
                              content_type: str = "application/json") -> str:
        """Mock an endpoint with simulated network latency.

        Args:
            method: HTTP method.
            path: URL path.
            status: HTTP status code.
            body: Response body as JSON string.
            latency_ms: Delay in milliseconds before responding.
            content_type: Response Content-Type.

        Returns:
            Confirmation message.
        """
        key = f"{method.upper()} {path}"
        self._mock_endpoints[key] = {
            "status": int(status),
            "body": json.loads(body) if body else {},
            "content_type": content_type,
            "latency_ms": int(latency_ms),
        }
        self._write_mock_config()
        return f"Mock set: {key} → {int(status)} (+{int(latency_ms)}ms)"

    @export
    def set_mock_sequence(self, method: str, path: str,
                          sequence_json: str) -> str:
        """Mock an endpoint with a stateful response sequence.

        Each call to the endpoint advances through the sequence.
        Entries with ``"repeat": N`` are returned N times before
        advancing. The last entry repeats indefinitely.

        Args:
            method: HTTP method.
            path: URL path.
            sequence_json: JSON array of response steps, e.g.::

                [
                    {"status": 200, "body": {"ok": true}, "repeat": 3},
                    {"status": 503, "body": {"error": "down"}, "repeat": 1},
                    {"status": 200, "body": {"ok": true}}
                ]

        Returns:
            Confirmation message.
        """
        key = f"{method.upper()} {path}"
        try:
            sequence = json.loads(sequence_json)
        except json.JSONDecodeError as e:
            return f"Invalid JSON: {e}"

        if not isinstance(sequence, list) or len(sequence) == 0:
            return "Sequence must be a non-empty JSON array"

        self._mock_endpoints[key] = {"sequence": sequence}
        self._write_mock_config()
        return (
            f"Sequence mock set: {key} → "
            f"{len(sequence)} step(s)"
        )

    @export
    def set_mock_template(self, method: str, path: str,
                          template_json: str,
                          status: int = 200) -> str:
        """Mock an endpoint with a dynamic body template.

        Template expressions are evaluated per-request::

            {{now_iso}}               → ISO 8601 timestamp
            {{random_int(10, 99)}}    → random integer
            {{random_choice(a, b)}}   → random selection
            {{uuid}}                  → UUID v4
            {{counter(name)}}         → auto-incrementing counter
            {{request_path}}          → matched URL path

        Args:
            method: HTTP method.
            path: URL path.
            template_json: JSON object with template expressions.
            status: HTTP status code.

        Returns:
            Confirmation message.
        """
        key = f"{method.upper()} {path}"
        try:
            template = json.loads(template_json)
        except json.JSONDecodeError as e:
            return f"Invalid JSON: {e}"

        self._mock_endpoints[key] = {
            "status": int(status),
            "body_template": template,
        }
        self._write_mock_config()
        return f"Template mock set: {key} → {int(status)}"

    @export
    def set_mock_addon(self, method: str, path: str,
                       addon_name: str,
                       addon_config_json: str = "{}") -> str:
        """Delegate an endpoint to a custom addon script.

        The addon script must exist in the addons directory as
        ``{addon_name}.py`` and contain a ``Handler`` class with
        a ``handle(flow, config) -> bool`` method.

        Args:
            method: HTTP method (use "WEBSOCKET" for WebSocket).
            path: URL path (wildcards supported).
            addon_name: Name of the addon (filename without .py).
            addon_config_json: JSON config passed to the handler.

        Returns:
            Confirmation message.
        """
        key = f"{method.upper()} {path}"
        try:
            addon_config = json.loads(addon_config_json)
        except json.JSONDecodeError as e:
            return f"Invalid JSON: {e}"

        endpoint: dict = {"addon": addon_name}
        if addon_config:
            endpoint["addon_config"] = addon_config

        self._mock_endpoints[key] = endpoint
        self._write_mock_config()
        return f"Addon mock set: {key} → {addon_name}"

    @export
    def set_mock_conditional(self, method: str, path: str,
                             rules_json: str) -> str:
        """Mock an endpoint with conditional response rules.

        Rules are evaluated in order; the first rule whose ``match``
        conditions are satisfied wins. A rule with no ``match`` key
        acts as a default fallback.

        Args:
            method: HTTP method (GET, POST, etc.)
            path: URL path to match.
            rules_json: JSON array of rule objects, each containing
                optional ``match`` conditions and response fields
                (``status``, ``body``, ``body_template``, ``headers``,
                ``content_type``, ``latency_ms``, ``sequence``).

        Returns:
            Confirmation message.

        Example rules_json::

            [
                {
                    "match": {"body_json": {"username": "admin"}},
                    "status": 200,
                    "body": {"token": "abc"}
                },
                {
                    "status": 401,
                    "body": {"error": "unauthorized"}
                }
            ]
        """
        key = f"{method.upper()} {path}"
        try:
            rules = json.loads(rules_json)
        except json.JSONDecodeError as e:
            return f"Invalid JSON: {e}"

        if not isinstance(rules, list) or len(rules) == 0:
            return "Rules must be a non-empty JSON array"

        self._mock_endpoints[key] = {"rules": rules}
        self._write_mock_config()
        return (
            f"Conditional mock set: {key} → "
            f"{len(rules)} rule(s)"
        )

    # ── State store ────────────────────────────────────────────

    @export
    def set_state(self, key: str, value_json: str) -> str:
        """Set a key in the shared state store.

        The value is stored as a decoded JSON value (any type: str,
        int, dict, list, bool, null). The state is written to
        ``state.json`` alongside ``endpoints.json`` so the addon
        can hot-reload it.

        Args:
            key: State key name.
            value_json: JSON-encoded value.

        Returns:
            Confirmation message.
        """
        try:
            value = json.loads(value_json)
        except json.JSONDecodeError as e:
            return f"Invalid JSON: {e}"
        self._state_store[key] = value
        self._write_state()
        return f"State set: {key}"

    @export
    def get_state(self, key: str) -> str:
        """Get a value from the shared state store.

        Args:
            key: State key name.

        Returns:
            JSON-encoded value, or ``"null"`` if not found.
        """
        return json.dumps(self._state_store.get(key))

    @export
    def clear_state(self) -> str:
        """Clear all keys from the shared state store.

        Returns:
            Confirmation message.
        """
        count = len(self._state_store)
        self._state_store.clear()
        self._write_state()
        return f"Cleared {count} state key(s)"

    @export
    def get_all_state(self) -> str:
        """Get the entire shared state store.

        Returns:
            JSON-encoded dict of all state key-value pairs.
        """
        return json.dumps(self._state_store)

    @export
    def list_addons(self) -> str:
        """List available addon scripts in the addons directory.

        Returns:
            JSON array of addon names (without .py extension).
        """
        addon_path = Path(self.directories.addons)  # ty: ignore[missing-union-attribute]
        if not addon_path.exists():
            return json.dumps([])

        addons = [
            f.stem for f in sorted(addon_path.glob("*.py"))
            if not f.name.startswith("_")
        ]
        return json.dumps(addons)

    def _resolve_scenario_path(self, scenario_file: str) -> Path | str:
        """Resolve a scenario file path, returning Path or error string."""
        path = Path(scenario_file)
        if not path.is_absolute():
            path = Path(self.directories.mocks) / path  # ty: ignore[missing-union-attribute]
        if path.is_dir():
            path = path / "scenario.yaml"
        mocks_base = Path(self.directories.mocks).resolve()  # ty: ignore[missing-union-attribute]
        resolved = path.resolve()
        if not resolved.is_relative_to(mocks_base):
            return f"Invalid scenario path: must be within {self.directories.mocks}"  # ty: ignore[missing-union-attribute]
        if not resolved.exists():
            return f"Scenario file not found: {path}"
        return resolved

    @staticmethod
    def _extract_endpoints(raw: dict) -> dict | str:
        """Extract endpoints from a parsed scenario dict.

        Returns endpoints dict or error string.
        """
        if not isinstance(raw, dict):
            return "Invalid scenario: expected a JSON/YAML object"
        if "endpoints" in raw:
            endpoints = raw["endpoints"]
        elif "mocks" in raw:
            endpoints = raw["mocks"]
        else:
            endpoints = raw
        if not isinstance(endpoints, dict):
            return "Invalid scenario: expected an object of endpoints"
        return endpoints

    @export
    def load_mock_scenario(self, scenario_file: str) -> str:
        """Load a complete mock scenario from a JSON or YAML file.

        Replaces all current mocks with the contents of the file.
        Files with ``.yaml`` or ``.yml`` extensions are parsed as YAML;
        all other extensions are parsed as JSON.

        Args:
            scenario_file: Filename (relative to mock_dir) or absolute
                path to a mock definitions file (.json, .yaml, .yml).

        Returns:
            Status message with count of loaded endpoints.
        """
        result = self._resolve_scenario_path(scenario_file)
        if isinstance(result, str):
            return result
        resolved = result

        try:
            with open(resolved) as f:
                if resolved.suffix in (".yaml", ".yml"):
                    raw = yaml.safe_load(f)
                else:
                    raw = json.load(f)
        except (json.JSONDecodeError, yaml.YAMLError, OSError) as e:
            return f"Failed to load scenario: {e}"

        endpoints = self._extract_endpoints(raw)
        if isinstance(endpoints, str):
            return endpoints

        # Convert URL-keyed endpoints to METHOD /path format
        self._mock_endpoints = _convert_url_endpoints(endpoints)

        self._write_mock_config()
        return (
            f"Loaded {len(self._mock_endpoints)} endpoint(s) "
            f"from {resolved.name}"
        )

    @export
    def load_mock_scenario_content(self, filename: str, content: str) -> str:
        """Load a mock scenario from raw file content.

        Used by the client CLI to upload a local scenario file to the
        exporter. The content is parsed according to the file extension
        and applied the same way as :meth:`load_mock_scenario`.

        Args:
            filename: Original filename (used to determine YAML vs JSON
                parsing from the extension).
            content: Raw file content as a string.

        Returns:
            Status message with count of loaded endpoints.
        """
        try:
            if filename.endswith((".yaml", ".yml")):
                raw = yaml.safe_load(content)
            else:
                raw = json.loads(content)
        except (json.JSONDecodeError, yaml.YAMLError) as e:
            return f"Failed to parse scenario: {e}"

        endpoints = self._extract_endpoints(raw)
        if isinstance(endpoints, str):
            return endpoints

        # Convert URL-keyed endpoints to METHOD /path format
        self._mock_endpoints = _convert_url_endpoints(endpoints)

        self._write_mock_config()
        return (
            f"Loaded {len(self._mock_endpoints)} endpoint(s) "
            f"from {filename}"
        )

    # ── Flow file management ────────────────────────────────────

    @export
    def list_flow_files(self) -> str:
        """List recorded flow files in the flow directory.

        Returns:
            JSON array of flow file info (name, size, modified time).
        """
        flow_path = Path(self.directories.flows)  # ty: ignore[missing-union-attribute]
        if not flow_path.is_dir():
            return json.dumps([])
        files = []
        for f in sorted(flow_path.glob("*.bin")):
            stat = f.stat()
            files.append({
                "name": f.name,
                "path": str(f),
                "size_bytes": stat.st_size,
                "modified": time.strftime(
                    "%Y-%m-%dT%H:%M:%S",
                    time.localtime(stat.st_mtime),
                ),
            })
        return json.dumps(files, indent=2)

    @export
    async def get_flow_file(self, name: str) -> AsyncGenerator[str, None]:
        """Stream a recorded flow file from the exporter in chunks.

        Yields base64-encoded chunks so large files transfer without
        hitting the gRPC message size limit.

        Args:
            name: Filename as returned by :meth:`list_flow_files`
                (e.g. ``capture_20260101.bin``).

        Yields:
            Base64-encoded chunks of file content.

        Raises:
            ValueError: If ``name`` contains path traversal sequences.
            FileNotFoundError: If the flow file does not exist.
        """
        flow_path = Path(self.directories.flows)  # ty: ignore[missing-union-attribute]
        src = (flow_path / name).resolve()
        # Guard against path traversal
        if not src.is_relative_to(flow_path.resolve()):
            raise ValueError(f"Invalid flow file name: {name!r}")
        if not src.exists():
            raise FileNotFoundError(f"Flow file not found: {name}")
        chunk_size = 2 * 1024 * 1024
        with open(src, "rb") as f:  # pragma: no cover  # noqa: ASYNC230
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                yield base64.b64encode(chunk).decode("ascii")

    # ── CA certificate access ───────────────────────────────────

    @export
    def get_ca_cert_path(self) -> str:
        """Get the path to the mitmproxy CA certificate (PEM).

        This certificate must be installed on the DUT for HTTPS
        interception to work without certificate errors.

        Returns:
            Absolute path to the CA certificate file.
        """
        cert_path = Path(self.directories.conf) / "mitmproxy-ca-cert.pem"  # ty: ignore[missing-union-attribute]
        if cert_path.exists():
            return str(cert_path)
        return f"CA cert not found at {cert_path}. Start proxy once to generate."

    @export
    def get_ca_cert(self) -> str:
        """Read and return the mitmproxy CA certificate (PEM).

        Returns:
            The PEM-encoded CA certificate contents, or an error
            message starting with ``"Error:"`` if not found.
        """
        cert_path = Path(self.directories.conf) / "mitmproxy-ca-cert.pem"  # ty: ignore[missing-union-attribute]
        if not cert_path.exists():
            return (
                f"Error: CA cert not found at {cert_path}. "
                f"Start proxy once to generate."
            )
        return cert_path.read_text()

    # ── Capture management ────────────────────────────────────

    @export
    def get_captured_requests(self) -> str:
        """Return all captured requests as a JSON array.

        Returns:
            JSON string of captured request records.
        """
        with self._capture_lock:
            return json.dumps(self._captured_requests)

    @export
    async def watch_captured_requests(self) -> AsyncGenerator[str, None]:
        """Stream captured requests as they arrive.

        First yields all existing captured requests as individual JSON
        events, then polls for new entries every 0.3s and yields them
        as they appear. Runs until the client disconnects.

        Yields:
            JSON string of each capture event.
        """
        with self._capture_lock:
            # An absolute position (how many entries have ever been
            # appended), not a plain list index: trimming and clearing both
            # mutate the buffer out from under this generator between polls,
            # so a bare length would either wait on a count the buffer can
            # no longer reach or re-yield entries that shifted toward index 0.
            last_position = self._captured_requests.total_appended
            for req in self._captured_requests:
                yield json.dumps(req)

        while True:
            await anyio.sleep(0.3)
            with self._capture_lock:
                new_position = self._captured_requests.total_appended
                if new_position > last_position:
                    start = self._captured_requests.index_for_position(last_position)
                    for req in self._captured_requests[start:]:
                        yield json.dumps(req)
                    last_position = new_position

    @export
    def clear_captured_requests(self) -> str:
        """Clear all captured requests.

        Returns:
            Message with the number of cleared requests.
        """
        with self._capture_lock:
            count = len(self._captured_requests)
            self._captured_requests.clear()
        return f"Cleared {count} captured request(s)"

    @export
    def export_captured_scenario(self, filter_pattern: str = "",
                                 exclude_mocked: bool = False) -> str:
        """Export captured requests as a v2 scenario.

        Deduplicates by ``METHOD /path`` (last response wins, query
        strings stripped). JSON response bodies are included as native
        YAML mappings. Binary/large response bodies are base64-encoded
        and returned alongside the YAML for the client to write locally.

        Args:
            filter_pattern: Optional path glob filter (e.g. ``/api/v1/*``).
                Only endpoints whose path matches are included.
            exclude_mocked: If True, skip requests that were served by
                the mock addon (``was_mocked=True``).

        Returns:
            JSON string with keys:
            - ``yaml``: v2 scenario YAML string
            - ``files``: list of relative file paths on the exporter
              that the client should download via ``get_captured_file``
        """
        with self._capture_lock:
            requests = list(self._captured_requests)

        filtered = self._filter_captured_requests(
            requests, filter_pattern, exclude_mocked,
        )

        empty = {"yaml": yaml.dump({"endpoints": {}}, default_flow_style=False), "files": []}
        if not filtered:
            return json.dumps(empty)

        # Group requests by URL base (scheme + domain + path, no
        # query and no method).  All requests are kept in order so
        # repeated calls to the same endpoint become sequential
        # entries in the exported array.
        groups: dict[str, list[dict]] = {}
        for req in filtered:
            url = req.get("url", "")
            base_path = req.get("path", "").split("?")[0]
            parsed_url = urlparse(url)
            url_base = f"{parsed_url.scheme}://{parsed_url.netloc}{base_path}"
            groups.setdefault(url_base, []).append(req)

        files_dir = Path(self.directories.files)  # ty: ignore[missing-union-attribute]
        endpoints, file_paths = self._build_grouped_endpoints(
            groups, files_dir,
        )

        scenario_yaml = yaml.dump(
            {"endpoints": endpoints},
            Dumper=_ScenarioDumper,
            default_flow_style=False, sort_keys=False,
        )
        return json.dumps({"yaml": scenario_yaml, "files": file_paths})

    @staticmethod
    def _filter_captured_requests(
        requests: list[dict],
        filter_pattern: str,
        exclude_mocked: bool,
    ) -> list[dict]:
        """Filter captured requests without deduplication.

        All matching requests are returned in their original order so
        repeated calls to the same endpoint are preserved as sequential
        entries in the exported scenario.
        """
        result: list[dict] = []
        for req in requests:
            if exclude_mocked and req.get("was_mocked"):
                continue

            base_path = req.get("path", "").split("?")[0]
            if filter_pattern and not fnmatch.fnmatch(base_path, filter_pattern):
                continue

            result.append(req)
        return result

    @staticmethod
    def _build_grouped_endpoints(
        groups: dict[str, list[dict]], files_dir: Path,
    ) -> tuple[dict[str, list], list[str]]:
        """Convert grouped captured requests into v2 scenario endpoints.

        .. note::
            Also called at runtime by out-of-tree drivers that export
            captures. Avoid renaming or changing the signature.

        Keys are full URLs (scheme + domain + path).  Each endpoint
        value is a **list** of response definitions, each containing a
        ``method`` field.  This handles multiple HTTP methods and query
        variants for the same URL cleanly.

        Returns:
            ``(endpoints_dict, file_paths_list)``
        """
        endpoints: dict[str, list] = {}
        file_paths: list[str] = []

        for ep_key, reqs in groups.items():
            parsed_ep = urlparse(ep_key)
            url_path = parsed_ep.path
            first_ts = reqs[0].get("timestamp", 0) if reqs else 0

            responses = []
            for req in reqs:
                method = req.get("method", "GET")
                query = req.get("query", {})
                file_key = url_path + _query_file_suffix(query)
                resp_dict, fpath = MitmproxyDriver._build_scenario_response(
                    method, file_key, req, files_dir,
                )

                # Assemble full entry with deliberate field ordering:
                #   method → match → delay_ms → response
                entry: dict = {"method": method}

                query_match = _flatten_query(query)
                if query_match:
                    entry["match"] = {"query": query_match}

                ts = req.get("timestamp", 0)
                delay = round((ts - first_ts) * 1000) if first_ts else 0
                entry["delay_ms"] = max(delay, 0)

                entry["response"] = resp_dict

                responses.append(entry)
                if fpath:
                    file_paths.append(fpath)

            endpoints[ep_key] = responses

        return endpoints, file_paths

    @staticmethod
    def _build_scenario_response(
        method: str, file_key: str, req: dict, files_dir: Path,
    ) -> tuple[dict, str | None]:
        """Build the response portion of a scenario endpoint entry.

        Returns only response-related fields (``status``, ``file``,
        ``content_type``, ``headers``).  The caller is responsible for
        adding request-level fields (``method``, ``match``,
        ``delay_ms``) and nesting this under a ``response`` key.

        Returns:
            ``(response_dict, relative_file_path_or_None)``
        """
        status = req.get("response_status", 200)
        content_type = req.get("response_content_type", "application/json")
        response_body = req.get("response_body")
        response_body_file = req.get("response_body_file")

        response: dict = {"status": status}
        file_path: str | None = None

        if content_type and content_type != "application/json":
            response["content_type"] = content_type

        # Always write response bodies to files for consistency.
        # Users can manually inline bodies in hand-written scenarios.
        if response_body_file and Path(response_body_file).exists():
            file_path = MitmproxyDriver._export_body_to_file(
                method, file_key,
                Path(response_body_file).read_bytes(),
                content_type, response, files_dir,
            )
        elif response_body is not None and response_body != "":
            file_path = MitmproxyDriver._export_body_to_file(
                method, file_key,
                response_body.encode("utf-8"),
                content_type, response, files_dir,
            )

        # Include response headers, omitting standard framework-managed ones
        resp_headers = req.get("response_headers", {})
        filtered_headers = {
            k: v for k, v in resp_headers.items()
            if k.lower() not in (
                "content-type", "content-length", "content-encoding",
                "transfer-encoding", "connection", "date", "server",
            )
        }
        if filtered_headers:
            response["headers"] = filtered_headers

        return response, file_path

    @staticmethod
    def _export_body_to_file(
        method: str, file_key: str, raw: bytes,
        content_type: str, endpoint: dict, files_dir: Path,
    ) -> str:
        """Write a response body to a file, formatting JSON if possible.

        Always writes to a file - never inlines into the YAML. JSON
        bodies are pretty-printed for readability.

        Returns the relative file path for the client to download.
        """
        # Try to decode and pretty-print JSON
        try:
            text = raw.decode("utf-8")
            parsed = json.loads(text)
            data = json.dumps(parsed, indent=2, ensure_ascii=False).encode()
            return _write_captured_file(
                method, file_key, ".json", data, endpoint, files_dir,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            pass

        # Non-JSON - write as-is with an appropriate extension
        ext = _content_type_to_ext(content_type)
        return _write_captured_file(
            method, file_key, ext, raw, endpoint, files_dir,
        )

    @export
    def clean_capture_spool(self) -> str:
        """Remove all spooled response body files.

        Call this after exporting a scenario to free disk space.

        Returns:
            Message with the number of removed files.
        """
        spool_dir = Path(self.directories.data) / "capture-spool"  # ty: ignore[missing-union-attribute]
        if not spool_dir.exists():
            return "No spool directory found"

        count = 0
        for f in spool_dir.iterdir():
            if f.is_file():
                f.unlink()
                count += 1
        return f"Removed {count} spool file(s)"

    @export
    async def get_captured_file(self, relative_path: str) -> AsyncGenerator[str, None]:
        """Stream a captured file from the files directory in chunks.

        Yields base64-encoded chunks so large files transfer without
        hitting the gRPC message size limit.

        Args:
            relative_path: Path relative to files_dir (e.g.
                ``captured-files/GET__endpoint.json``).

        Yields:
            Base64-encoded chunks of file content.
        """
        base = Path(self.directories.files).resolve()  # ty: ignore[missing-union-attribute]
        src = (base / relative_path).resolve()
        if not src.is_relative_to(base):
            logger.error("Blocked path traversal in get_captured_file: %s", relative_path)
            return
        if not src.exists():
            return
        # 2 MB raw → ~2.7 MB base64, well under the 4 MB gRPC limit
        chunk_size = 2 * 1024 * 1024
        with open(src, "rb") as f:  # pragma: no cover  # noqa: ASYNC230
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                yield base64.b64encode(chunk).decode("ascii")

    @export
    def upload_mock_file(self, relative_path: str, content_base64: str) -> str:
        """Upload a binary file to the mock files directory.

        Used by the client to transfer files referenced by ``file:``
        entries in scenario YAML files.

        Args:
            relative_path: Path relative to files_dir (e.g.
                ``captured-files/GET__firmware.bin``).
            content_base64: Base64-encoded file content.

        Returns:
            Confirmation message.
        """
        base = Path(self.directories.files).resolve()  # ty: ignore[missing-union-attribute]
        dest = (base / relative_path).resolve()
        if not dest.is_relative_to(base):
            return f"Invalid file path: {relative_path}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(content_base64))
        return f"Uploaded: {relative_path} ({dest.stat().st_size} bytes)"

    @export
    def wait_for_request(self, method: str, path: str,
                        timeout: float = 10.0,
                        use_regex: bool = False,
                        expected_status: int = 0) -> str:
        """Wait for a matching request to be captured.

        Polls the capture buffer at 0.2s intervals until a matching
        request is found or the timeout expires.

        Args:
            method: HTTP method to match (e.g., "GET"). Use ``*`` to
                match any method.
            path: URL path to match. Supports exact match, ``*`` suffix
                for prefix matching, or regex when use_regex is True.
            timeout: Maximum time to wait in seconds.
            use_regex: If True, match path as a regex pattern.
            expected_status: If non-zero, only match requests with this
                HTTP response status code. Zero accepts any status.

        Returns:
            JSON string of the matching request, or a JSON object
            with an "error" key on timeout.

        Note:
            The matched request is NOT removed from the capture buffer.
            Repeated calls with the same parameters will return the same
            match. This is intentional - the same request may be checked
            by multiple calls (e.g. wait_for_request then
            get_response_body).
        """
        expected_status = int(expected_status)
        if expected_status and not 100 <= expected_status <= 599:
            raise ValueError("expected_status must be 0 or an HTTP status from 100 to 599")
        if use_regex:
            # Before the loop, not inside it: the pattern is only reached once a
            # request whose METHOD matches is in the buffer, so the same bad
            # pattern either crossed gRPC as a re.error or sat here for the whole
            # timeout and then reported a timeout — depending on what happened to
            # have been captured. Compiling once settles it either way, and the
            # reply is the one get_response_body gives for the same mistake.
            try:
                re.compile(path)
            except re.error as exc:
                logger.debug("wait_for_request: invalid regex '%s': %s", path, exc)
                return json.dumps({"error": f"Invalid regex '{path}': {exc}"})
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            with self._capture_lock:
                for req in self._captured_requests:
                    if self._request_matches(req, method, path, use_regex):
                        if expected_status and req.get("response_status", 0) != expected_status:
                            continue
                        return json.dumps(req)
            time.sleep(0.2)
        with self._capture_lock:
            recent = [(r.get("method", ""), r.get("path", ""))
                      for r in self._captured_requests[-20:]]
        logger.debug("wait_for_request timeout: %s %s (status=%s). Buffer: %s",
                     method, path, expected_status, recent)
        return json.dumps({
            "error": f"Timed out waiting for {method} {path} "
                     f"after {timeout}s"
        })

    @export
    def get_response_body(self, pattern: str, index: int = -1) -> str:
        """Return the response body of a captured request matching pattern.

        Searches all captured requests whose path matches the regex
        pattern and returns the response body from the selected match.

        Args:
            pattern: Regex pattern to match against the request path
                (e.g. ``items/.*id=42``).
            index: Which match to return when multiple requests match.
                -1 (default) returns the most recent, 0 the oldest.

        Returns:
            JSON string with keys:
            - ``body``: The parsed response body (if JSON) or raw text.
            - ``path``: The matched request's full path.
            - ``status``: HTTP response status code.
            - ``truncated``: True if the body was cut off at the
              ``_GET_RESPONSE_BODY_MAX_BYTES`` read cap.
            Or a JSON object with an ``error`` key if not found.

        Note:
            Does not consume the request from the buffer. Same request
            can be matched by wait_for_request and get_response_body.
        """
        index = int(index)
        try:
            with self._capture_lock:
                matched = [
                    req for req in self._captured_requests
                    if re.search(pattern, req.get("path", ""))
                ]
        except re.error as exc:
            logger.debug("get_response_body: invalid regex '%s': %s", pattern, exc)
            return json.dumps({"error": f"Invalid regex '{pattern}': {exc}"})

        if not matched:
            with self._capture_lock:
                paths = [r.get("path", "") for r in self._captured_requests[-30:]]
            logger.debug("get_response_body: no match for '%s'. Buffer: %s",
                         pattern, paths)
            return json.dumps({
                "error": f"No captured response matching '{pattern}'",
                "available_paths": paths,
            })

        try:
            selected = matched[index]
        except IndexError:
            logger.debug("get_response_body: index %d out of range (%d matched)",
                         index, len(matched))
            return json.dumps({
                "error": f"Index {index} out of range, only {len(matched)} matched",
            })

        # Read body: inline string or spooled file on disk
        body_text = selected.get("response_body")
        body_file = selected.get("response_body_file")
        truncated = False

        if body_text is None and body_file:
            try:
                with open(body_file, "rb") as f:
                    # Read one byte past the cap to detect truncation without
                    # a second stat() call or reading the whole file first.
                    raw = f.read(_GET_RESPONSE_BODY_MAX_BYTES + 1)
                truncated = len(raw) > _GET_RESPONSE_BODY_MAX_BYTES
                if truncated:
                    raw = raw[:_GET_RESPONSE_BODY_MAX_BYTES]
                body_text = raw.decode("utf-8", errors="replace")
            except FileNotFoundError:
                logger.debug("get_response_body: file gone: %s", body_file)
                return json.dumps({
                    "error": f"Response body file not found: {body_file}",
                })
            except OSError as exc:
                logger.debug("get_response_body: failed reading %s: %s", body_file, exc)
                return json.dumps({
                    "error": f"Failed to read response body file: {exc}",
                })

        if body_text is None:
            logger.debug("get_response_body: no body for %s", selected.get("path", ""))
            return json.dumps({
                "error": f"No response body for {selected.get('path', '')}",
            })

        # Parse as JSON if possible, otherwise return raw text
        try:
            parsed = json.loads(body_text)
        except (json.JSONDecodeError, TypeError):
            parsed = body_text

        return json.dumps({
            "body": parsed,
            "path": selected.get("path", ""),
            "status": selected.get("response_status", 0),
            "truncated": truncated,
        })

    @export
    def export_captured_requests(self, max_body_size: int = 1048576) -> str:
        """Return all captured requests with response bodies inlined.

        Reads spool files on the driver side so clients don't need
        local filesystem access to response bodies.

        Args:
            max_body_size: Max bytes to read from each spool file (default 1MB).

        Returns:
            JSON array of enriched request dicts. Each dict includes
            response_body as inline text (or None), plus
            response_body_truncated (bool) if body was cut off.
        """
        max_body_size = int(max_body_size)
        # The client checks this too; checked here as well because a driver call
        # can be made directly, and both out-of-range values fail silently rather
        # than loudly. Measured on a 230-byte spool file: 0 reads nothing and
        # then reports ``response_body_truncated`` — ``len("") == 0`` — so an
        # empty body looks like a clipped one; -1 reads the whole file and marks
        # nothing, so the cap this argument exists to impose is simply absent.
        if max_body_size <= 0:
            raise ValueError("max_body_size must be greater than zero")
        with self._capture_lock:
            requests = list(self._captured_requests)

        enriched = []
        # Budget for the reply, in the units the transport charges: UTF-8 bytes of
        # serialized JSON. The reply crosses the same gRPC transport the capture buffer
        # is trimmed to fit under, and max_body_size alone does not bound it — enough
        # captured requests each spend it again.
        #
        # Counted per entry AFTER serializing, not from the decoded body length, because
        # the decoded length is not what travels. Measured on a JSON payload,
        # 14% of which is quote characters: six bodies totaling 3,706,998 characters
        # serialize to 4,235,760 bytes and exceed the 4 MB cap, while the old count read
        # 3.7 MB and let them through. Escaping is only part of it — the metadata, headers
        # and request body were not counted at all, and one non-ASCII character costs up
        # to four bytes, which took a full budget to 21 MB in the same measurement.
        #
        # Two bytes reserved for the enclosing brackets, one per entry for its comma.
        budget = _CAPTURES_MAX_BYTES - 2
        for req in requests:
            content_type = req.get("response_content_type", "")
            entry = {
                "timestamp": req.get("timestamp"),
                "method": req.get("method", ""),
                "url": req.get("url", ""),
                "path": req.get("path", ""),
                "response_status": req.get("response_status", 0),
                "duration_ms": req.get("duration_ms", 0),
                "response_size": req.get("response_size", 0),
                "content_type": content_type,
                "was_mocked": req.get("was_mocked", False),
                "request_headers": req.get("headers", {}),
                "request_body": req.get("body", ""),
                "response_headers": req.get("response_headers", {}),
            }

            body_text = req.get("response_body")
            body_file = req.get("response_body_file")
            is_text = any(t in content_type for t in ("json", "text", "xml", "javascript"))

            if body_text is None and body_file:
                if is_text:
                    try:
                        # Bytes, not characters: max_body_size is a byte cap. One byte
                        # past it tells a clipped body from one exactly at the cap.
                        with open(body_file, "rb") as f:
                            raw = f.read(max_body_size + 1)
                        if len(raw) > max_body_size:
                            raw = raw[:max_body_size]
                            entry["response_body_truncated"] = True
                        body_text = raw.decode("utf-8", errors="replace")
                    except FileNotFoundError:
                        body_text = None
                        entry["response_body_error"] = f"spool file not found: {body_file}"
                    except OSError as exc:
                        # A spool file that exists but cannot be read — permissions, a full
                        # descriptor table, an I/O error — used to escape this loop and fail
                        # the whole call, losing every captured request over one unreadable
                        # body. Reported per entry, like the missing-file case beside it and
                        # like ``get_response_body`` already did for both.
                        body_text = None
                        entry["response_body_error"] = (
                            f"failed to read spool file {body_file}: {exc}"
                        )
                else:
                    entry["response_body_skipped"] = "binary content type"

            entry["response_body"] = body_text

            # Priced as serialized, then the body dropped if that does not fit — the
            # body is the only part worth shedding, and an entry without one still
            # says a request happened, which is what a caller searching the capture
            # needs. If even that does not fit, the reply is full: stopping is the
            # only honest end, because an entry appended past the budget makes the
            # whole call fail rather than this one entry.
            cost = len(json.dumps(entry).encode("utf-8")) + 1
            if cost > budget and body_text:
                entry["response_body"] = None
                entry.pop("response_body_truncated", None)
                entry["response_body_skipped"] = "export size budget exceeded"
                cost = len(json.dumps(entry).encode("utf-8")) + 1
            if cost > budget:
                logger.warning(
                    "Export truncated at %d of %d captured requests: the reply reached "
                    "the %d-byte budget", len(enriched), len(requests), _CAPTURES_MAX_BYTES,
                )
                break
            budget -= cost
            enriched.append(entry)

        return json.dumps(enriched)



    # ── Capture internals ──────────────────────────────────────

    def _start_capture_server(self):
        """Create a Unix domain socket for receiving capture events."""
        # Ensure the spool directory exists for response body capture
        Path(self.directories.data, "capture-spool").mkdir(  # ty: ignore[missing-union-attribute]
            mode=0o700, parents=True, exist_ok=True,
        )

        # Use a short path to avoid the ~104-char AF_UNIX limit on macOS.
        # Try {data}/capture.sock first; fall back to a temp file.
        preferred = str(Path(self.directories.data) / "capture.sock")  # ty: ignore[missing-union-attribute]
        if len(preferred) < 100:
            sock_path = preferred
            Path(sock_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            fd, sock_path = tempfile.mkstemp(
                prefix="jmp_cap_", suffix=".sock",
            )
            os.close(fd)

        # Remove stale socket / temp placeholder
        try:
            Path(sock_path).unlink()
        except FileNotFoundError:
            pass

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(sock_path)
        server.listen(1)
        server.settimeout(1.0)

        self._capture_socket_path = sock_path
        self._capture_server_sock = server
        self._capture_running = True

        self._capture_server_thread = threading.Thread(
            target=self._capture_accept_loop,
            daemon=True,
        )
        self._capture_server_thread.start()
        logger.debug("Capture server listening on %s", sock_path)

    def _capture_accept_loop(self):
        """Accept connections on the capture socket."""
        while self._capture_running:
            try:
                conn, _ = self._capture_server_sock.accept()  # ty: ignore[missing-union-attribute]
                t = threading.Thread(
                    target=self._capture_read_loop,
                    args=(conn,),
                    daemon=True,
                )
                t.start()
                self._capture_reader_threads.append(t)
            except TimeoutError:
                continue
            except OSError:
                break

    def _capture_read_loop(self, conn: socket.socket):
        """Read newline-delimited JSON events from a capture connection."""
        buf = b""
        try:
            while self._capture_running:
                try:
                    data = conn.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                        with self._capture_lock:
                            self._captured_requests.append(event)
                    except json.JSONDecodeError:
                        logger.debug("Bad capture JSON: %s", line[:200])
        finally:
            conn.close()

    def _stop_capture_server(self):
        """Shut down the capture socket and background threads."""
        self._capture_running = False

        if self._capture_server_sock is not None:
            try:
                self._capture_server_sock.close()
            except OSError:
                pass
            self._capture_server_sock = None

        if self._capture_server_thread is not None:
            self._capture_server_thread.join(timeout=5)
            self._capture_server_thread = None

        for t in self._capture_reader_threads:
            t.join(timeout=5)
        self._capture_reader_threads.clear()

        if self._capture_socket_path is not None:
            try:
                Path(self._capture_socket_path).unlink()
            except FileNotFoundError:
                pass
            self._capture_socket_path = None

    def _clean_spool_dirs(self) -> None:
        """Remove all files from spool directories.

        Called on ``stop()`` so temp files from capture/export don't
        accumulate across stop/start cycles.
        """
        import shutil

        for dirname in ("capture-spool",):
            spool = Path(self.directories.data) / dirname  # ty: ignore[missing-union-attribute]
            if spool.is_dir():
                shutil.rmtree(spool, ignore_errors=True)
                logger.debug("Cleaned spool directory: %s", spool)

        files_dir = Path(self.directories.files)  # ty: ignore[missing-union-attribute]
        if files_dir.is_dir():
            shutil.rmtree(files_dir, ignore_errors=True)
            logger.debug("Cleaned files directory: %s", files_dir)

    @staticmethod
    def _request_matches(req: dict, method: str, path: str, use_regex: bool = False) -> bool:
        """Check if a captured request matches method and path.

        Supports exact match, wildcard (``*`` suffix) prefix matching,
        regex matching, and wildcard method (``*`` matches any method).
        """
        if method != "*" and req.get("method") != method:
            return False
        req_path = req.get("path", "")
        if use_regex:
            return bool(re.search(path, req_path))
        if path.endswith("*"):
            return req_path.startswith(path[:-1])
        return req_path == path

    # ── Internal helpers ────────────────────────────────────────

    def _load_startup_mocks(self):
        """Load mock_scenario file and inline mocks at startup.

        The scenario file is loaded first as a base layer, then inline
        ``mocks`` from the exporter config are overlaid on top (higher
        priority).
        """
        if self.mock_scenario:
            scenario_path = Path(self.mock_scenario)
            if not scenario_path.is_absolute():
                scenario_path = Path(self.directories.mocks) / scenario_path  # ty: ignore[missing-union-attribute]
            if scenario_path.is_dir():
                scenario_path = scenario_path / "scenario.yaml"
            if scenario_path.exists():
                with open(scenario_path) as f:
                    if scenario_path.suffix in (".yaml", ".yml"):
                        raw = yaml.safe_load(f)
                    else:
                        raw = json.load(f)
                if "endpoints" in raw:
                    endpoints = raw["endpoints"]
                elif "mocks" in raw:
                    endpoints = raw["mocks"]
                else:
                    endpoints = raw
                # Convert URL-keyed endpoints to METHOD /path format
                self._mock_endpoints = _convert_url_endpoints(endpoints)

        if self.mocks:
            self._mock_endpoints.update(self.mocks)

    def _write_mock_config(self):
        """Write mock endpoint definitions to disk in v2 format."""
        mock_path = Path(self.directories.mocks)  # ty: ignore[missing-union-attribute]
        mock_path.mkdir(parents=True, exist_ok=True)
        config_file = mock_path / "endpoints.json"

        v2_config = {
            "config": {
                "files_dir": self.directories.files,  # ty: ignore[missing-union-attribute]
                "addons_dir": self.directories.addons,  # ty: ignore[missing-union-attribute]
                "default_latency_ms": 0,
                "default_content_type": "application/json",
            },
            "endpoints": self._mock_endpoints,
        }

        self._atomic_write_json(config_file, v2_config)
        logger.debug(
            "Wrote %d mock(s) to %s",
            len(self._mock_endpoints),
            config_file,
        )

    @staticmethod
    def _atomic_write_json(path: Path, payload) -> None:
        """Write JSON so a reader never sees a half-written file.

        The addon polls all three of these files while the driver rewrites them,
        so every one of them needs the same write-then-rename. It used to be
        written out three times, which is three chances for one of them to lose
        the property quietly.

        Args:
            path: Final destination. Its directory must already exist.
            payload: Anything ``json.dump`` accepts.
        """
        # Nothing here ever holds a bare descriptor NUMBER, which is the point.
        # The obvious shape — ``mkstemp`` then ``os.fdopen`` — hands the number to
        # a file object that closes it, so on the failure path the number is free
        # again while this code still has it. Closing it there is not a harmless
        # EBADF: this driver runs threads that open sockets and files (the capture
        # server and its read loop), the number can already be theirs, the close
        # SUCCEEDS, and something else loses its file. ``suppress(OSError)``
        # cannot help with a call that does not fail.
        #
        # Guarding that with a "do we still own it?" flag narrows the window but
        # does not close it: an ``io.open`` failure AFTER the raw file took the
        # descriptor over — a locale whose encoding cannot be looked up, memory
        # pressure, an interrupt inside the codec import — leaves the flag saying
        # "ours" over a descriptor CPython has already closed. Measured: the
        # capture read loop was handed that number and lost its connection.
        #
        # A named temporary file owns its own descriptor, so the failure mode has
        # nowhere left to live: the ``with`` closes it on every path that reaches
        # it — the write raising, the rename raising, an interrupt mid-write — and
        # there is no number for this code to close a second time. Nothing is
        # closed in the handler for that reason, and not by oversight: a
        # ``handle.close()`` there was measured to be unreachable.
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed by the `with` below
            "w", dir=str(path.parent), suffix=".tmp", delete=False,
        )
        try:
            tmp_path = handle.name
            with handle:
                json.dump(payload, handle, indent=2)
            os.replace(tmp_path, path)
        except BaseException:
            # Suppressed so the failure that got us here is the one that reaches
            # the caller — a message about a temporary file nobody asked about
            # would otherwise replace the reason the write failed.
            with suppress(OSError):
                os.unlink(handle.name)
            raise

    def _write_shaping(self, config: dict) -> None:
        """Write the shaping config to disk for addon hot-reload.

        Args:
            config: What to write. Passed in rather than read from ``self`` so
                the caller can write first and only then record what it wrote -
                a config remembered but not written is a weak link the driver
                reports and nothing applies.
        """
        mock_path = Path(self.directories.mocks)  # ty: ignore[missing-union-attribute]
        mock_path.mkdir(parents=True, exist_ok=True)
        self._atomic_write_json(mock_path / SHAPING_CONFIG_NAME, config)

    def _write_state(self):
        """Write shared state store to disk for addon hot-reload."""
        mock_path = Path(self.directories.mocks)  # ty: ignore[missing-union-attribute]
        mock_path.mkdir(parents=True, exist_ok=True)
        state_file = mock_path / "state.json"

        self._atomic_write_json(state_file, self._state_store)
        logger.debug(
            "Wrote %d state key(s) to %s",
            len(self._state_store),
            state_file,
        )

    def _fill_addon_paths(self, content: str) -> str:
        """Point the bundled addon's source at this driver's directories.

        Fills the ``_DRIVER_*`` placeholders in ``bundled_addon.py``. Raises if
        one is missing, so a rename there cannot silently leave the addon on
        its standalone defaults.
        """
        values = {
            "_DRIVER_MOCK_DIR": self.directories.mocks,  # ty: ignore[missing-union-attribute]
            "_DRIVER_CAPTURE_SOCKET": self._capture_socket_path,
            "_DRIVER_CAPTURE_SPOOL_DIR": str(Path(self.directories.data) / "capture-spool"),  # ty: ignore[missing-union-attribute]
        }
        for name, value in values.items():
            placeholder = f"{name}: str | None = None"
            if content.count(placeholder) != 1:
                raise RuntimeError(f"bundled addon has no {name} placeholder")
            content = content.replace(placeholder, f"{name}: str | None = {value!r}")
        return content

    def _generate_default_addon(self, path: Path):
        """Install the bundled v2 mitmproxy addon script.

        Copies the full-featured MitmproxyMockAddon that supports
        file serving, templates, sequences, and custom addon delegation.
        If the bundled addon isn't available (e.g., running outside the
        package), falls back to generating a minimal v2-compatible addon.
        """
        path.parent.mkdir(parents=True, exist_ok=True)

        # Try to copy the bundled addon
        bundled = Path(__file__).parent / "bundled_addon.py"
        if bundled.exists():
            import shutil
            shutil.copy2(bundled, path)
            path.write_text(self._fill_addon_paths(path.read_text()))
            self._shaping_available = True
            logger.info("Installed bundled v2 addon: %s", path)
            return

        # Fallback: generate minimal v2-compatible addon inline
        mocks_dir = self.directories.mocks  # ty: ignore[missing-union-attribute]
        addon_code = f'''\
"""
Auto-generated mitmproxy addon (v2 format) for DUT backend mocking.
Reads from: {mocks_dir}/endpoints.json
Managed by jumpstarter-driver-mitmproxy.
"""
import json, logging, os, time
from pathlib import Path
from mitmproxy import http

# Never ``ctx.log``: it is deprecated in the installed mitmproxy (the master
# assigns it and every call warns), and it exists only while a master runs — so
# loading this file without one raises AttributeError inside the calling hook.
_log = logging.getLogger("jmp.addon.fallback")

class MitmproxyMockAddon:
    MOCK_DIR = "{mocks_dir}"
    def __init__(self):
        self.config = {{}}
        self.endpoints = {{}}
        self.files_dir = Path(self.MOCK_DIR).parent / "mock-files"
        self._config_mtime = 0.0
        self._config_path = Path(self.MOCK_DIR) / "endpoints.json"
        self._load_config()

    def _load_config(self):
        if not self._config_path.exists():
            return
        try:
            mtime = self._config_path.stat().st_mtime
            if mtime <= self._config_mtime:
                return
            with open(self._config_path) as f:
                raw = json.load(f)
            if "endpoints" in raw:
                self.config = raw.get("config", {{}})
                self.endpoints = raw["endpoints"]
            else:
                self.endpoints = raw
            if self.config.get("files_dir"):
                self.files_dir = Path(self.config["files_dir"])
            self._config_mtime = mtime
            _log.info(f"Loaded {{len(self.endpoints)}} endpoint(s)")
        except Exception as e:
            _log.error(f"Config load failed: {{e}}")

    def request(self, flow: http.HTTPFlow):
        self._load_config()
        method, path = flow.request.method, flow.request.path
        ep = self.endpoints.get(f"{{method}} {{path}}")
        if ep is None:
            for pat, e in self.endpoints.items():
                if pat.endswith("*"):
                    pm, pp = pat.split(" ", 1)
                    if method == pm and path.startswith(pp.rstrip("*")):
                        ep = e
                        break
        if ep is None:
            return
        latency = ep.get("latency_ms", self.config.get("default_latency_ms", 0))
        if latency > 0:
            time.sleep(latency / 1000.0)
        status = int(ep.get("status", 200))
        ct = ep.get("content_type", "application/json")
        hdrs = {{"Content-Type": ct}}
        hdrs.update(ep.get("headers", {{}}))
        if "file" in ep:
            fp = self.files_dir / ep["file"]
            body = fp.read_bytes() if fp.exists() else b"file not found"
        elif "body" in ep:
            b = ep["body"]
            body = json.dumps(b).encode() if isinstance(b, (dict, list)) else str(b).encode()
        else:
            body = b""
        _log.info(f"Mock: {{method}} {{path}} -> {{status}}")
        flow.response = http.Response.make(status, body, hdrs)

    def response(self, flow: http.HTTPFlow):
        if flow.response:
            _log.debug(f"{{flow.request.method}} {{flow.request.pretty_url}} -> {{flow.response.status_code}}")

addons = [MitmproxyMockAddon()]
'''
        with open(path, "w") as f:
            f.write(addon_code)
        # The fallback carries the mocking addon only. Recorded rather than
        # papered over: ``shape`` would otherwise write a config file that
        # nothing in the process reads and report success for it.
        self._shaping_available = False
        logger.warning(
            "Generated fallback v2 addon: %s — traffic shaping is NOT available "
            "in this session", path,
        )

