"""Tests for the jumpstarter MCP server."""

from __future__ import annotations

import base64
import logging
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import anyio
import pytest
from jumpstarter_protocol import jumpstarter_pb2
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from jumpstarter_mcp.connections import Connection, ConnectionManager
from jumpstarter_mcp.server import (
    _setup_logging,
    create_server,
)
from jumpstarter_mcp.tools.leases import _lease_status

from jumpstarter.client._testing import recording_controller
from jumpstarter.client.lease import Lease
from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.common import ObjectMeta
from jumpstarter.config.user import UserConfigV1Alpha1

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


class FakePowerClient:
    children: ClassVar[dict] = {}

    def on(self) -> None:
        """Power on the device."""

    def off(self) -> None:
        """Power off the device."""

    def cycle(self, wait: int = 2) -> None:
        """Power cycle the device."""

    def _private(self):
        pass

    def call(self):
        pass

    def check_exporter_status(self):
        pass


class FakeSerialClient:
    children: ClassVar[dict] = {}

    def open(self):
        """Open serial port."""

    def pexpect(self):
        """Create pexpect adapter."""


class FakeCompositeClient:
    description = "Test composite device"

    def __init__(self):
        self.children = {
            "power": FakePowerClient(),
            "serial": FakeSerialClient(),
        }

    def __getattr__(self, name):
        try:
            return self.children[name]
        except KeyError:
            raise AttributeError(name) from None


def _make_connection(
    connection_id: str = "test-conn",
    lease_name: str = "test-lease",
    exporter_name: str = "test-exporter",
    socket_path: str = "/tmp/test.sock",
    client: object | None = None,
) -> Connection:
    return Connection(
        id=connection_id,
        lease_name=lease_name,
        exporter_name=exporter_name,
        socket_path=socket_path,
        allow=[],
        unsafe=True,
        created_at=datetime.now(tz=UTC),
        client=client or FakeCompositeClient(),
    )


@dataclass
class FakeCondition:
    type: str
    status: str


@dataclass
class FakeLease:
    conditions: list


# ---------------------------------------------------------------------------
# Introspection re-exports
# ---------------------------------------------------------------------------


class TestIntrospectReexports:
    def test_reexports_core_implementation(self):
        import jumpstarter_mcp.introspect as shim

        import jumpstarter.client.introspect as core

        assert shim.walk_click_tree is core.walk_click_tree
        assert shim.list_drivers is core.list_drivers
        assert shim.get_driver_methods is core.get_driver_methods
        assert shim._get_public_method_names is core._get_public_method_names


# ---------------------------------------------------------------------------
# _lease_status
# ---------------------------------------------------------------------------


class TestLeaseStatus:
    def test_ready(self):
        lease = FakeLease(conditions=[FakeCondition(type="Ready", status="True")])
        assert _lease_status(lease) == "ready"

    def test_pending(self):
        lease = FakeLease(conditions=[FakeCondition(type="Pending", status="True")])
        assert _lease_status(lease) == "pending"

    def test_unsatisfiable(self):
        lease = FakeLease(conditions=[FakeCondition(type="Unsatisfiable", status="True")])
        assert _lease_status(lease) == "unsatisfiable"

    def test_unknown_when_no_conditions(self):
        lease = FakeLease(conditions=[])
        assert _lease_status(lease) == "unknown"

    def test_unknown_when_not_true(self):
        lease = FakeLease(conditions=[FakeCondition(type="Ready", status="False")])
        assert _lease_status(lease) == "unknown"


# ---------------------------------------------------------------------------
# ConnectionManager (unit, no real connections)
# ---------------------------------------------------------------------------


class TestConnectionManager:
    def test_get_connection_missing_raises(self):
        manager = ConnectionManager()
        with pytest.raises(KeyError, match="no-such-id"):
            manager.get_connection("no-such-id")

    def test_list_connections_empty(self):
        manager = ConnectionManager()
        assert manager.list_connections() == []

    def test_get_env(self):
        manager = ConnectionManager()
        conn = _make_connection()
        manager._connections[conn.id] = conn

        env = manager.get_env(conn.id)
        assert env["connection_id"] == conn.id
        assert env["lease_name"] == "test-lease"
        assert env["exporter_name"] == "test-exporter"
        assert "JUMPSTARTER_HOST" in env["env"]
        assert env["env"]["JUMPSTARTER_HOST"] == "/tmp/test.sock"
        assert "env()" in env["python_example"]
        assert "os.environ" not in env["python_example"]

    def test_list_connections_with_entry(self):
        manager = ConnectionManager()
        conn = _make_connection()
        manager._connections[conn.id] = conn

        conns = manager.list_connections()
        assert len(conns) == 1
        assert conns[0]["connection_id"] == "test-conn"
        assert conns[0]["exporter_name"] == "test-exporter"


