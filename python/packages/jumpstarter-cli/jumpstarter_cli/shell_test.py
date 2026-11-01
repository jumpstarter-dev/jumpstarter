import base64
import inspect
import json
import logging
import math
import signal
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import anyio
import anyio.lowlevel
import anyio.to_thread
import click
import grpc
import grpc.aio
import pytest
from click.testing import CliRunner
from jumpstarter_cli_common.exceptions import find_exception_in_group, handle_exceptions_with_reauthentication

from jumpstarter_cli.shell import (
    _attempt_token_recovery,
    _cancel_if_connection_lost,
    _local_client,
    _monitor_shared_access,
    _monitor_token_expiry,
    _resolve_lease_from_active_async,
    _run_shell_only,
    _run_shell_with_lease_async,
    _shell_with_signal_handling,
    _try_refresh_token,
    _try_reload_token_from_disk,
    _update_lease_channel,
    _warn_refresh_failed,
    shell,
)

from jumpstarter.client import DirectLease
from jumpstarter.client.grpc import Lease, LeaseList
from jumpstarter.client.lease import Lease as ClientLease
from jumpstarter.common import ExporterStatus
from jumpstarter.common.exceptions import ExporterOfflineError, ExporterUnreachableError
from jumpstarter.common.utils import launch_shell
from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.env import JMP_LEASE
from jumpstarter.config.exporter import ExporterConfigV1Alpha1
from jumpstarter.driver import Driver
from jumpstarter.exporter.session import Session

pytestmark = pytest.mark.anyio


def _make_lease(
    name: str,
    client: str = "test-client",
    effective_shared_with: tuple[str, ...] = (),
    effective_end_time: datetime | None = None,
) -> Lease:
    return Lease(
        namespace="default",
        name=name,
        selector="",
        exporter_name=None,
        duration=timedelta(minutes=30),
        effective_duration=None,
        begin_time=datetime.now(tz=UTC),
        client=client,
        exporter="test-exporter",
        conditions=[],
        effective_begin_time=None,
        effective_end_time=effective_end_time,
        effective_shared_with=list(effective_shared_with),
    )


def _make_lease_list(names: list[str]) -> LeaseList:
    return LeaseList(
        leases=[_make_lease(n) for n in names],
        next_page_token=None,
    )


class _DummyConfig:
    def __init__(self):
        self.captured = None
        self.token = None

    @asynccontextmanager
    async def lease_async(
        self, selector, exporter_name, lease_name, duration, portal,
        acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
    ):
        self.captured = (selector, exporter_name, lease_name, duration, acquisition_timeout)
        m = Mock()
        m.retry_timeout = 0.0
        yield m


def test_shell_passes_exporter_name_to_lease_async():
    config = _DummyConfig()

    with patch(
        "jumpstarter_cli.shell._run_shell_with_lease_async",
        new=AsyncMock(return_value=0),
    ):
        exit_code = anyio.run(
            _shell_with_signal_handling,
            config,
            None,
            "laptop-test-exporter",
            None,
            timedelta(minutes=1),
            False,
            (),
            None,
        )

    assert exit_code == 0
    assert config.captured is not None
    assert config.captured[1] == "laptop-test-exporter"


def test_shell_attaches_client_telemetry():
    config = _DummyConfig()

    with (
        patch(
            "jumpstarter_cli.shell.attach_client_telemetry",
            new=AsyncMock(return_value=None),
        ) as mock_attach,
        patch(
            "jumpstarter_cli.shell._run_shell_with_lease_async",
            new=AsyncMock(return_value=0),
        ),
    ):
        exit_code = anyio.run(
            _shell_with_signal_handling,
            config,
            None,
            "laptop-test-exporter",
            None,
            timedelta(minutes=1),
            False,
            (),
            None,
        )

    assert exit_code == 0
    mock_attach.assert_awaited()


async def test_shell_closes_telemetry_when_the_shell_times_out():
    telemetry = Mock()
    telemetry.run = AsyncMock()
    telemetry.aclose = AsyncMock()
    config = _DummyConfig()

    async def boom(*_args):
        raise TimeoutError("shell timeout")

    with (
        patch(
            "jumpstarter_cli.shell.attach_client_telemetry",
            new=AsyncMock(return_value=telemetry),
        ),
        patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=boom),
        pytest.raises(ExceptionGroup) as raised,
    ):
        await _shell_with_signal_handling(
            config,
            None,
            "laptop-test-exporter",
            None,
            timedelta(minutes=1),
            False,
            (),
            None,
        )

    assert any(isinstance(exc, TimeoutError) for exc in raised.value.exceptions)
    telemetry.aclose.assert_awaited()


async def test_shell_warns_when_expired_token_prevents_cleanup_on_normal_exit():
    lease = Mock()
    lease.release = True
    lease.name = "expired-lease"
    lease.lease_ended = False
    lease.lease_transferred = False
    lease.retry_timeout = 0.0

    config = _DummyConfig()

    @asynccontextmanager
    async def lease_async(
        selector, exporter_name, lease_name, duration, portal,
        acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
    ):
        yield lease

    config.lease_async = lease_async

    async def fake_monitor(_config, _lease, _cancel_scope, token_state=None):
        if token_state is not None:
            token_state["expired_unrecovered"] = True

    async def fake_run_shell(*_args):
        await anyio.lowlevel.checkpoint()
        return 0

    with (
        patch("jumpstarter_cli.shell._monitor_token_expiry", side_effect=fake_monitor),
        patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run_shell),
        patch("jumpstarter_cli.shell._warn_about_expired_token") as mock_warn,
    ):
        exit_code = await _shell_with_signal_handling(
            config,
            None,
            None,
            None,
            timedelta(minutes=1),
            False,
            (),
            None,
        )

    assert exit_code == 0
    mock_warn.assert_called_once_with("expired-lease", None)


def test_shell_requires_selector_or_name_when_no_leases():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=_make_lease_list([]))
    with pytest.raises(click.UsageError, match="no active leases found"):
        assert shell.callback is not None
        shell.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
            config=config,
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )


def test_shell_allows_existing_lease_name_without_selector_or_name():
    with (
        patch("jumpstarter_cli.shell.anyio.run", return_value=0),
        patch("jumpstarter_cli.shell.sys.exit") as mock_exit,
    ):
        assert shell.callback is not None
        inspect.unwrap(shell.callback)(
            config=Mock(spec=ClientConfigV1Alpha1),
            command=(),
            lease_name="existing-lease",
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )

    mock_exit.assert_called_once_with(0)


def test_shell_auto_connects_single_lease():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    with (
        patch("jumpstarter_cli.shell.anyio.run", side_effect=["my-only-lease", 0]) as mock_run,
        patch("jumpstarter_cli.shell.sys.exit") as mock_exit,
    ):
        assert shell.callback is not None
        shell.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
            config=config,
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )

    resolve_call_args = mock_run.call_args_list[0]
    assert resolve_call_args[0][0] is _resolve_lease_from_active_async
    assert resolve_call_args[0][1] is config
    shell_call_args = mock_run.call_args_list[1]
    assert shell_call_args[0][4] == "my-only-lease"
    mock_exit.assert_called_once_with(0)


def test_shell_no_leases_shows_guidance():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=_make_lease_list([]))
    with pytest.raises(click.UsageError, match="no active leases found"):
        assert shell.callback is not None
        shell.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
            config=config,
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )
    config.list_leases.assert_called_once_with(only_active=True)


def test_shell_multi_lease_tty_picker():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=_make_lease_list(["lease-a", "lease-b", "lease-c"]))
    with (
        patch("jumpstarter_cli.shell.sys.stdin") as mock_stdin,
        patch("jumpstarter_cli.shell.click.prompt", return_value=2),
    ):
        mock_stdin.isatty.return_value = True
        selected = anyio.run(_resolve_lease_from_active_async, config)

    assert selected == "lease-b"
    config.list_leases.assert_called_once_with(only_active=True)


