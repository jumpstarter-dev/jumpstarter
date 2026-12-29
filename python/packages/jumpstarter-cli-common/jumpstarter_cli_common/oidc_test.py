import base64
import json
import os
import ssl
import time
import warnings
from contextlib import asynccontextmanager
from functools import partial
from unittest.mock import AsyncMock, MagicMock, call, patch

import anyio
import anyio.abc
import click
import pytest
import requests
from aiohttp import web

from jumpstarter_cli_common import oidc
from jumpstarter_cli_common.oidc import (
    Config,
    TokenEvent,
    _get_ssl_context,
    monitor_client_token,
    refresh_client_token,
    should_use_device_flow,
    take_newer_saved_tokens,
)

from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.common import ObjectMeta


class TestConfigInsecureTls:
    def test_insecure_tls_defaults_to_false(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")
        assert config.insecure_tls is False

    def test_client_disables_ssl_verification_when_insecure_tls_is_set(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test", insecure_tls=True)
        client = config.client()
        assert client.verify is False

    def test_client_enables_ssl_verification_when_insecure_tls_is_not_set(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")
        client = config.client()
        assert client.verify is not False


class TestGetSslContext:
    def test_returns_ssl_context(self) -> None:
        ctx = _get_ssl_context()
        assert isinstance(ctx, ssl.SSLContext)


class TestShouldUseDeviceFlow:
    def test_returns_true_when_flag_is_set(self) -> None:
        assert should_use_device_flow(device_flow_flag=True) is True

    def test_returns_true_when_env_var_is_1(self, monkeypatch) -> None:
        monkeypatch.setenv("JMP_OIDC_DEVICE_FLOW", "1")
        assert should_use_device_flow(device_flow_flag=False) is True

    def test_returns_false_when_env_var_is_not_1(self, monkeypatch) -> None:
        monkeypatch.setenv("JMP_OIDC_DEVICE_FLOW", "0")
        assert should_use_device_flow(device_flow_flag=False) is False

    def test_returns_false_when_env_var_unset(self, monkeypatch) -> None:
        monkeypatch.delenv("JMP_OIDC_DEVICE_FLOW", raising=False)
        assert should_use_device_flow(device_flow_flag=False) is False

    def test_flag_takes_priority_over_env(self, monkeypatch) -> None:
        monkeypatch.setenv("JMP_OIDC_DEVICE_FLOW", "0")
        assert should_use_device_flow(device_flow_flag=True) is True


def _make_async_cm(response):
    """Create an async context manager wrapper for a MagicMock response."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=response)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.mark.anyio
async def test_authorization_code_prompt_uses_stderr(monkeypatch, capsys):
    config = Config(issuer="https://auth.example.com", client_id="test")
    discovery = {"authorization_endpoint": "https://auth.example.com/auth", "token_endpoint": "https://auth.example.com/token"}
    monkeypatch.setattr(config, "configuration", AsyncMock(return_value=discovery))
    client = MagicMock()
    client.create_authorization_url.return_value = ("https://auth.example.com/auth?state=test", "test")
    client.fetch_token.return_value = {"access_token": "new-token"}
    monkeypatch.setattr(config, "client", lambda **kwargs: client)
    receiver = AsyncMock()
    receiver.receive.return_value = "http://localhost:12345/callback?code=test"
    monkeypatch.setattr("jumpstarter_cli_common.oidc.create_memory_object_stream", lambda: (MagicMock(), receiver))
    monkeypatch.setattr("jumpstarter_cli_common.oidc.web.AppRunner", lambda *args, **kwargs: AsyncMock())
    site = MagicMock(start=AsyncMock(), stop=AsyncMock())
    site._server.sockets[0].getsockname.return_value = ("localhost", 12345)
    monkeypatch.setattr("jumpstarter_cli_common.oidc.web.TCPSite", lambda *args: site)

    result = await config.authorization_code_grant()

    assert result == {"access_token": "new-token"}
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Please open the URL in browser:" in captured.err
    assert "https://auth.example.com/auth?state=test" in captured.err


class TestDeviceAuthorizationGrant:
    @pytest.mark.anyio
    async def test_raises_when_no_device_endpoint_in_discovery(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")
        with patch.object(config, "configuration", new_callable=AsyncMock) as mock_config:
            mock_config.return_value = {
                "token_endpoint": "https://auth.example.com/token",
                # No device_authorization_endpoint
            }
            with pytest.raises(click.ClickException, match="does not support Device Authorization Grant"):
                await config.device_authorization_grant()

    @pytest.mark.anyio
    async def test_error_message_mentions_device_authorization_endpoint(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")
        with patch.object(config, "configuration", new_callable=AsyncMock) as mock_config:
            mock_config.return_value = {
                "token_endpoint": "https://auth.example.com/token",
            }
            with pytest.raises(click.ClickException, match="device_authorization_endpoint"):
                await config.device_authorization_grant()

    @pytest.mark.anyio
    @pytest.mark.parametrize("complete_uri", [True, False])
    async def test_successful_device_flow(self, capsys, complete_uri) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")

        discovery = {
            "token_endpoint": "https://auth.example.com/token",
            "device_authorization_endpoint": "https://auth.example.com/device",
        }

        device_response_data = {
            "device_code": "test-device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://auth.example.com/device",
            "verification_uri_complete": "https://auth.example.com/device?user_code=ABCD-EFGH",
            "interval": 0.01,  # Speed up test
            "expires_in": 300,
        }
        if not complete_uri:
            device_response_data.pop("verification_uri_complete")

        token_data = {
            "access_token": "test-access-token",
            "refresh_token": "test-refresh-token",
            "token_type": "Bearer",
        }

        # Track poll count: first returns authorization_pending, second returns success
        poll_count = 0

        def mock_post(url, data=None, **kwargs):
            nonlocal poll_count
            response = MagicMock()

            if "device" in str(url) and "grant_type" not in (data or {}):
                # Device authorization endpoint
                response.status = 200
                response.json = AsyncMock(return_value=device_response_data)
                response.text = AsyncMock(return_value="")
            else:
                # Token endpoint
                poll_count += 1
                if poll_count == 1:
                    response.status = 400
                    response.json = AsyncMock(return_value={"error": "authorization_pending"})
                else:
                    response.status = 200
                    response.json = AsyncMock(return_value=token_data)

            return _make_async_cm(response)

        mock_session = MagicMock()
        mock_session.post = mock_post
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(config, "configuration", new_callable=AsyncMock, return_value=discovery),
            patch("jumpstarter_cli_common.oidc.aiohttp.ClientSession", return_value=mock_session),
        ):
            result = await config.device_authorization_grant()

        assert result["access_token"] == "test-access-token"
        assert result["refresh_token"] == "test-refresh-token"
        assert poll_count == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        verification_uri = device_response_data.get(
            "verification_uri_complete", device_response_data["verification_uri"]
        )
        assert verification_uri in captured.err
        assert "ABCD-EFGH" in captured.err
        assert "Waiting for authentication..." in captured.err

    @pytest.mark.anyio
    async def test_handles_slow_down_response(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")

        discovery = {
            "token_endpoint": "https://auth.example.com/token",
            "device_authorization_endpoint": "https://auth.example.com/device",
        }

        device_response_data = {
            "device_code": "test-device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://auth.example.com/device",
            "interval": 0.01,
            "expires_in": 300,
        }

        token_data = {"access_token": "test-access-token", "token_type": "Bearer"}

        poll_count = 0

        def mock_post(url, data=None, **kwargs):
            nonlocal poll_count
            response = MagicMock()

            if "device" in str(url) and "grant_type" not in (data or {}):
                response.status = 200
                response.json = AsyncMock(return_value=device_response_data)
                response.text = AsyncMock(return_value="")
            else:
                poll_count += 1
                if poll_count == 1:
                    response.status = 400
                    response.json = AsyncMock(return_value={"error": "slow_down"})
                else:
                    response.status = 200
                    response.json = AsyncMock(return_value=token_data)

            return _make_async_cm(response)

        mock_session = MagicMock()
        mock_session.post = mock_post
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        mock_sleep = AsyncMock()
        with (
            patch.object(config, "configuration", new_callable=AsyncMock, return_value=discovery),
            patch("jumpstarter_cli_common.oidc.aiohttp.ClientSession", return_value=mock_session),
            patch("jumpstarter_cli_common.oidc.sleep", mock_sleep),
        ):
            result = await config.device_authorization_grant()

        assert result["access_token"] == "test-access-token"
        assert mock_sleep.await_args_list == [call(0.01), call(5.01)]

    @pytest.mark.anyio
    async def test_raises_on_access_denied(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")

        discovery = {
            "token_endpoint": "https://auth.example.com/token",
            "device_authorization_endpoint": "https://auth.example.com/device",
        }

        device_response_data = {
            "device_code": "test-device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://auth.example.com/device",
            "interval": 0.01,
            "expires_in": 300,
        }

        def mock_post(url, data=None, **kwargs):
            response = MagicMock()

            if "device" in str(url) and "grant_type" not in (data or {}):
                response.status = 200
                response.json = AsyncMock(return_value=device_response_data)
                response.text = AsyncMock(return_value="")
            else:
                response.status = 400
                response.json = AsyncMock(return_value={"error": "access_denied"})

            return _make_async_cm(response)

        mock_session = MagicMock()
        mock_session.post = mock_post
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(config, "configuration", new_callable=AsyncMock, return_value=discovery),
            patch("jumpstarter_cli_common.oidc.aiohttp.ClientSession", return_value=mock_session),
            pytest.raises(click.ClickException, match="denied by the user"),
        ):
            await config.device_authorization_grant()

    @pytest.mark.anyio
    async def test_raises_on_expired_token(self) -> None:
        config = Config(issuer="https://auth.example.com", client_id="test")

        discovery = {
            "token_endpoint": "https://auth.example.com/token",
            "device_authorization_endpoint": "https://auth.example.com/device",
        }

        device_response_data = {
            "device_code": "test-device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://auth.example.com/device",
            "interval": 0.01,
            "expires_in": 300,
        }

        def mock_post(url, data=None, **kwargs):
            response = MagicMock()

            if "device" in str(url) and "grant_type" not in (data or {}):
                response.status = 200
                response.json = AsyncMock(return_value=device_response_data)
                response.text = AsyncMock(return_value="")
            else:
                response.status = 400
                response.json = AsyncMock(return_value={"error": "expired_token"})

            return _make_async_cm(response)

        mock_session = MagicMock()
        mock_session.post = mock_post
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(config, "configuration", new_callable=AsyncMock, return_value=discovery),
            patch("jumpstarter_cli_common.oidc.aiohttp.ClientSession", return_value=mock_session),
            pytest.raises(click.ClickException, match="expired"),
        ):
            await config.device_authorization_grant()


# ---------------------------------------------------------------------------
# Warning suppression tests (NS-REQ-4, NS-REQ-5)
# ---------------------------------------------------------------------------


class TestAuthlibDeprecationWarningSuppressed:
    """TS-NS-4: importing oidc must not emit AuthlibDeprecationWarning."""

    def test_no_authlib_deprecation_warning_on_import(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            # Force re-evaluation of the filter + import chain
            import importlib

            import jumpstarter_cli_common.oidc

            importlib.reload(jumpstarter_cli_common.oidc)

        authlib_warnings = [
            w
            for w in caught
            if issubclass(w.category, DeprecationWarning) and "authlib" in str(w.message).lower()
        ]
        assert authlib_warnings == [], f"Unexpected authlib deprecation warnings: {authlib_warnings}"


class TestInsecureRequestWarningSuppressed:
    """TS-NS-5: Config.client() with insecure_tls=True suppresses InsecureRequestWarning."""

    def test_urllib3_insecure_request_warning_suppressed(self) -> None:
        import urllib3.exceptions

        config = Config(issuer="https://auth.example.com", client_id="test", insecure_tls=True)
        config.client()

        # After calling client() with insecure_tls=True, the urllib3
        # InsecureRequestWarning should be in the warning filters.
        matching_filters = [
            f
            for f in warnings.filters
            if len(f) >= 3 and f[0] == "ignore" and f[2] is urllib3.exceptions.InsecureRequestWarning
        ]
        assert len(matching_filters) > 0, "InsecureRequestWarning was not suppressed"


def _jwt_with(claims: dict) -> str:
    """A JWT from the issuer the tests use, with *claims* besides."""

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    payload = json.dumps({"iss": "https://issuer.example.com", **claims}).encode()
    return f"{b64url(b'{}')}.{b64url(payload)}.{b64url(b'sig')}"


def _jwt(expires_in: float | None) -> str:
    """A JWT expiring *expires_in* seconds from now, or one without an expiry."""
    return _jwt_with({} if expires_in is None else {"exp": int(time.time() + expires_in)})


@pytest.fixture
def client_config(tmp_path):
    """A client config saved to its own file, with a token due for refresh."""
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=_jwt(60),
        refresh_token="rt-1",
    )
    ClientConfigV1Alpha1.save(config, tmp_path / "client.yaml")
    return config


def _issuer(monkeypatch, *answers):
    """Stand in for the token endpoint: answer the n-th refresh by awaiting the n-th of *answers*.

    Returns the refresh tokens spent, in order.
    """
    spent = []
    remaining = iter(answers)

    async def refresh_token_grant(_oidc, refresh_token):
        spent.append(refresh_token)
        return await next(remaining)()

    # By path: a test above reloads the module, replacing Config
    monkeypatch.setattr("jumpstarter_cli_common.oidc.Config.refresh_token_grant", refresh_token_grant)
    return spent


_NEW_TOKEN = _jwt(7200)
_NEW_TOKENS = {"access_token": _NEW_TOKEN, "refresh_token": "rt-2"}


async def _new_tokens():
    return _NEW_TOKENS


async def _overlapping(config, first_refresh, first_waiting: anyio.Event, answer_first: anyio.Event):
    """Run *first_refresh*, start a second refresh while the first waits for the issuer, then answer the first."""
    async with anyio.create_task_group() as tg:
        tg.start_soon(first_refresh)
        await first_waiting.wait()
        tg.start_soon(refresh_client_token, config)
        await anyio.wait_all_tasks_blocked()  # the second refresh gets as far as it can
        answer_first.set()


@pytest.mark.anyio
async def test_a_failed_refresh_racing_a_successful_one_keeps_the_new_token(client_config, monkeypatch):
    waiting, answer = anyio.Event(), anyio.Event()

    async def unreachable():
        waiting.set()
        await answer.wait()
        raise ConnectionError("issuer unreachable")

    _issuer(monkeypatch, unreachable, _new_tokens)

    async def failing_refresh():
        with pytest.raises(ConnectionError):
            await refresh_client_token(client_config)

    await _overlapping(client_config, failing_refresh, waiting, answer)

    assert (client_config.token, client_config.refresh_token) == (_NEW_TOKEN, "rt-2")


@pytest.mark.anyio
async def test_overlapping_refreshes_spend_the_refresh_token_once(client_config, monkeypatch):
    """Issuers that rotate refresh tokens can revoke the session when one is spent twice."""
    waiting, answer = anyio.Event(), anyio.Event()

    async def new_tokens_once_answered():
        waiting.set()
        await answer.wait()
        return await _new_tokens()

    spent = _issuer(monkeypatch, new_tokens_once_answered, new_tokens_once_answered)

    await _overlapping(client_config, partial(refresh_client_token, client_config), waiting, answer)

    assert spent == ["rt-1"]


_LOGGED_IN = _jwt(3600)
_NO_EXPIRY = _jwt(None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("saved", "answer", "expected", "expected_spent"),
    [
        pytest.param(
            {"token": _LOGGED_IN, "refresh_token": "rt-login"}, _NEW_TOKENS, (_LOGGED_IN, "rt-login"), [],
            id="newer-saved",
        ),
        # An older file, say after a failed save, is ignored
        pytest.param(
            {"token": _jwt(-60), "refresh_token": "rt-0"}, _NEW_TOKENS, (_NEW_TOKEN, "rt-2"), ["rt-1"],
            id="older-saved",
        ),
        # Without an expiry to compare, a different token counts as newer, and it never expires
        pytest.param(
            {"token": _NO_EXPIRY, "refresh_token": "rt-login"}, _NEW_TOKENS, (_NO_EXPIRY, "rt-login"), [],
            id="saved-without-expiry",
        ),
        pytest.param({}, _NEW_TOKENS, (_NEW_TOKEN, "rt-2"), ["rt-1"], id="rotated"),
        # The issuer may keep the refresh token and leave it out of the answer
        pytest.param({}, {"access_token": _NEW_TOKEN}, (_NEW_TOKEN, "rt-1"), ["rt-1"], id="kept"),
    ],
)
async def test_refresh_takes_a_newer_saved_token_or_saves_a_new_one(
    client_config, monkeypatch, saved, answer, expected, expected_spent
):
    """A newer token in the file, from 'jmp login' or another jmp, is taken without spending the refresh token.

    A new token is saved without undoing other edits made to the file meanwhile.
    """
    edited = {"endpoint": "edited.example.com:443", **saved}
    ClientConfigV1Alpha1.save(client_config.model_copy(update=edited), client_config.path)

    async def respond():
        return answer

    spent = _issuer(monkeypatch, respond)

    await refresh_client_token(client_config)

    on_disk = ClientConfigV1Alpha1.from_file(client_config.path)
    assert (client_config.token, client_config.refresh_token) == expected
    assert (on_disk.token, on_disk.refresh_token, on_disk.endpoint) == (*expected, "edited.example.com:443")
    assert spent == expected_spent


@pytest.mark.anyio
async def test_a_config_without_a_file_is_refreshed_in_memory_only(monkeypatch, tmp_path):
    """A config from JMP_* environment variables must not be saved over a client config on disk."""
    monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", tmp_path)
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=_jwt(60),
        refresh_token="rt-1",
    )
    _issuer(monkeypatch, _new_tokens)

    await refresh_client_token(config)

    assert (config.token, list(tmp_path.iterdir())) == (_NEW_TOKEN, [])


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("token", "refresh_token", "message"),
    [
        pytest.param(
            _jwt(60), None, "No refresh token found. Run 'jmp login --offline-access'.", id="no-refresh-token"
        ),
        pytest.param(None, "rt-1", "No access token found. Run 'jmp login --offline-access'.", id="no-access-token"),
        pytest.param(
            "not-a-jwt",
            "rt-1",
            "Failed to decode JWT issuer: Invalid JWT format: expected 3 parts, got 1",
            id="not-a-jwt",
        ),
        pytest.param(
            _jwt_with({"iss": None}), "rt-1", "Failed to determine issuer from access token.", id="no-issuer"
        ),
    ],
)
async def test_refresh_says_why_it_cannot_refresh(monkeypatch, token, refresh_token, message):
    """'jmp auth refresh' shows the reason, and no refresh token is spent"""
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=token,
        refresh_token=refresh_token,
    )
    spent = _issuer(monkeypatch)

    with pytest.raises(click.ClickException) as raised:
        await refresh_client_token(config)

    assert (raised.value.message, spent) == (message, [])


@pytest.mark.anyio
async def test_a_login_is_newer_by_when_it_was_issued_not_when_it_expires(client_config):
    """A login that gets a shorter-lived token than the session's is still the newer one.

    Going by expiry, a session whose refresh keeps failing would never take the login.
    """
    now = int(time.time())
    client_config.token = _jwt_with({"iat": now - 600, "exp": now + 3000})
    login = _jwt_with({"iat": now, "exp": now + 900})
    ClientConfigV1Alpha1.save(
        client_config.model_copy(update={"token": login, "refresh_token": "rt-login"}), client_config.path
    )

    await take_newer_saved_tokens(client_config)

    assert (client_config.token, client_config.refresh_token) == (login, "rt-login")


@asynccontextmanager
async def _silent_server():
    """A TCP server that accepts connections and never answers on them."""

    async def hold(stream):
        async with stream:
            with anyio.move_on_after(3):  # so that a request without a timeout fails a test instead of hanging it
                await anyio.sleep_forever()

    async with await anyio.create_tcp_listener(local_host="127.0.0.1") as listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, hold)
        yield f"http://127.0.0.1:{listener.extra(anyio.abc.SocketAttribute.local_port)}"
        tg.cancel_scope.cancel()


@asynccontextmanager
async def _discovery_server(token_endpoint: str):
    """An issuer that answers discovery, naming *token_endpoint*."""

    async def discovery(_request):
        return web.json_response({"token_endpoint": token_endpoint})

    app = web.Application()
    app.router.add_get("/.well-known/openid-configuration", discovery)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("silent", "error"),
    [
        pytest.param("token-endpoint", requests.Timeout, id="token-endpoint"),
        pytest.param("discovery", TimeoutError, id="discovery"),
    ],
)
async def test_a_refresh_gives_up_on_an_issuer_that_does_not_answer(monkeypatch, silent, error):
    """A refresh holds the lock that every client's refresh and saved-token check waits on."""
    monkeypatch.setattr("jumpstarter_cli_common.oidc._ISSUER_TIMEOUT_SECONDS", 0.5)
    async with _silent_server() as silent_url, _discovery_server(f"{silent_url}/token") as discovery_url:
        issuer = silent_url if silent == "discovery" else discovery_url
        config = ClientConfigV1Alpha1(
            metadata=ObjectMeta(namespace="default", name="alice"),
            endpoint="controller.example.com:443",
            token=_jwt_with({"iss": issuer, "exp": int(time.time()) + 60}),
            refresh_token="rt-1",
        )

        with pytest.raises(error):
            await refresh_client_token(config)


@pytest.mark.anyio
async def test_spends_the_refresh_token_another_process_rotated_into_the_file(client_config, monkeypatch):
    """The file's tokens are newer by their expiry even when that has passed too.

    Another jmp refreshed, which rotated our refresh token away, and its own access
    token has since expired: only the refresh token in the file still works.
    """
    client_config.token = _jwt(-120)
    rotated = client_config.model_copy(update={"token": _jwt(-60), "refresh_token": "rt-rotated"})
    ClientConfigV1Alpha1.save(rotated, client_config.path)
    spent = _issuer(monkeypatch, _new_tokens)

    await refresh_client_token(client_config)

    assert spent == ["rt-rotated"]


@pytest.mark.anyio
@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
async def test_a_refreshed_token_that_cannot_be_saved_is_kept(client_config, monkeypatch):
    """A session can go on with the new token, though the refresh failed to save it.

    The issuer may have rotated the refresh token in the file away, so the config
    must not keep it. Saving replaces the file through its directory, so a
    read-only directory is what makes the save fail.
    """
    _issuer(monkeypatch, _new_tokens)
    client_config.path.parent.chmod(0o500)
    try:
        # Through the module: a test above reloads it, replacing the class
        with pytest.raises(oidc.TokenNotSavedError):
            await refresh_client_token(client_config)
    finally:
        client_config.path.parent.chmod(0o700)

    assert (client_config.token, client_config.refresh_token) == (_NEW_TOKEN, "rt-2")


class _MonitorStopped(Exception):
    pass


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, _jwt(None)], ids=["no-token", "token-without-expiry"])
async def test_token_monitor_refreshes_a_token_a_login_saves_later(client_config, monkeypatch, token):
    """A config with nothing to refresh is still watched, and never refreshed.

    The MCP server keeps one config per client, from its first use on; a 'jmp login'
    after that must be refreshed before its token expires.
    """
    client_config.token, client_config.refresh_token = token, None
    ClientConfigV1Alpha1.save(client_config, client_config.path)
    spent = _issuer(monkeypatch, _new_tokens)
    checks = 0

    async def next_check(_seconds):
        nonlocal checks
        checks += 1
        if checks == 1:
            login = client_config.model_copy(update={"token": _jwt(60), "refresh_token": "rt-login"})
            ClientConfigV1Alpha1.save(login, client_config.path)
        else:
            raise _MonitorStopped

    monkeypatch.setattr("jumpstarter_cli_common.oidc.sleep", next_check)

    with pytest.raises(_MonitorStopped):
        await monitor_client_token(client_config, lambda *_: None)

    assert (spent, client_config.token) == (["rt-login"], _NEW_TOKEN)


@pytest.mark.anyio
async def test_token_monitor_outlives_an_unreadable_config_file(monkeypatch, tmp_path):
    """A hand-broken, deleted or malformed client file must not end the session the monitor runs in.

    The session keeps the token it has, also when the malformed one was issued later.
    """
    now = int(time.time())
    token = _jwt_with({"iat": now, "exp": now + 3600})
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=token,
        refresh_token="rt-1",
    )
    path = tmp_path / "client.yaml"
    path.write_text("metadata: [")
    config.path = path
    malformed = config.model_copy(update={"token": _jwt_with({"exp": "tomorrow"}), "refresh_token": "rt-2"})
    issued_later = config.model_copy(
        update={"token": _jwt_with({"iat": now + 60, "exp": "tomorrow"}), "refresh_token": "rt-3"}
    )
    later_files = iter(
        [
            path.unlink,
            partial(ClientConfigV1Alpha1.save, malformed, path),
            partial(ClientConfigV1Alpha1.save, issued_later, path),
        ]
    )

    async def next_check(_seconds):
        try:
            next(later_files)()
        except StopIteration:
            raise _MonitorStopped from None

    monkeypatch.setattr("jumpstarter_cli_common.oidc.sleep", next_check)

    with pytest.raises(_MonitorStopped):
        await monitor_client_token(config, lambda *_: None)

    assert (config.token, config.refresh_token) == (token, "rt-1")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "unreadable", ["opaque", _jwt_with({"exp": "tomorrow"})], ids=["not-a-jwt", "malformed-expiry"]
)
async def test_token_monitor_outlives_an_unreadable_token_from_the_issuer(client_config, monkeypatch, unreadable):
    """The session keeps its token, in memory and in the file, until a refresh gets one it can read."""
    token = client_config.token

    async def unreadable_token():
        return {"access_token": unreadable, "refresh_token": "rt-2"}

    _issuer(monkeypatch, unreadable_token, _new_tokens)
    after_each_check = []

    async def next_check(_seconds):
        after_each_check.append((client_config.token, ClientConfigV1Alpha1.from_file(client_config.path).token))
        if len(after_each_check) == 2:
            raise _MonitorStopped

    monkeypatch.setattr("jumpstarter_cli_common.oidc.sleep", next_check)
    events = []

    with pytest.raises(_MonitorStopped):
        await monitor_client_token(client_config, lambda event, _remaining: events.append(event))

    assert after_each_check == [(token, token), (_NEW_TOKEN, _NEW_TOKEN)]
    assert events == [TokenEvent.REFRESH_FAILED, TokenEvent.REFRESHED]