# ---------------------------------------------------------------------------
# run_command (subprocess mocking)
# ---------------------------------------------------------------------------


class TestRunCommand:
    @pytest.fixture()
    def manager_with_conn(self):
        manager = ConnectionManager()
        conn = _make_connection()
        manager._connections[conn.id] = conn
        return manager, conn.id

    @pytest.fixture()
    def fake_j(self, tmp_path):
        def make(script: str) -> str:
            path = tmp_path / "j"
            path.write_text(f"#!{sys.executable}\nimport os, sys, time\n{script}\n")
            path.chmod(0o755)
            return str(path)

        return make

    @pytest.mark.anyio
    async def test_successful_command(self, manager_with_conn, fake_j):
        from jumpstarter_mcp.tools.commands import run_command

        manager, conn_id = manager_with_conn
        j = fake_j("print(' '.join(sys.argv[1:]))")

        with patch("shutil.which", return_value=j):
            result = await run_command(manager, conn_id, ["power", "on"])

        assert result["exit_code"] == 0
        assert result["stdout"] == "power on\n"
        assert result["command"] == [j, "power", "on"]
        assert "timed_out" not in result

    @pytest.mark.anyio
    async def test_timeout_keeps_the_output_printed_before_it(self, manager_with_conn, fake_j):
        from jumpstarter_mcp.tools.commands import run_command

        manager, conn_id = manager_with_conn
        j = fake_j("print('partial', flush=True); sys.stderr.write('err'); sys.stderr.flush(); time.sleep(60)")

        with patch("shutil.which", return_value=j):
            result = await run_command(manager, conn_id, ["serial", "pipe"], timeout_seconds=1)

        assert result["timed_out"] is True
        assert result["timeout_seconds"] == 1
        assert result["stdout"] == "partial\n"
        assert result["stderr"] == "err"

    @pytest.mark.anyio
    async def test_j_not_found(self, manager_with_conn):
        from jumpstarter_mcp.tools.commands import run_command

        manager, conn_id = manager_with_conn

        with patch("shutil.which", return_value=None):
            result = await run_command(manager, conn_id, ["power", "on"])

        assert "error" in result
        assert "not found" in result["error"]

    @pytest.mark.anyio
    async def test_subprocess_stdin_is_empty(self, manager_with_conn, fake_j):
        """Subprocess must not inherit MCP's stdin (would consume JSON-RPC input)."""
        from jumpstarter_mcp.tools.commands import run_command

        manager, conn_id = manager_with_conn
        j = fake_j("print(repr(sys.stdin.read()))")

        with patch("shutil.which", return_value=j):
            result = await run_command(manager, conn_id, ["power", "on"], timeout_seconds=5)

        assert result["stdout"] == "''\n"

    @pytest.mark.anyio
    async def test_command_reaches_the_connection_socket(self, manager_with_conn, fake_j):
        from jumpstarter_mcp.tools.commands import run_command

        manager, conn_id = manager_with_conn
        j = fake_j("print(os.environ['JUMPSTARTER_HOST'])")

        with patch("shutil.which", return_value=j):
            result = await run_command(manager, conn_id, ["power", "on"])

        assert result["stdout"] == manager.get_connection(conn_id).socket_path + "\n"


# ---------------------------------------------------------------------------
# Server creation
# ---------------------------------------------------------------------------


class TestCreateServer:
    def test_creates_server_and_manager(self):
        mcp, manager = create_server()
        assert mcp is not None
        assert isinstance(manager, ConnectionManager)


# ---------------------------------------------------------------------------
# Token refresh
# ---------------------------------------------------------------------------


def _make_jwt_payload(exp: int | str | None = None, iss: str = "https://sso.example.com") -> str:
    """Build a fake JWT (header.payload.signature) with the given claims."""
    import json as _json

    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    claims: dict = {"iss": iss}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(_json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}."