def test_shell_multi_lease_no_tty_error():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=_make_lease_list(["lease-a", "lease-b"]))
    with (
        patch("jumpstarter_cli.shell.sys.stdin") as mock_stdin,
        pytest.raises(click.UsageError, match="lease-a"),
    ):
        mock_stdin.isatty.return_value = False
        assert shell.callback is not None
        shell.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
            config=config,
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )


def test_shell_filters_leases_by_current_client():
    other_user_lease = _make_lease("other-user-lease", client="other-client")
    my_lease = _make_lease("my-lease", client="test-client")
    lease_list = LeaseList(leases=[other_user_lease, my_lease], next_page_token=None)
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=lease_list)

    selected = anyio.run(_resolve_lease_from_active_async, config)
    assert selected == "my-lease"
    config.list_leases.assert_called_once_with(only_active=True)


def test_shell_no_own_leases_among_others():
    other_lease = _make_lease("other-lease", client="other-client")
    lease_list = LeaseList(leases=[other_lease], next_page_token=None)
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=lease_list)
    with pytest.raises(click.UsageError, match="no active leases found"):
        assert shell.callback is not None
        shell.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
            config=config,
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )


def test_shell_allows_env_lease_without_selector_or_name():
    with (
        patch("jumpstarter_cli.shell.anyio.run", return_value=0),
        patch("jumpstarter_cli.shell.sys.exit") as mock_exit,
        patch.dict("os.environ", {JMP_LEASE: "existing-lease"}, clear=False),
    ):
        assert shell.callback is not None
        inspect.unwrap(shell.callback)(
            config=Mock(spec=ClientConfigV1Alpha1),
            command=(),
            lease_name=None,
            selector=None,
            exporter_name=None,
            duration=timedelta(minutes=1),
            exporter_logs=False,
            allow_disabled=False,
            acquisition_timeout=None,
            retry_timeout=None,
            dial_timeout=None,
            tls_grpc_address=None,
            tls_grpc_insecure=False,
            passphrase=None,
        )

    mock_exit.assert_called_once_with(0)


def test_resolve_lease_handles_async_list_leases():
    config = Mock(spec=ClientConfigV1Alpha1)
    config.metadata = type("Metadata", (), {"name": "test-client"})()
    config.list_leases = AsyncMock(return_value=_make_lease_list(["async-lease"]))

    selected = anyio.run(_resolve_lease_from_active_async, config)
    assert selected == "async-lease"
    config.list_leases.assert_called_once_with(only_active=True)


def _make_expired_jwt() -> str:
    """Create a JWT with an exp claim in the past (no signature verification needed)."""

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = b64url(json.dumps({"exp": int(time.time()) - 3600, "iss": "https://example.com"}).encode())
    sig = b64url(b"fakesig")
    return f"{header}.{payload}.{sig}"


def _make_valid_jwt() -> str:
    """Create a JWT with an exp claim in the future (no signature verification needed)."""

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = b64url(json.dumps({"exp": int(time.time()) + 3600, "iss": "https://example.com"}).encode())
    sig = b64url(b"fakesig")
    return f"{header}.{payload}.{sig}"


def test_expired_token_triggers_reauth():
    config = _DummyConfig()
    config.token = _make_expired_jwt()

    def _login_side_effect(cfg):
        # Simulate successful re-authentication by updating the token
        cfg.token = _make_valid_jwt()

    login_mock = Mock(side_effect=_login_side_effect)

    @handle_exceptions_with_reauthentication(login_mock)
    def run_shell():
        anyio.run(
            _shell_with_signal_handling,
            config,
            "board-type=virtual",
            None,
            None,
            timedelta(minutes=1),
            False,
            (),
            None,
        )

    with patch(
        "jumpstarter_cli.shell._run_shell_with_lease_async",
        new=AsyncMock(return_value=0),
    ):
        run_shell()  # Should succeed after retry — no exception raised

    login_mock.assert_called_once_with(config)


def _make_config(token="tok", refresh_token="rt", path="/tmp/config.yaml"):
    """Create a mock config with sensible defaults."""
    config = Mock()
    config.token = token
    config.refresh_token = refresh_token
    config.path = path
    config.channel = AsyncMock(return_value=Mock(name="new_channel"))
    return config


def _make_mock_lease():
    """Create a mock lease with a refresh_channel method."""
    lease = Mock()
    lease.refresh_channel = Mock()
    return lease


class TestUpdateLeaseChannel:
    async def test_updates_channel_on_lease(self):
        config = _make_config()
        lease = _make_mock_lease()

        await _update_lease_channel(config, lease)

        config.channel.assert_awaited_once()
        lease.refresh_channel.assert_called_once_with(config.channel.return_value)

    async def test_noop_when_lease_is_none(self):
        config = _make_config()

        await _update_lease_channel(config, None)

        config.channel.assert_not_awaited()


class TestTryRefreshToken:
    async def test_returns_false_when_no_refresh_token(self):
        config = _make_config(refresh_token=None)
        assert await _try_refresh_token(config, _make_mock_lease()) is False

    async def test_returns_false_when_refresh_token_is_empty(self):
        config = _make_config(refresh_token="")
        assert await _try_refresh_token(config, _make_mock_lease()) is False

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.Config")
    @patch("jumpstarter_cli.shell.decode_jwt_issuer", return_value="https://issuer")
    async def test_successful_refresh(self, _mock_issuer, mock_oidc_cls, mock_save):
        config = _make_config()
        lease = _make_mock_lease()

        mock_oidc = AsyncMock()
        mock_oidc.refresh_token_grant.return_value = {
            "access_token": "new_tok",
            "refresh_token": "new_rt",
        }
        mock_oidc_cls.return_value = mock_oidc

        result = await _try_refresh_token(config, lease)

        assert result is True
        assert config.token == "new_tok"
        assert config.refresh_token == "new_rt"
        lease.refresh_channel.assert_called_once()
        mock_save.save.assert_called_once()

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.Config")
    @patch("jumpstarter_cli.shell.decode_jwt_issuer", return_value="https://issuer")
    async def test_successful_refresh_without_new_refresh_token(self, _mock_issuer, mock_oidc_cls, _mock_save):
        config = _make_config()
        lease = _make_mock_lease()

        mock_oidc = AsyncMock()
        mock_oidc.refresh_token_grant.return_value = {
            "access_token": "new_tok",
            # No refresh_token in response
        }
        mock_oidc_cls.return_value = mock_oidc

        result = await _try_refresh_token(config, lease)

        assert result is True
        assert config.token == "new_tok"
        assert config.refresh_token == "rt"  # unchanged

    @patch("jumpstarter_cli.shell.decode_jwt_issuer", side_effect=ValueError("bad jwt"))
    async def test_rollback_on_failure(self, _mock_issuer):
        config = _make_config(token="original_tok", refresh_token="original_rt")
        lease = _make_mock_lease()

        result = await _try_refresh_token(config, lease)

        assert result is False
        assert config.token == "original_tok"
        assert config.refresh_token == "original_rt"
        lease.refresh_channel.assert_not_called()

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.Config")
    @patch("jumpstarter_cli.shell.decode_jwt_issuer", return_value="https://issuer")
    async def test_save_failure_does_not_fail_refresh(self, _mock_issuer, mock_oidc_cls, mock_save, caplog):
        """Disk save is best-effort; refresh should still succeed."""
        config = _make_config()
        lease = _make_mock_lease()

        mock_oidc = AsyncMock()
        mock_oidc.refresh_token_grant.return_value = {
            "access_token": "new_tok",
        }
        mock_oidc_cls.return_value = mock_oidc
        mock_save.save.side_effect = OSError("disk full")

        with caplog.at_level(logging.WARNING):
            result = await _try_refresh_token(config, lease)

        assert result is True
        assert config.token == "new_tok"
        assert "Failed to save refreshed token to disk" in caplog.text