async def _refresh_fails(_config):
    raise ConnectionError("issuer unreachable")


async def _refresh_succeeds(config):
    config.token = _jwt(3600)


async def _refresh_is_not_saved(config):
    config.token = _jwt(3600)
    raise oidc.TokenNotSavedError("could not save it")  # through the module, as above


@pytest.mark.anyio
async def test_token_monitor_reports_each_warning_once_until_the_token_is_renewed(monkeypatch):
    # The token each check sees, how a refresh then goes (None: it must not refresh),
    # and what the check reports
    first, *later = [
        (_jwt(200), None, TokenEvent.EXPIRING),
        (_jwt(3600), None, TokenEvent.REFRESHED),  # replaced, say by 'jmp login'
        (_jwt(200), None, TokenEvent.EXPIRING),
        (_jwt(90), _refresh_fails, TokenEvent.REFRESH_FAILED),
        (_jwt(80), _refresh_fails, None),
        (_jwt(-5), _refresh_fails, TokenEvent.EXPIRED),
        (_jwt(-10), _refresh_succeeds, TokenEvent.REFRESHED),
        (_jwt(90), _refresh_fails, TokenEvent.REFRESH_FAILED),
        # The session has the new token, though the file does not
        (_jwt(90), _refresh_is_not_saved, TokenEvent.REFRESHED),
        (_jwt(-5), _refresh_fails, TokenEvent.EXPIRED),
        (_jwt(None), None, TokenEvent.REFRESHED),  # replaced by a login whose token does not expire
    ]
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=first[0],
        refresh_token="rt-1",
    )
    refresh = first[1]

    async def refresh_client_token(config):
        assert refresh is not None, "refreshed a token that was not due"
        await refresh(config)

    checks = iter(later)

    async def next_check(_seconds):
        nonlocal refresh
        try:
            config.token, refresh, _report = next(checks)
        except StopIteration:
            raise _MonitorStopped from None

    monkeypatch.setattr("jumpstarter_cli_common.oidc.refresh_client_token", refresh_client_token)
    monkeypatch.setattr("jumpstarter_cli_common.oidc.sleep", next_check)
    events = []

    with pytest.raises(_MonitorStopped):
        await monitor_client_token(config, lambda event, _remaining: events.append(event))

    assert events == [report for _token, _refresh, report in [first, *later] if report is not None]