async def _grant(_request, _context):
    return jumpstarter_pb2.DialResponse(router_endpoint="127.0.0.1:1", router_token="unused")


@asynccontextmanager
async def _no_driver_client(*_args, **_kwargs):
    yield object()


@pytest.fixture
async def controller(monkeypatch):
    """A recording controller, with lease_async yielding a real Lease on it and no driver client behind it."""

    @asynccontextmanager
    async def lease_async(self, selector, exporter_name, lease_name, duration, portal):
        yield Lease(
            channel=await self.channel(),
            namespace="default",
            name=lease_name,
            selector=selector,
            duration=duration,
            portal=portal,
            allow=[],
            unsafe=True,
        )

    monkeypatch.setattr(ClientConfigV1Alpha1, "lease_async", lease_async)
    monkeypatch.setattr("jumpstarter_mcp.connections.client_from_path", _no_driver_client)
    monkeypatch.setattr("jumpstarter_mcp.tools.leases.list_leases", AsyncMock(return_value=[]))
    async with recording_controller(_grant) as recording:
        yield recording


def _use_client_file(monkeypatch, path, controller, token):
    """Save a client config for *controller* to *path*, and make it the current client."""
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint=controller.endpoint,
        tls=controller.tls,
        token=token,
        refresh_token="rt-1",
    )
    ClientConfigV1Alpha1.save(config, path)
    monkeypatch.setattr("jumpstarter_mcp.server._load_config", lambda: ClientConfigV1Alpha1.from_file(path))


async def _dial_from_the_connection(manager, controller) -> list[str]:
    """Open the connection's socket, as a command on it does, and return the tokens its lease dialed with."""
    (connection,) = manager.connections.values()
    async with await anyio.connect_unix(connection.socket_path):
        with anyio.fail_after(10):
            while len(controller.tokens[connection.lease_name]) < 2:
                await anyio.sleep(0.01)
    return controller.tokens[connection.lease_name]


@pytest.mark.anyio
async def test_each_tool_call_uses_the_current_client(monkeypatch, tmp_path):
    """'jmp config client use' takes effect without restarting the server."""
    monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", tmp_path / "clients")
    monkeypatch.setattr(UserConfigV1Alpha1, "BASE_CONFIG_PATH", tmp_path)
    monkeypatch.setattr(UserConfigV1Alpha1, "USER_CONFIG_PATH", tmp_path / "config.yaml")
    for variable in ("JMP_NAMESPACE", "JMP_NAME"):
        monkeypatch.delenv(variable, raising=False)
    for alias, name in [("a", "alice"), ("b", "bob")]:
        ClientConfigV1Alpha1.save(
            ClientConfigV1Alpha1(
                alias=alias,
                metadata=ObjectMeta(namespace="default", name=name),
                endpoint="controller.example.com:443",
                token=_make_jwt_payload(exp=int(time.time()) + 3600),
            )
        )
    clients = []

    async def list_leases(config, selector=None):
        clients.append(config.metadata.name)
        return []

    monkeypatch.setattr("jumpstarter_mcp.tools.leases.list_leases", list_leases)
    mcp, manager = create_server()
    async with manager.running():
        UserConfigV1Alpha1.load_or_create().use_client("a")
        await mcp.call_tool("jmp_list_leases", {})
        UserConfigV1Alpha1.load_or_create().use_client("b")
        await mcp.call_tool("jmp_list_leases", {})

    assert clients == ["alice", "bob"]


class _NoticedOnNextToolCall:
    """The next tool call takes the login; the token monitor never checks again."""

    async def sleep(self, _seconds):
        await anyio.sleep_forever()

    async def notice(self, mcp):
        await mcp.call_tool("jmp_list_leases", {})


