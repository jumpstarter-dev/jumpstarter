import base64
import json
import os
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from jumpstarter_cli.auth import auth

from jumpstarter.config.client import ClientConfigV1Alpha1
from jumpstarter.config.common import ObjectMeta


def _make_jwt(exp_offset_seconds=3600, sub="test-subject", iss="https://localhost:8085"):
    """Create a fake JWT with given expiry offset from now."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload_data = {
        "sub": sub,
        "iss": iss,
        "exp": int(time.time()) + exp_offset_seconds,
        "iat": int(time.time()),
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_data).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.fake-signature"


def _make_expired_jwt():
    return _make_jwt(exp_offset_seconds=-3600)


def _mock_config(token=None, refresh_token=None, rotate_return=None):
    config = MagicMock()
    config.token = token
    config.refresh_token = refresh_token
    if rotate_return is not None:
        config.rotate_token = AsyncMock(return_value=rotate_return)
    return config


def _patch_config(config):
    """Patch ClientConfigV1Alpha1 at all import sites so opt_config returns our mock."""
    mock_cls = MagicMock()
    mock_cls.return_value = config
    mock_cls.load.return_value = config
    mock_cls.from_file.return_value = config
    mock_cls.save = MagicMock()
    stack = ExitStack()
    stack.enter_context(patch("jumpstarter_cli_common.config.ClientConfigV1Alpha1", mock_cls))
    stack.enter_context(patch("jumpstarter_cli.auth.ClientConfigV1Alpha1", mock_cls))
    return stack


class TestAuthStatus:
    def setup_method(self):
        self.runner = CliRunner()

    def test_status_no_token(self):
        config = _mock_config(token=None)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status"])
        assert result.exit_code == 0
        assert "No token found" in result.output

    def test_status_valid_token(self):
        token = _make_jwt(exp_offset_seconds=7200)
        config = _mock_config(token=token)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status"])
        assert result.exit_code == 0
        assert "Valid" in result.output

    def test_status_expired_token(self):
        token = _make_expired_jwt()
        config = _mock_config(token=token)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status"])
        assert result.exit_code == 0
        assert "EXPIRED" in result.output

    def test_status_verbose(self):
        token = _make_jwt(exp_offset_seconds=7200)
        config = _mock_config(token=token, refresh_token="fake-refresh")
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status", "-v"])
        assert result.exit_code == 0
        assert "Refresh token stored: yes" in result.output

    def test_status_invalid_token(self):
        config = _mock_config(token="not-a-jwt")
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status"])
        assert result.exit_code == 0
        assert "Failed to decode token" in result.output

    def test_status_valid_token_json(self):
        token = _make_jwt(exp_offset_seconds=7200)
        config = _mock_config(token=token, refresh_token="fake-refresh")
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status", "-o", "json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["kind"] == "AuthStatus"
        assert data["status"] == "valid"
        assert data["subject"] == "test-subject"
        assert data["issuer"] == "https://localhost:8085"
        assert data["refreshTokenStored"] is True
        assert data["remainingSeconds"] > 3600
        assert data["expiresAt"] is not None
        assert token not in result.output

    def test_status_expired_token_json(self):
        token = _make_expired_jwt()
        config = _mock_config(token=token)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status", "-o", "json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "expired"
        assert data["remainingSeconds"] < 0

    def test_status_no_token_json(self):
        config = _mock_config(token=None)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status", "-o", "json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "no-token"
        assert data["expiresAt"] is None

    def test_status_invalid_token_json(self):
        config = _mock_config(token="not-a-jwt")
        with _patch_config(config):
            result = self.runner.invoke(auth, ["status", "-o", "json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "invalid-token"
        assert data["error"]


class TestAuthRotate:
    def setup_method(self):
        self.runner = CliRunner()

    def test_rotate_no_token(self):
        config = _mock_config(token=None)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["rotate"])
        assert result.exit_code != 0
        assert "No token found" in result.output

    def test_rotate_expired_token(self):
        token = _make_expired_jwt()
        config = _mock_config(token=token)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["rotate"])
        assert result.exit_code != 0
        assert "expired" in result.output.lower()

    def test_rotate_success(self):
        token = _make_jwt(exp_offset_seconds=86400)
        new_token = _make_jwt(exp_offset_seconds=86400 * 365, sub="test-subject")
        config = _mock_config(token=token, rotate_return=new_token)
        with _patch_config(config):
            result = self.runner.invoke(auth, ["rotate"])
        assert result.exit_code == 0
        assert "rotated" in result.output.lower()
        assert config.token == new_token

    @pytest.mark.parametrize("explicit_path", [True, False])
    def test_rotate_preserves_config_path(self, tmp_path, monkeypatch, explicit_path):
        clients = tmp_path / "clients"
        monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", clients)
        path = (tmp_path if explicit_path else clients) / "client.yaml"
        config = ClientConfigV1Alpha1(
            alias="client",
            metadata=ObjectMeta(namespace="test", name="test"),
            token=_make_jwt(),
        )
        ClientConfigV1Alpha1.save(config, path)
        new_token = _make_jwt(exp_offset_seconds=86400)
        rotate = AsyncMock(return_value=new_token)
        monkeypatch.setattr(ClientConfigV1Alpha1, "rotate_token", rotate)

        result = self.runner.invoke(auth, ["rotate", "--client-config", str(path)])

        assert result.exit_code == 0, result.output
        rotate.assert_awaited_once_with()
        assert ClientConfigV1Alpha1.from_file(path).token == new_token
        if explicit_path:
            assert not (clients / "client.yaml").exists()


def test_refresh_refuses_a_config_without_a_file(monkeypatch):
    """A config from JMP_* variables has no file to keep the new token in.

    The token would be lost when the command exits, and spending the refresh
    token could rotate away the one in the environment.
    """
    env = {
        "JMP_NAMESPACE": "default",
        "JMP_NAME": "alice",
        "JMP_ENDPOINT": "controller.example.com:443",
        "JMP_TOKEN": _make_jwt(exp_offset_seconds=60),
        "JMP_REFRESH_TOKEN": "rt-1",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    grant = AsyncMock(return_value={"access_token": "new-token"})
    monkeypatch.setattr("jumpstarter_cli_common.oidc.Config.refresh_token_grant", grant)

    result = CliRunner().invoke(auth, ["refresh"])

    assert result.exit_code == 1
    assert "environment" in result.output
    grant.assert_not_awaited()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
def test_refresh_fails_when_the_new_token_cannot_be_saved(monkeypatch, tmp_path):
    """The file keeps the old refresh token, which the issuer may have rotated away, so this is no success.

    Saving replaces the file through its directory, so a read-only directory is
    what makes the save fail.
    """
    path = tmp_path / "client.yaml"
    config = ClientConfigV1Alpha1(
        metadata=ObjectMeta(namespace="default", name="alice"),
        endpoint="controller.example.com:443",
        token=_make_jwt(exp_offset_seconds=60),
        refresh_token="rt-1",
    )
    ClientConfigV1Alpha1.save(config, path)
    grant = AsyncMock(return_value={"access_token": _make_jwt(), "refresh_token": "rt-2"})
    monkeypatch.setattr("jumpstarter_cli_common.oidc.Config.refresh_token_grant", grant)

    tmp_path.chmod(0o500)
    try:
        result = CliRunner().invoke(auth, ["refresh", "--client-config", str(path)])
    finally:
        tmp_path.chmod(0o700)

    assert result.exit_code == 1
    assert f"could not save it to {path}" in result.output