class TestTryReloadTokenFromDisk:
    async def test_returns_false_when_no_path(self):
        config = _make_config(path=None)
        assert await _try_reload_token_from_disk(config, _make_mock_lease()) is False

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds", return_value=3600)
    async def test_successful_reload(self, _mock_remaining, mock_client_cfg):
        config = _make_config(token="old_tok", refresh_token="old_rt")
        lease = _make_mock_lease()

        disk_config = Mock()
        disk_config.token = "disk_tok"
        disk_config.refresh_token = "disk_rt"
        mock_client_cfg.from_file.return_value = disk_config

        result = await _try_reload_token_from_disk(config, lease)

        assert result is True
        assert config.token == "disk_tok"
        assert config.refresh_token == "disk_rt"
        lease.refresh_channel.assert_called_once()

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds", return_value=3600)
    async def test_clears_refresh_token_when_disk_has_none(self, _mock_remaining, mock_client_cfg):
        """If disk config has no refresh token, in-memory refresh token must be cleared."""
        config = _make_config(token="old_tok", refresh_token="stale_rt")
        lease = _make_mock_lease()

        disk_config = Mock()
        disk_config.token = "disk_tok"
        disk_config.refresh_token = None
        mock_client_cfg.from_file.return_value = disk_config

        result = await _try_reload_token_from_disk(config, lease)

        assert result is True
        assert config.token == "disk_tok"
        assert config.refresh_token is None

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    async def test_returns_false_when_disk_token_is_same(self, mock_client_cfg):
        config = _make_config(token="same_tok")
        disk_config = Mock()
        disk_config.token = "same_tok"
        mock_client_cfg.from_file.return_value = disk_config

        result = await _try_reload_token_from_disk(config, _make_mock_lease())

        assert result is False

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds", return_value=-10)
    async def test_returns_false_when_disk_token_is_expired(self, _mock_remaining, mock_client_cfg):
        config = _make_config(token="old_tok")
        disk_config = Mock()
        disk_config.token = "disk_tok"
        mock_client_cfg.from_file.return_value = disk_config

        result = await _try_reload_token_from_disk(config, _make_mock_lease())

        assert result is False
        assert config.token == "old_tok"  # unchanged

    @patch("jumpstarter_cli.shell.ClientConfigV1Alpha1")
    async def test_rollback_on_file_error(self, mock_client_cfg):
        config = _make_config(token="orig_tok", refresh_token="orig_rt")
        mock_client_cfg.from_file.side_effect = FileNotFoundError("gone")

        result = await _try_reload_token_from_disk(config, _make_mock_lease())

        assert result is False
        assert config.token == "orig_tok"
        assert config.refresh_token == "orig_rt"