class _NoticedOnNextTokenCheck:
    """With no tool call, the token monitor's next check takes the login."""

    def __init__(self):
        self.checks = 0

    async def sleep(self, _seconds):
        self.checks += 1
        await anyio.sleep(0.01)

    async def notice(self, _mcp):
        checked = self.checks
        with anyio.fail_after(5):
            while self.checks < checked + 2:  # one whole check after the login
                await anyio.sleep(0.01)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "noticed", [_NoticedOnNextToolCall, _NoticedOnNextTokenCheck], ids=["tool-call", "token-check"]
)
async def test_a_login_reaches_an_open_connection(controller, monkeypatch, tmp_path, noticed):
    """A newer token saved to the client's file reaches open connections.

    The old token is still unexpired, so no refresh would replace it, but it may have
    been revoked. An agent that only runs commands on its connection makes no tool
    call, so the token monitor has to take the login.
    """
    noticed = noticed()
    monkeypatch.setattr("jumpstarter_cli_common.oidc.sleep", noticed.sleep)
    now = int(time.time())
    old, logged_in = _make_jwt_payload(exp=now + 3600), _make_jwt_payload(exp=now + 7200)
    path = tmp_path / "client.yaml"
    _use_client_file(monkeypatch, path, controller, old)
    mcp, manager = create_server()
    async with manager.running():
        await mcp.call_tool("jmp_connect", {"lease_id": "lease-1"})
        # 'jmp login' saves new tokens to the client's file
        login = ClientConfigV1Alpha1.from_file(path).model_copy(update={"token": logged_in, "refresh_token": "rt-2"})
        ClientConfigV1Alpha1.save(login, path)
        await noticed.notice(mcp)
        tokens = await _dial_from_the_connection(manager, controller)

    token_names = {old: "old", logged_in: "logged in"}
    assert [token_names[token] for token in tokens] == ["old", "logged in"]


@pytest.mark.anyio
async def test_the_first_tool_call_waits_for_an_expired_token_to_be_refreshed(controller, monkeypatch, tmp_path):
    """A server started after its token expired, overnight say, does not dial with that token."""
    now = int(time.time())
    expired, fresh = _make_jwt_payload(exp=now - 60), _make_jwt_payload(exp=now + 3600)

    async def refresh_token_grant(_oidc, _refresh_token):
        await anyio.sleep(0.2)  # the round trip to the issuer
        return {"access_token": fresh}

    monkeypatch.setattr("jumpstarter_cli_common.oidc.Config.refresh_token_grant", refresh_token_grant)
    _use_client_file(monkeypatch, tmp_path / "client.yaml", controller, expired)
    mcp, manager = create_server()
    async with manager.running():
        await mcp.call_tool("jmp_connect", {"lease_id": "lease-1"})
        tokens = await _dial_from_the_connection(manager, controller)

    token_names = {expired: "expired", fresh: "fresh"}
    assert [token_names[token] for token in tokens] == ["fresh", "fresh"]


@pytest.mark.anyio
async def test_a_client_whose_token_could_not_be_read_is_loaded_again(controller, monkeypatch, tmp_path):
    """A token the server cannot read fails the tool call; a login then takes effect without a restart."""
    path = tmp_path / "client.yaml"
    _use_client_file(monkeypatch, path, controller, _make_jwt_payload(exp="tomorrow"))
    mcp, manager = create_server()
    async with manager.running():
        with pytest.raises(UnexpectedToolError) as raised:
            await mcp.call_tool("jmp_list_leases", {})
        assert "exp claim is not a number" in str(raised.value.__cause__)
        login = ClientConfigV1Alpha1.from_file(path).model_copy(
            update={"token": _make_jwt_payload(exp=int(time.time()) + 3600)}
        )
        ClientConfigV1Alpha1.save(login, path)

        await mcp.call_tool("jmp_list_leases", {})


# ---------------------------------------------------------------------------
# _setup_logging
# ---------------------------------------------------------------------------


class TestSetupLogging:
    def test_adds_file_handler_to_root_logger(self, tmp_path):
        root = logging.getLogger()
        handlers_before = list(root.handlers)

        try:
            with patch("pathlib.Path.home", return_value=tmp_path):
                _setup_logging()

            new_file_handlers = [
                h for h in root.handlers if isinstance(h, logging.FileHandler) and h not in handlers_before
            ]
            assert len(new_file_handlers) == 1
            assert "mcp-server.log" in new_file_handlers[0].baseFilename
        finally:
            root.handlers = handlers_before

    def test_caps_stream_handlers_to_warning(self, tmp_path):
        root = logging.getLogger()
        handlers_before = list(root.handlers)

        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(logging.DEBUG)
        root.addHandler(stream_handler)

        try:
            with patch("pathlib.Path.home", return_value=tmp_path):
                _setup_logging()
            assert stream_handler.level == logging.WARNING
        finally:
            root.handlers = handlers_before

    def test_sets_logger_levels(self, tmp_path):
        root = logging.getLogger()
        handlers_before = list(root.handlers)

        loggers = {
            "jumpstarter_mcp": logging.getLogger("jumpstarter_mcp"),
            "jumpstarter": logging.getLogger("jumpstarter"),
            "mcp": logging.getLogger("mcp"),
        }
        saved_levels = {name: lg.level for name, lg in loggers.items()}

        try:
            with patch("pathlib.Path.home", return_value=tmp_path):
                _setup_logging()
            assert loggers["jumpstarter_mcp"].level == logging.DEBUG
            assert loggers["jumpstarter"].level == logging.DEBUG
            assert loggers["mcp"].level == logging.WARNING
        finally:
            root.handlers = handlers_before
            for name, level in saved_levels.items():
                loggers[name].setLevel(level)