class TestAttemptTokenRecovery:
    @patch("jumpstarter_cli.shell._try_reload_token_from_disk", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._try_refresh_token", new_callable=AsyncMock)
    async def test_returns_message_on_oidc_success(self, mock_refresh, mock_disk):
        mock_refresh.return_value = True

        result = await _attempt_token_recovery(Mock(), Mock())

        assert result == "Token refreshed automatically."
        mock_disk.assert_not_awaited()  # should not fall through

    @patch("jumpstarter_cli.shell._try_reload_token_from_disk", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._try_refresh_token", new_callable=AsyncMock)
    async def test_falls_back_to_disk_reload(self, mock_refresh, mock_disk):
        mock_refresh.return_value = False
        mock_disk.return_value = True

        result = await _attempt_token_recovery(Mock(), Mock())

        assert result == "Token reloaded from login."

    @patch("jumpstarter_cli.shell._try_reload_token_from_disk", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._try_refresh_token", new_callable=AsyncMock)
    async def test_returns_none_when_all_fail(self, mock_refresh, mock_disk):
        mock_refresh.return_value = False
        mock_disk.return_value = False

        result = await _attempt_token_recovery(Mock(), Mock())

        assert result is None


class TestWarnRefreshFailed:
    @patch("jumpstarter_cli.shell.click")
    def test_warns_yellow_when_time_remaining(self, mock_click):
        _warn_refresh_failed(300)
        mock_click.style.assert_called_once()
        _, kwargs = mock_click.style.call_args
        assert kwargs["fg"] == "yellow"

    @patch("jumpstarter_cli.shell.click")
    def test_warns_red_when_expired(self, mock_click):
        _warn_refresh_failed(-10)
        mock_click.style.assert_called_once()
        _, kwargs = mock_click.style.call_args
        assert kwargs["fg"] == "red"


class TestMonitorTokenExpiry:
    async def test_returns_immediately_when_no_token(self):
        config = Mock(spec=[])  # no token attribute
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, None, cancel_scope)
        # Should return without error

    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds", return_value=None)
    async def test_returns_when_remaining_is_none(self, _mock_remaining, _mock_sleep):
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, None, cancel_scope)

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._attempt_token_recovery", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_refreshes_when_below_threshold(self, mock_remaining, mock_recovery, mock_sleep, mock_click):
        # First call: below threshold; second call: raise to exit
        mock_remaining.side_effect = [60, Exception("done")]
        mock_recovery.return_value = "Token refreshed automatically."
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        mock_recovery.assert_awaited_once()
        # Should print the green success message
        mock_click.echo.assert_called()

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._attempt_token_recovery", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_warns_when_refresh_fails(self, mock_remaining, mock_recovery, mock_sleep, mock_click):
        mock_remaining.side_effect = [60, Exception("done")]
        mock_recovery.return_value = None  # all recovery failed
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        mock_recovery.assert_awaited_once()

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_warns_within_expiry_window(self, mock_remaining, mock_sleep, mock_click):
        from jumpstarter_cli_common.oidc import TOKEN_EXPIRY_WARNING_SECONDS

        # First iteration: within warning window but above refresh threshold
        # Second iteration: exit via exception
        mock_remaining.side_effect = [
            TOKEN_EXPIRY_WARNING_SECONDS - 10,
            Exception("done"),
        ]
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        # Verify warning was echoed
        mock_click.echo.assert_called()
        args = mock_click.style.call_args
        assert "auto-refresh" in args[0][0]

    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds", return_value=500)
    async def test_sleeps_30s_when_above_threshold(self, _mock_remaining, mock_sleep):
        # Exit after one loop via cancel_called
        call_count = 0

        def check_cancelled():
            nonlocal call_count
            call_count += 1
            return call_count > 1

        config = _make_config()

        class _CancelScope(Mock):
            cancel_called = property(lambda self: check_cancelled())

        cancel_scope = _CancelScope()

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        mock_sleep.assert_awaited_with(30)

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._attempt_token_recovery", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_sleeps_5s_when_below_threshold(self, mock_remaining, mock_recovery, mock_sleep, _mock_click):
        mock_remaining.side_effect = [60, Exception("done")]
        mock_recovery.return_value = None
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        mock_sleep.assert_awaited_with(5)

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._attempt_token_recovery", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_does_not_cancel_scope_on_expiry(self, mock_remaining, mock_recovery, mock_sleep, _mock_click):
        """The monitor must never cancel the scope - the shell stays alive."""
        mock_remaining.side_effect = [60, Exception("done")]
        mock_recovery.return_value = None
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope)

        cancel_scope.cancel.assert_not_called()

    @patch("jumpstarter_cli.shell.click")
    @patch("jumpstarter_cli.shell.anyio.sleep", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell._attempt_token_recovery", new_callable=AsyncMock)
    @patch("jumpstarter_cli.shell.get_token_remaining_seconds")
    async def test_warns_red_when_token_transitions_to_expired(
        self, mock_remaining, mock_recovery, mock_sleep, mock_click
    ):
        """After a yellow 'approaching expiry' warning, a red 'expired' warning
        must still appear when the token actually crosses zero."""
        mock_remaining.side_effect = [60, -5, Exception("done")]
        mock_recovery.return_value = None  # all recovery fails
        config = _make_config()
        cancel_scope = Mock(cancel_called=False)
        token_state = {"expired_unrecovered": False}

        await _monitor_token_expiry(config, _make_mock_lease(), cancel_scope, token_state)

        warn_calls = mock_click.style.call_args_list
        # Find the yellow warning (remaining > 0)
        yellow_calls = [c for c in warn_calls if c[1].get("fg") == "yellow"]
        # Find the red warning (remaining <= 0)

        red_calls = [c for c in warn_calls if c[1].get("fg") == "red"]
        assert len(yellow_calls) >= 1, "Expected yellow warning for near-expiry"
        assert len(red_calls) >= 1, "Expected red warning for actual expiry"
        assert token_state["expired_unrecovered"] is True


class _FakeStatusMonitor:
    """Minimal stand-in for StatusMonitor in shell tests."""

    def __init__(self, statuses=None, connection_lost=False, previous_status=None, status_message=""):
        self._statuses = list(statuses or [ExporterStatus.LEASE_READY])
        self._connection_lost = connection_lost
        self._previous_status = previous_status
        self._status_message = status_message
        self._get_status_unsupported = False
        self.end_session_called = False

    @property
    def current_status(self):
        return self._statuses[0] if self._statuses else None

    @property
    def previous_status(self):
        return self._previous_status

    @property
    def status_message(self):
        return self._status_message

    @property
    def connection_lost(self):
        return self._connection_lost

    async def wait_for_any_of(self, targets, timeout=None):
        for s in self._statuses:
            if s in targets:
                return s
        return None


def _make_shell_lease(
    *,
    release=True,
    lease_ended=False,
    lease_revoked=False,
    name="test-lease",
    client_name="test-client",
    held_by="test-client",
    ended_at=None,
    get_error=None,
):
    """Build a mock lease suitable for _run_shell_with_lease_async tests.

    lease_ended and lease_revoked are what the lease and shared-access monitors
    last saw. held_by and ended_at are what the controller reports now, which
    can be a poll interval ahead of them; get_error makes the controller unreachable.
    """
    lease = Mock()
    lease.release = release
    lease.name = name
    lease.lease_ended = lease_ended
    lease.lease_revoked = lease_revoked
    lease.lease_transferred = False
    lease.client_name = client_name
    lease.get = AsyncMock(
        return_value=_make_lease(name, client=held_by, effective_end_time=ended_at),
        side_effect=get_error,
    )
    lease.portal = Mock()
    lease.allow = []
    lease.unsafe = False
    lease.exporter_name = "test-exporter"
    lease.lease_ending_callback = None
    lease.check_ended = MethodType(ClientLease.check_ended, lease)
    lease._notify_lease_ending = MethodType(ClientLease._notify_lease_ending, lease)

    @asynccontextmanager
    async def serve_unix_async():
        yield "/tmp/fake.sock"

    @asynccontextmanager
    async def monitor_async():
        yield

    lease.serve_unix_async = serve_unix_async
    lease.monitor_async = monitor_async
    return lease


def _build_fake_client(monitor, get_status_return=None, end_session_return=True):
    """Build a mock client wired to *monitor*."""
    client = AsyncMock()
    client.get_status_async.return_value = get_status_return
    client.end_session_async.return_value = end_session_return

    @asynccontextmanager
    async def log_stream_async(show_all_logs=False):
        yield

    @asynccontextmanager
    async def status_monitor_async(poll_interval=0.3):
        yield monitor

    client.log_stream_async = log_stream_async
    client.status_monitor_async = status_monitor_async
    return client


@asynccontextmanager
async def _fake_client_from_path_ctx(client):
    """Wraps a pre-built client in an async context manager for patching client_from_path."""
    yield client


@asynccontextmanager
async def _unresponsive_controller():
    """A channel to a gRPC server that accepts every call and never answers, as a hung controller."""

    class _Hang(grpc.GenericRpcHandler):
        def service(self, handler_call_details):
            async def hang(request, context):
                # Outlasts every timeout under test, but ends if a deadline goes missing
                await anyio.sleep(40)
                await context.abort(grpc.StatusCode.UNAVAILABLE, "unresponsive controller gave up")

            return grpc.unary_unary_rpc_method_handler(hang)

    server = grpc.aio.server()
    server.add_generic_rpc_handlers((_Hang(),))
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield channel
    finally:
        await channel.close()
        await server.stop(grace=None)


class TestRunShellWithLeaseAsync:
    # EndSession runs the afterLease hook on whatever lease the exporter serves,
    # so a lease transferred away would get its new owner's hook run early.
    @pytest.mark.parametrize(
        "no_longer_held",
        [
            {"lease_ended": True},
            {"lease_revoked": True},
            # The owner transferred the lease and exited before the monitors polled
            {"held_by": "bob"},
            {"ended_at": datetime(2026, 1, 1, tzinfo=UTC)},
            # Unconfirmed is not confirmed: the exporter runs the hook when the lease ends
            {"get_error": ConnectionError("controller unreachable")},
            {"client_name": ""},
        ],
        ids=[
            "lease-ended",
            "access-lost",
            "transferred-unnoticed",
            "ended-unnoticed",
            "controller-unreachable",
            "no-client-name",
        ],
    )
    async def test_skips_after_lease_hook_when_lease_no_longer_held(self, no_longer_held):
        monitor = _FakeStatusMonitor()
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        lease = _make_shell_lease(release=True, **no_longer_held)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", return_value=42),
        ):
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 42
        client.end_session_async.assert_not_called()

    async def test_connection_lost_during_before_lease_hook_is_unreachable(self):
        monitor = _FakeStatusMonitor(statuses=[ExporterStatus.BEFORE_LEASE_HOOK], connection_lost=True)
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.BEFORE_LEASE_HOOK)
        lease = _make_shell_lease()
        run_shell = Mock(return_value=0)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", run_shell),
            pytest.raises(ExporterUnreachableError),
        ):
            await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        run_shell.assert_not_called()

    async def test_calls_end_session_when_controller_confirms_lease_is_held(self):
        monitor = _FakeStatusMonitor(statuses=[ExporterStatus.LEASE_READY, ExporterStatus.AVAILABLE])
        client = _build_fake_client(
            monitor,
            get_status_return=ExporterStatus.LEASE_READY,
            end_session_return=True,
        )
        lease = _make_shell_lease(release=True)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", return_value=0) as run_shell,
        ):
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 0
        client.end_session_async.assert_called_once()
        # The connected client reaches the shell, to snapshot `j` for completion
        assert run_shell.call_args.args[-1] is client

    async def test_unresponsive_controller_times_out_the_ownership_check_not_the_session(self, monkeypatch):
        """A controller that stops answering at the ownership check counts as no.

        The check must time out on its own. Cancelling a hung grpc.aio call from
        an anyio scope raised a CancelledError anyio did not recognize, which
        cancelled the whole session: the shell exited 2, not with its command's code.
        """
        monkeypatch.setattr("jumpstarter_cli.shell._LEASE_CHECK_TIMEOUT_SECONDS", 0.2)
        monitor = _FakeStatusMonitor()
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        lease = _make_shell_lease(release=True)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        async with _unresponsive_controller() as channel:
            controller = object.__new__(ClientLease)  # the real Lease.get, against the hung controller
            controller.channel, controller.namespace, controller.name = channel, "default", "test-lease"
            lease.get = controller.get
            with (
                patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
                patch("jumpstarter_cli.shell._run_shell_only", return_value=42),
                anyio.fail_after(10),
            ):
                exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 42
        client.end_session_async.assert_not_called()

    @pytest.mark.parametrize(
        ("previous_status", "status_message", "warnings"),
        [
            (
                ExporterStatus.AFTER_LEASE_HOOK_FAILED,
                "Exporter shutting down due to afterLease hook failure",
                ["Warning: Exporter shutting down due to afterLease hook failure"],
            ),
            (ExporterStatus.AFTER_LEASE_HOOK, "Exporter shutting down", []),
            (ExporterStatus.AVAILABLE, "Exporter shutting down", []),
        ],
        ids=["hook-failed", "hook-running", "exporter-available"],
    )
    async def test_exporter_offline_ends_after_lease_wait_with_exit_code(
        self, previous_status, status_message, warnings, capsys, caplog
    ):
        """An exporter that goes OFFLINE ends the afterLease wait with the command's exit code.

        With on_failure=exit the exporter reports AFTER_LEASE_HOOK_FAILED and
        OFFLINE back to back, and an exitOnLeaseEnd exporter reports AVAILABLE
        and OFFLINE; either then waits for the lease to be released before it
        exits. The status before OFFLINE can come and go between two polls,
        and waiting on for it ran out the full afterLease timeout. Only
        AFTER_LEASE_HOOK_FAILED before OFFLINE is reported, as a warning: an
        exitOnLeaseEnd exporter need not report AVAILABLE before it leaves.
        """
        monitor = _FakeStatusMonitor(
            statuses=[ExporterStatus.LEASE_READY, ExporterStatus.OFFLINE],
            previous_status=previous_status,
            status_message=status_message,
        )
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        lease = _make_shell_lease(release=True, lease_ended=False)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", return_value=42),
            caplog.at_level(logging.WARNING),
        ):
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 42
        assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("Warning:")] == warnings
        assert "Timeout waiting for afterLease hook" not in caplog.text

    async def test_unreachable_after_shell_exit_returns_exit_code(self):
        """An exporter lost while the user is at the prompt must not trigger a reconnect.

        The failure surfaces from the listener task group, but the shell runs in
        a thread that cannot be cancelled, so it only lands once the user exits.
        By then the session is over and the exit code is the right answer.
        """
        monitor = _FakeStatusMonitor()
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        lease = _make_shell_lease(release=True, lease_ended=False)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def serve_unix_async():
            # Mirrors TemporaryUnixListener: a connection handler that raises
            # cancels the body and surfaces as a group at teardown.
            async with anyio.create_task_group() as tg:

                async def failing_handler():
                    await anyio.sleep(0.05)
                    raise ExporterUnreachableError("Per-connection Dial failed for test-exporter")

                tg.start_soon(failing_handler)
                yield "/tmp/fake.sock"

        lease.serve_unix_async = serve_unix_async

        def slow_shell(*_a, **_kw):
            time.sleep(0.3)
            return 42

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", side_effect=slow_shell),
        ):
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 42

    async def test_unreachable_before_shell_starts_propagates(self):
        """An exporter that never answers must still reach the caller's retry loop."""
        monitor = _FakeStatusMonitor()
        client = _build_fake_client(monitor)
        client.get_status_async.side_effect = grpc.aio.AioRpcError(
            code=grpc.StatusCode.UNAVAILABLE,
            initial_metadata=grpc.aio.Metadata(),
            trailing_metadata=grpc.aio.Metadata(),
            details="exporter offline",
        )
        lease = _make_shell_lease(release=True, lease_ended=False)
        cancel_scope = Mock(cancel_called=False)

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", return_value=0) as run_shell,
            pytest.raises(ExporterUnreachableError),
        ):
            await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        run_shell.assert_not_called()

    @staticmethod
    async def _run_shell_ending_lease_then_failing(teardown_error):
        """The shell exits 3 as the lease ends, then the session fails with *teardown_error*."""
        monitor = _FakeStatusMonitor()
        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        lease = _make_shell_lease()

        def run_shell(*_a, **_kw):
            lease.lease_ended = True
            return 3

        @asynccontextmanager
        async def failing_serve_unix_async():
            yield "/tmp/fake.sock"
            raise BaseExceptionGroup("teardown", [teardown_error])

        lease.serve_unix_async = failing_serve_unix_async

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", side_effect=run_shell),
        ):
            return await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

    async def test_keeps_exit_code_when_session_fails_after_lease_ended(self):
        assert await self._run_shell_ending_lease_then_failing(RuntimeError("stream reset")) == 3

    async def test_reports_offline_exporter_after_lease_ended(self):
        with pytest.raises(BaseExceptionGroup) as exc_info:
            await self._run_shell_ending_lease_then_failing(ExporterOfflineError("afterLease hook failed"))

        assert find_exception_in_group(exc_info.value, ExporterOfflineError) is not None

    async def test_available_status_probe_with_lease_ended_race(self):
        """When lease expires during the probe (race condition), AVAILABLE
        should not be treated as connection loss."""
        monitor = _FakeStatusMonitor()
        lease = _make_shell_lease(release=True, lease_ended=False)
        cancel_scope = Mock(cancel_called=False)

        call_count = 0

        async def get_status_race():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return ExporterStatus.LEASE_READY
            lease.lease_ended = True
            return ExporterStatus.AVAILABLE

        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        client.get_status_async = get_status_race

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        with (
            patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
            patch("jumpstarter_cli.shell._run_shell_only", return_value=0),
        ):
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)

        assert exit_code == 0
        assert not monitor._connection_lost

    async def test_probe_cancelled_when_connection_lost(self):
        """Probe blocks while connection_lost is False, then unblocks
        once the monitor marks connection as lost."""
        monitor = _FakeStatusMonitor()
        lease = _make_shell_lease(release=True, lease_ended=False)
        cancel_scope = Mock(cancel_called=False)

        initial_done = anyio.Event()

        async def get_status_blocks_on_probe():
            if not initial_done.is_set():
                initial_done.set()
                return ExporterStatus.LEASE_READY
            await anyio.sleep(math.inf)

        client = _build_fake_client(monitor, get_status_return=ExporterStatus.LEASE_READY)
        client.get_status_async = get_status_blocks_on_probe

        @asynccontextmanager
        async def fake_client_from_path(*_a, **_kw):
            yield client

        function_returned = anyio.Event()

        async def run_shell():
            nonlocal exit_code
            with (
                patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
                patch("jumpstarter_cli.shell._run_shell_only", return_value=0),
            ):
                exit_code = await _run_shell_with_lease_async(lease, False, None, (), cancel_scope)
            function_returned.set()

        async def flip_connection_lost():
            await anyio.sleep(5)
            assert not function_returned.is_set(), "probe returned while connection_lost was False"
            monitor._connection_lost = True

        exit_code = -1
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_shell)
                tg.start_soon(flip_connection_lost)

        assert exit_code == 0
        assert monitor._connection_lost
        client.end_session_async.assert_not_called()


def _lease_reporting(*replies, transferred=False, **lease_kwargs):
    lease = _make_shell_lease(**lease_kwargs)
    lease.lease_transferred = transferred
    lease.svc.GetExporter = AsyncMock(
        side_effect=[reply if isinstance(reply, Exception) else SimpleNamespace(status=reply) for reply in replies]
    )
    return lease


class TestWaitForBeforeLeaseHook:
    @staticmethod
    @contextmanager
    def _session_timing_out(times=1):
        timeout = ExporterUnreachableError("Exporter did not respond to initial connection")
        session = AsyncMock(side_effect=[timeout] * times + [0])
        with (
            patch("jumpstarter_cli.shell._run_shell_session", session),
            patch("jumpstarter_cli.shell._BEFORE_LEASE_HOOK_POLL_SECONDS", 0),
            patch("jumpstarter_cli.shell._BEFORE_LEASE_HOOK_TIMEOUT_SECONDS", 1),
        ):
            yield session

    @pytest.mark.parametrize(
        "replies",
        [
            (ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.LEASE_READY),
            (ExporterStatus.BEFORE_LEASE_HOOK, RuntimeError("controller unreachable"), ExporterStatus.LEASE_READY),
            (ExporterStatus.LEASE_READY,),
        ],
        ids=["hook-ended", "status-unknown-during-hook", "hook-ended-before-first-read"],
    )
    async def test_connects_again_on_the_same_lease_after_the_hook(self, replies):
        lease = _lease_reporting(*replies)

        with self._session_timing_out() as session:
            exit_code = await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        assert exit_code == 0
        assert session.await_count == 2
        # Connects again only once a read reports the lease ready
        assert lease.svc.GetExporter.await_count == len(replies)

    @pytest.mark.parametrize(
        "replies",
        [
            (ExporterStatus.LEASE_READY, ExporterStatus.LEASE_READY),
            (ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.LEASE_READY) * 2,
        ],
        ids=["ready", "after-the-hook"],
    )
    async def test_connects_again_only_once(self, replies):
        lease = _lease_reporting(*replies)

        with self._session_timing_out(times=2) as session, pytest.raises(ExporterUnreachableError):
            await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        assert session.await_count == 2

    async def test_gives_up_on_a_hook_that_does_not_end(self):
        lease = _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK)

        with (
            self._session_timing_out() as session,
            patch("jumpstarter_cli.shell._BEFORE_LEASE_HOOK_TIMEOUT_SECONDS", 0),
            pytest.raises(ExporterOfflineError, match="Timeout waiting for beforeLease hook"),
        ):
            await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        assert session.await_count == 1

    @pytest.mark.parametrize(
        "lease",
        [
            lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.BEFORE_LEASE_HOOK_FAILED),
            lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK_FAILED, lease_ended=True),
        ],
        ids=["during-wait", "lease-already-ended"],
    )
    async def test_reports_a_failed_hook(self, lease):
        with self._session_timing_out() as session, pytest.raises(ExporterOfflineError, match="hook failed"):
            await _run_shell_with_lease_async(lease(), False, None, (), Mock(cancel_called=False))

        assert session.await_count == 1

    async def test_leases_again_when_the_exporter_goes_offline_during_the_hook(self, caplog):
        caplog.set_level(logging.WARNING)
        lease = _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.OFFLINE)

        with self._session_timing_out() as session, pytest.raises(ExporterUnreachableError):
            await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        assert session.await_count == 1
        assert "went offline during the beforeLease hook" in caplog.text

    @pytest.mark.parametrize(
        "lease, cancel_called",
        [
            (lambda: _lease_reporting(ExporterStatus.OFFLINE), False),
            (lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, lease_ended=True), False),
            (lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK), True),
            (lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, transferred=True), False),
            (lambda: Mock(spec=DirectLease), False),
            (lambda: _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.AVAILABLE), False),
            (lambda: _lease_reporting(RuntimeError("controller unreachable")), False),
        ],
        ids=[
            "not-in-hook",
            "lease-ended",
            "cancelled",
            "transferred",
            "direct-connection",
            "released-during-hook",
            "status-unknown",
        ],
    )
    async def test_gives_up_without_a_hook_to_wait_for(self, lease, cancel_called):
        with self._session_timing_out() as session, pytest.raises(ExporterUnreachableError):
            await _run_shell_with_lease_async(lease(), False, None, (), Mock(cancel_called=cancel_called))

        assert session.await_count == 1

    async def test_gives_up_when_the_lease_ends_during_the_hook(self):
        lease = _lease_reporting(ExporterStatus.BEFORE_LEASE_HOOK, ExporterStatus.BEFORE_LEASE_HOOK)
        lease.get.side_effect = [
            _make_lease("test-lease", client="test-client"),
            _make_lease("test-lease", client="test-client", effective_end_time=datetime.now(tz=UTC)),
        ]

        with self._session_timing_out() as session, pytest.raises(ExporterUnreachableError):
            await _run_shell_with_lease_async(lease, False, None, (), Mock(cancel_called=False))

        assert session.await_count == 1
        # The retry loop reads the flag instead of asking the controller again
        assert lease.lease_ended