# ---------------------------------------------------------------------------
# Stdout isolation (the fd-redirect pattern used by run_server)
# ---------------------------------------------------------------------------


class TestStdoutIsolation:
    def test_stray_writes_do_not_reach_saved_stdout(self):
        """After the dup/dup2 redirect, writes to sys.stdout (fd 1) must go
        to stderr, while only the saved fd still reaches the real stdout.
        This is the behavioral property that protects MCP JSON-RPC."""
        import os
        import sys

        r_out, w_out = os.pipe()
        r_err, w_err = os.pipe()

        saved_real_stdout_fd = os.dup(1)
        saved_real_stderr_fd = os.dup(2)
        saved_sys_stdout = sys.stdout
        saved_sys_stderr = sys.stderr

        try:
            os.dup2(w_out, 1)
            os.dup2(w_err, 2)
            sys.stdout = os.fdopen(1, "w", closefd=False)
            sys.stderr = os.fdopen(2, "w", closefd=False)

            # Apply the same redirect pattern as run_server():
            sys.stdout.flush()
            mcp_fd = os.dup(sys.stdout.fileno())  # save "real stdout" (pipe)
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())  # fd 1 -> stderr
            sys.stdout = sys.stderr

            # Stray write via sys.stdout - should land in the stderr pipe
            sys.stdout.write("stray\n")
            sys.stdout.flush()

            # MCP-only write via the saved fd - should land in the stdout pipe
            mcp_file = os.fdopen(mcp_fd, "w", closefd=True)
            mcp_file.write("mcp-json\n")
            mcp_file.flush()

            os.close(w_out)
            os.close(w_err)
            stdout_data = os.read(r_out, 4096).decode()
            stderr_data = os.read(r_err, 4096).decode()

            assert "mcp-json" in stdout_data
            assert "stray" not in stdout_data
            assert "stray" in stderr_data
        finally:
            os.dup2(saved_real_stdout_fd, 1)
            os.dup2(saved_real_stderr_fd, 2)
            os.close(saved_real_stdout_fd)
            os.close(saved_real_stderr_fd)
            os.close(r_out)
            os.close(r_err)
            sys.stdout = saved_sys_stdout
            sys.stderr = saved_sys_stderr


# ---------------------------------------------------------------------------
# jmp_list_events
# ---------------------------------------------------------------------------


class TestListEvents:
    @pytest.mark.anyio
    async def test_empty_queue_returns_empty_list(self):
        import json

        from jumpstarter_mcp.tools.commands import list_events

        _, manager = create_server()
        result = json.loads(await list_events(manager))
        assert result == []

    @pytest.mark.anyio
    async def test_events_are_drained(self):
        import json

        from jumpstarter_mcp.tools.commands import list_events

        _, manager = create_server()
        manager._append_event("warning", "lease expiring", "conn-1")
        result = json.loads(await list_events(manager))
        assert len(result) == 1
        assert result[0]["level"] == "warning"
        assert result[0]["message"] == "lease expiring"
        assert json.loads(await list_events(manager)) == []

    @pytest.mark.anyio
    async def test_max_count_respected(self):
        import json

        from jumpstarter_mcp.tools.commands import list_events

        _, manager = create_server()
        for i in range(10):
            manager._append_event("info", f"event {i}", "conn-1")
        result = json.loads(await list_events(manager, max_count=3))
        assert len(result) == 3
        remaining = json.loads(await list_events(manager, max_count=100))
        assert len(remaining) == 7