class TestCancelIfConnectionLost:
    """Unit tests for _cancel_if_connection_lost helper."""

    async def test_returns_result_when_coro_completes(self):
        """When the coroutine completes normally, its result is returned."""
        monitor = _FakeStatusMonitor()

        async def quick_coro():
            return "ok"

        result = await _cancel_if_connection_lost(monitor, quick_coro())
        assert result == "ok"
        assert not monitor.connection_lost

    async def test_returns_none_when_connection_lost(self):
        """When connection_lost flips while the coroutine is blocked, returns None."""
        monitor = _FakeStatusMonitor()

        async def blocking_coro():
            await anyio.sleep(math.inf)

        async def flip_after_delay():
            await anyio.sleep(2)
            monitor._connection_lost = True

        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(flip_after_delay)
                result = await _cancel_if_connection_lost(monitor, blocking_coro())

        assert result is None


class TestShellWithSignalHandlingExceptionGroup:
    """Tests for _shell_with_signal_handling's outer BaseExceptionGroup handler.

    This handler catches exceptions from the lease context —
    i.e. unrecoverable task-group failures.  We patch _run_shell_with_lease_async
    directly to isolate this layer.
    """

    def _make_config_with_lease(self, lease):
        config = _DummyConfig()

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async
        return config

    async def test_exits_gracefully_when_lease_ended(self, capsys):
        """When the lease expired naturally, a task-group failure warns and exits with code 1."""
        lease = Mock()
        lease.release = True
        lease.name = "timeout-lease"
        lease.lease_ended = True
        lease.lease_transferred = False
        config = self._make_config_with_lease(lease)

        async def fake_run(*_):
            raise BaseExceptionGroup("test", [RuntimeError("simulated cancellation")])

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Warning: the lease ended before the command ran" in captured.err
        assert "Error" not in captured.err + captured.out

    async def test_raises_offline_error_when_lease_active_and_task_group_fails(self):
        """An active lease that hits a task-group failure surfaces ExporterOfflineError.

        _shell_with_signal_handling's outer create_task_group always wraps the raised
        exception in a BaseExceptionGroup (anyio behaviour).  The caller
        (handle_exceptions_with_reauthentication) unwraps it for the user, so we check
        that ExporterOfflineError is present inside the group.
        """
        from jumpstarter_cli_common.exceptions import find_exception_in_group

        lease = Mock()
        lease.release = True
        lease.name = "active-lease"
        lease.lease_ended = False
        lease.lease_transferred = False
        config = self._make_config_with_lease(lease)

        async def fake_run(*_):
            raise BaseExceptionGroup("test", [RuntimeError("connection broken")])

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
            pytest.raises(BaseExceptionGroup) as exc_info,
        ):
            await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert isinstance(exc_info.value, BaseExceptionGroup)
        offline_exc = find_exception_in_group(exc_info.value, ExporterOfflineError)
        assert offline_exc is not None
        assert "Connection to exporter lost" in str(offline_exc)


class TestRetryLoopTimeout:
    """Tests for the retry_timeout bounded retry in _shell_with_signal_handling."""

    async def test_retries_then_raises_on_timeout(self):
        """ExporterUnreachableError retries until retry_timeout expires, then raises."""
        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 0.3
        lease.lease_ended = False
        lease.lease_transferred = False
        lease.check_ended = AsyncMock(return_value=False)

        config = _DummyConfig()
        state = {"call_count": 0}

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async

        async def fake_run(*_):
            state["call_count"] += 1
            raise ExporterUnreachableError("exporter dead")

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
            pytest.raises((ExporterUnreachableError, BaseExceptionGroup)) as exc_info,
        ):
            await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        exc = exc_info.value
        if isinstance(exc, BaseExceptionGroup):
            from jumpstarter_cli_common.exceptions import find_exception_in_group

            exc = find_exception_in_group(exc, ExporterUnreachableError)
            assert exc is not None
        assert "after 0s of retrying" in str(exc)
        assert state["call_count"] >= 1

    async def test_retries_when_wrapped_in_exception_group(self):
        """ExporterUnreachableError wrapped in BaseExceptionGroup is also retried."""
        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 10.0
        lease.lease_ended = False
        lease.lease_transferred = False
        lease.check_ended = AsyncMock(return_value=False)

        config = _DummyConfig()
        state = {"call_count": 0}

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async

        async def fake_run(*_):
            state["call_count"] += 1
            if state["call_count"] < 3:
                raise BaseExceptionGroup(
                    "task group", [ExporterUnreachableError("exporter dead")]
                )
            return 0

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 0
        assert state["call_count"] == 3

    async def test_retry_succeeds_before_timeout(self):
        """ExporterUnreachableError retries and succeeds when exporter comes back."""
        state = {"call_count": 0}

        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 10.0
        lease.lease_ended = False
        lease.lease_transferred = False
        lease.check_ended = AsyncMock(return_value=False)

        config = _DummyConfig()

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async

        async def fake_run(*_):
            state["call_count"] += 1
            if state["call_count"] < 3:
                raise ExporterUnreachableError("exporter dead")
            return 0

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 0
        assert state["call_count"] == 3


class TestRetryLoopLeaseExpired:
    """Tests for lease expiry detection in the retry loop."""

    async def test_exits_cleanly_when_lease_ended_during_connection(self):
        """Retry loop should exit cleanly instead of retrying when lease has ended."""
        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 10.0
        lease.lease_ended = True
        lease.lease_transferred = False
        lease.check_ended = AsyncMock(return_value=True)

        config = _DummyConfig()
        state = {"call_count": 0}

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async

        async def fake_run(*_):
            state["call_count"] += 1
            raise ExporterUnreachableError("exporter dead")

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 1
        assert state["call_count"] == 1  # did not retry

    async def test_retries_normally_when_lease_not_ended(self):
        """Retry loop should continue retrying when lease has not ended."""
        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 10.0
        lease.lease_ended = False
        lease.lease_transferred = False
        lease.check_ended = AsyncMock(return_value=False)

        config = _DummyConfig()
        state = {"call_count": 0}

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async

        async def fake_run(*_):
            state["call_count"] += 1
            if state["call_count"] < 3:
                raise ExporterUnreachableError("exporter dead")
            return 0

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 0
        assert state["call_count"] == 3


def _write_exporter_config(tmp_path):
    path = tmp_path / "exporter.yaml"
    path.write_text(
        """apiVersion: jumpstarter.dev/v1alpha1
kind: ExporterConfig
metadata:
  namespace: default
  name: local
endpoint: ""
token: ""
export: {}
""",
        encoding="utf-8",
    )
    return path


@contextmanager
def _fake_serve_unix(self):
    yield "/tmp/fake.sock"


# CliRunner gives sys.stdin no fileno(), so the real Popen cannot run under it,
# and serving the config needs drivers this package does not depend on.
# launch_shell's own exit codes are covered in jumpstarter/common/utils_test.py.
@pytest.mark.parametrize("expected", [42, 1, 0, 137, 127])
def test_shell_exporter_config_propagates_exit_code(tmp_path, expected):
    config_path = _write_exporter_config(tmp_path)
    with (
        patch.object(ExporterConfigV1Alpha1, "serve_unix", _fake_serve_unix),
        patch("jumpstarter_cli.shell.launch_shell", return_value=expected) as launched,
    ):
        result = CliRunner().invoke(shell, ["--exporter-config", str(config_path), "--", "sh", "-c", "true"])
    assert launched.called
    assert result.exit_code == expected


@pytest.mark.parametrize(
    ("shell_path", "args", "connect"),
    [
        ("/bin/bash", [], True),
        ("/bin/bash", ["--", "true"], False),
        ("/usr/bin/zsh", [], False),
        ("/usr/bin/fish", [], False),
    ],
    ids=["bash", "command", "zsh", "fish"],
)
def test_shell_exporter_config_passes_a_local_client(tmp_path, monkeypatch, shell_path, args, connect):
    """An interactive local bash gets a client for `j` completion; nothing else uses one."""
    monkeypatch.setenv("SHELL", shell_path)
    config_path = _write_exporter_config(tmp_path)
    client = object()
    requested = []

    @contextmanager
    def fake_local_client(path, *, connect=True):
        requested.append((path, connect))
        yield client if connect else None

    with (
        patch.object(ExporterConfigV1Alpha1, "serve_unix", _fake_serve_unix),
        patch("jumpstarter_cli.shell._local_client", fake_local_client),
        patch("jumpstarter_cli.shell.launch_shell", return_value=0) as launched,
    ):
        result = CliRunner().invoke(shell, ["--exporter-config", str(config_path), *args])
    assert result.exit_code == 0
    assert requested == [("/tmp/fake.sock", connect)]
    assert launched.call_args.kwargs["client"] is (client if connect else None)


class _LocalDriver(Driver):
    @classmethod
    def client(cls):
        return "jumpstarter.client.DriverClient"


def test_local_client_connects_to_the_local_exporter():
    with Session(root_device=_LocalDriver()) as session, session.serve_unix() as path:
        session.update_status(ExporterStatus.LEASE_READY)
        with _local_client(str(path)) as client:
            assert client is not None
            assert client.uuid == session.root_device.uuid


def test_local_client_is_optional(tmp_path):
    with _local_client(str(tmp_path / "missing.sock"), connect=False) as client:
        assert client is None


def test_local_client_bounds_its_connection():
    """A local exporter that does not answer must not hold the shell back."""
    captured = {}

    def fake_client_from_path(*args, **kwargs):
        captured.update(kwargs)
        raise OSError("stop here")

    with (
        patch("jumpstarter_cli.shell.client_from_path", side_effect=fake_client_from_path),
        _local_client("/tmp/sock") as client,
    ):
        assert client is None
    assert captured["report_timeout"] == 5


def test_local_client_yields_none_when_it_cannot_connect(tmp_path):
    with (
        patch("jumpstarter_cli.shell.client_from_path", side_effect=OSError("no exporter")),
        _local_client(str(tmp_path / "missing.sock")) as client,
    ):
        assert client is None


def test_run_shell_only_passes_the_client_to_launch_shell():
    lease = SimpleNamespace(exporter_name="exp", allow=[], unsafe=False)
    client = object()
    with patch("jumpstarter_cli.shell.launch_shell", return_value=0) as launched:
        _run_shell_only(lease, None, (), "/tmp/sock", None, client)
    assert launched.call_args.kwargs["client"] is client


def _rpc_error(code: grpc.StatusCode, details: str) -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), details)


def _not_ready(*_a, **_kw):
    raise _rpc_error(grpc.StatusCode.FAILED_PRECONDITION, "exporter is not ready (status: Available)")


async def _start_session_with_failing_dial(client_name, release, dial, controller_view):
    """Run _shell_with_signal_handling on a real Lease whose initial Dial fails.

    Returns the exit code and how many times the lease was acquired. The
    shared-access monitor is left out: it polls on its own schedule, and these
    tests are about the retry loop's verdict.
    """
    lease = object.__new__(ClientLease)
    lease.name, lease.exporter_name = "test-lease", "test-exporter"
    lease.client_name, lease.owner = client_name, "owner"
    lease.release, lease.retry_timeout, lease.dial_timeout = release, 0.3, 0.2
    lease.lease_ended = lease.lease_transferred = lease.lease_revoked = False
    lease.lease_ending_callback = None
    lease.get = AsyncMock(return_value=controller_view)
    lease.controller = Mock()
    lease.controller.Dial = AsyncMock(side_effect=dial)
    acquired = 0

    @asynccontextmanager
    async def lease_async(*_a, **_kw):
        nonlocal acquired
        acquired += 1
        yield lease

    config = _DummyConfig()
    config.lease_async = lease_async

    with (
        patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
        patch("jumpstarter_cli.shell._monitor_shared_access", new_callable=AsyncMock),
        anyio.fail_after(10),
    ):
        exit_code = await _shell_with_signal_handling(
            config, None, None, "test-lease", timedelta(minutes=1), False, (), None
        )
    return exit_code, acquired


@pytest.mark.parametrize(
    "client_name, release, dial",
    [
        # The controller clears the share set when the lease ends, so the shared
        # client's Dial is refused as if the lease had been transferred.
        pytest.param(
            "alice",
            False,
            [_rpc_error(grpc.StatusCode.PERMISSION_DENIED, "permission denied")],
            id="shared-client-refused",
        ),
        # The exporter is Available again after the lease's afterLease hook, so
        # the owner's Dial waits for it until dial_timeout, as for a lost exporter.
        pytest.param("owner", True, _not_ready, id="owner-dial-times-out"),
    ],
)
async def test_lease_ending_during_startup_exits_as_expired(client_name, release, dial):
    """A lease that ends before the first Dial succeeds ends the session cleanly.

    The lease monitor starts only after that Dial, so nothing has recorded the end.
    """
    ended = _make_lease("test-lease", client="owner", effective_end_time=datetime.now(tz=UTC))

    exit_code, acquired = await _start_session_with_failing_dial(client_name, release, dial, ended)

    assert exit_code == 1
    assert acquired == 1  # not released and acquired again


async def test_transfer_during_startup_is_still_reported():
    """A Dial refused on a live lease is still a transfer, not an expiry."""
    transferred = _make_lease("test-lease", client="bob")

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await _start_session_with_failing_dial(
            "alice", False, [_rpc_error(grpc.StatusCode.PERMISSION_DENIED, "permission denied")], transferred
        )

    offline = find_exception_in_group(exc_info.value, ExporterOfflineError)
    assert offline is not None
    assert "transferred to another client" in str(offline)


class TestRetryLoopUserInterrupt:
    """SIGINT must exit, not reacquire, even if Dial surfaces as Unreachable."""

    def _config_with_lease(self, lease):
        config = _DummyConfig()

        @asynccontextmanager
        async def lease_async(
            selector, exporter_name, lease_name, duration, portal,
            acquisition_timeout, retry_timeout=None, dial_timeout=None, **kwargs,
        ):
            yield lease

        config.lease_async = lease_async
        return config

    def _lease(self):
        lease = Mock()
        lease.release = True
        lease.name = "test-lease"
        lease.exporter_name = "test-exporter"
        lease.retry_timeout = 10.0
        lease.lease_ended = False
        lease.lease_transferred = False
        return lease

    async def test_does_not_retry_when_cancel_scope_already_cancelled(self):
        lease = self._lease()
        config = self._config_with_lease(lease)
        state = {"call_count": 0}

        async def fake_run(*args):
            state["call_count"] += 1
            cancel_scope = args[4]
            cancel_scope.cancel()
            raise ExporterUnreachableError("dial cancelled")

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 2
        assert state["call_count"] == 1

    async def test_does_not_retry_when_unreachable_is_mixed_with_cancellation(self):
        lease = self._lease()
        config = self._config_with_lease(lease)
        state = {"call_count": 0}
        cancelled_exc_class = anyio.get_cancelled_exc_class()

        async def fake_run(*_):
            state["call_count"] += 1
            raise BaseExceptionGroup(
                "task group",
                [ExporterUnreachableError("dial cancelled"), cancelled_exc_class()],
            )

        with (
            patch("jumpstarter_cli.shell._monitor_token_expiry", new_callable=AsyncMock),
            patch("jumpstarter_cli.shell._run_shell_with_lease_async", side_effect=fake_run),
        ):
            exit_code = await _shell_with_signal_handling(
                config, None, None, None, timedelta(minutes=1), False, (), None
            )

        assert exit_code == 2
        assert state["call_count"] == 1


class _FakeCancelScope:
    """Minimal stand-in for anyio.CancelScope used by the shared-access monitor."""

    def __init__(self):
        self.cancel_called = False

    def cancel(self):
        self.cancel_called = True


def _monitored_lease(client_name: str, *leases: Lease, owner: str = "owner") -> SimpleNamespace:
    """A session lease whose get() returns *leases* in order, as the shared-access monitor polls it.

    owner is who held the lease when it was acquired.
    """
    return SimpleNamespace(
        name="test-lease",
        client_name=client_name,
        owner=owner,
        exporter_name="test-exporter",
        exporter_labels={},
        lease_ending_callback=None,
        lease_ended=False,
        lease_revoked=False,
        get=AsyncMock(side_effect=list(leases)),
    )


@pytest.mark.parametrize(
    ("first_poll", "message"),
    [
        (_make_lease("test-lease", client="owner"), "Shared access to this lease has been revoked"),
        # Transferred between acquisition and the first poll
        (_make_lease("test-lease", client="bob"), "Lease test-lease has been transferred to bob"),
    ],
    ids=["share-removed", "transferred-before-first-poll"],
)
async def test_monitor_shared_access_exits_when_access_lost_before_shell(capsys, first_poll, message):
    # Before the shell starts there is nothing to signal, so the session itself stops.
    lease = _monitored_lease("alice", first_poll)
    scope = _FakeCancelScope()

    await _monitor_shared_access(lease, scope)

    assert lease.lease_revoked is True
    assert scope.cancel_called is True
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    ("client_name", "after", "message"),
    [
        ("alice", _make_lease("test-lease", client="owner"), "Shared access to this lease has been revoked"),
        ("alice", _make_lease("test-lease", client="bob"), "Lease test-lease has been transferred to bob"),
        ("owner", _make_lease("test-lease", client="bob"), "Lease test-lease has been transferred to bob"),
    ],
    ids=["share-removed", "transferred-shared-client", "transferred-owner"],
)
async def test_monitor_shared_access_ends_the_running_shell(monkeypatch, capfd, tmp_path, client_name, after, message):
    """Losing access while the shell runs ends the shell, as lease expiry does.

    The shell runs in a worker thread that cancelling the session cannot stop;
    a cancel alone left it running against a socket that no longer accepted.
    """
    monkeypatch.setattr("jumpstarter_cli.shell._SHARED_ACCESS_POLL_SECONDS", 0.01)
    before = _make_lease("test-lease", client="owner", effective_shared_with=("alice",))
    lease = _monitored_lease(client_name, before, after)
    exit_code = None

    async def run_shell():
        nonlocal exit_code
        exit_code = await anyio.to_thread.run_sync(
            lambda: launch_shell(
                str(tmp_path / "test.sock"), "remote", [], False, False, command=("sleep", "10"), lease=lease
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_shell)
        with anyio.fail_after(5):
            while lease.lease_ending_callback is None:  # set once the shell process runs
                await anyio.sleep(0.01)
        await _monitor_shared_access(lease, _FakeCancelScope())

    assert exit_code == 128 + signal.SIGHUP
    assert message in capfd.readouterr().out


async def test_monitor_shared_access_leaves_an_ended_lease_to_the_lease_monitor(capsys):
    """An ended lease is not reported as revoked access and does not cut the session short.

    The controller clears the share set when the lease ends; the lease monitor
    ends the session for every client, owner included.
    """
    ended = _make_lease("test-lease", client="owner", effective_end_time=datetime.now(tz=UTC))
    lease = _monitored_lease("alice", ended)
    scope = _FakeCancelScope()

    await _monitor_shared_access(lease, scope)

    assert lease.lease_revoked is False
    assert scope.cancel_called is False
    assert "revoked" not in capsys.readouterr().out


async def test_monitor_shared_access_keeps_session_while_granted():
    # A shared client that still has effective access is left alone.
    lease = _monitored_lease("alice", _make_lease("test-lease", client="owner", effective_shared_with=("alice",)))
    scope = _FakeCancelScope()

    async def fake_sleep(_):
        scope.cancel_called = True  # break the poll loop after one iteration

    with patch("jumpstarter_cli.shell.anyio.sleep", side_effect=fake_sleep):
        await _monitor_shared_access(lease, scope)

    assert lease.lease_revoked is False


async def test_monitor_shared_access_noop_without_client_name():
    # Without a known client identity the monitor cannot make a decision.
    lease = Mock()
    lease.client_name = None
    lease.get = AsyncMock()
    scope = _FakeCancelScope()

    await _monitor_shared_access(lease, scope)

    lease.get.assert_not_called()
    assert scope.cancel_called is False
